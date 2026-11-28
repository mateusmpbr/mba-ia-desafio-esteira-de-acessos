"""O workflow da esteira de acessos (Google ADK 2, grafo de nós).

    START
      │
    receber ──► interpretar (LlmAgent + MCP) ──► conferir (código + MCP)
                    ▲      ▲                         │
                    │      └──── "reinterpretar" ────┤
                    │                                │ "perguntar"
                    └──────────── perguntar ◄────────┤  (RequestInput: dado_faltante)
                                                     │
               ┌───────────── "admissao" ────────────┴──────── "desligamento" ─────────────┐
               ▼                                                                           ▼
        calcular_acessos (política em código)                                   planejar_revogacao
     ┌──────┬──────┬──────┬───────────────┐                                ┌──────┬──────┬──────┬──────┐
     ▼      ▼      ▼      ▼               ▼                                ▼      ▼      ▼      ▼
   email  github  chat  nuvem   aprovacao_gestor (RequestInput)         email  github  chat  nuvem
     │      │      │      │               ▼                                │      │      │      │
     │      │      │      │     provisionar_sensiveis                      │      │      │      │
     └──────┴──────┴──────┴───────────────┤                                └──────┴──┬───┴──────┘
                                  juntar_admissao (JoinNode)                juntar_desligamento (JoinNode)
                                          ▼                                          ▼
                                  concluir_admissao                         concluir_desligamento

Os ramos de cada sistema rodam em paralelo. A espera pelo gestor pausa só o
ramo `aprovacao_gestor`; os quatro ramos irmãos terminam antes de a chamada à
API devolver, então os acessos comuns já existem enquanto a decisão não vem.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.agents.context import Context
from google.adk.apps import App, ResumabilityConfig
from google.adk.events import Event, RequestInput
from google.adk.workflow import START, JoinNode, RetryConfig, Workflow, node

from . import auditoria, diretorio
from .agente import criar_interpretador
from .politica import PlanoAcessos, calcular_plano, gerar_email, normalizar, universo_da_politica
from .sistemas import ClienteSistemas, em_paralelo

logger = logging.getLogger("esteira.workflow")

# Política de repetição dos nós que falam com sistemas externos. Dentro de cada
# nó, cada operação já repete as falhas transitórias (ver `sistemas.py`); esta
# é a segunda camada, que roda o nó inteiro de novo. É segura porque cada
# operação confere o estado antes de escrever.
RETRY_SISTEMAS = RetryConfig(
    max_attempts=5,
    initial_delay=1.0,
    max_delay=10.0,
    exceptions=["SistemaIndisponivel", "ErroTransitorio", "DiretorioIndisponivel"],
)
RETRY_DIRETORIO = RetryConfig(max_attempts=4, initial_delay=1.0, exceptions=["DiretorioIndisponivel"])

MAX_TENTATIVAS_INTERPRETACAO = 3


def _pedido_id(ctx: Context) -> str:
    return ctx.session.id


def _texto_para_agente(ctx: Context) -> str:
    partes = [f"Pedido do RH:\n{ctx.state.get('texto_original', '')}"]
    conversa = ctx.state.get("conversa") or []
    if conversa:
        partes.append("Perguntas feitas ao RH e respostas recebidas (as mais recentes valem mais):")
        for item in conversa:
            partes.append(f"- Pergunta: {item['pergunta']}\n  Resposta: {item['resposta']}")
    return "\n\n".join(partes)


# ----------------------------------------------------------------------
# Entrada, interpretação e conferência
# ----------------------------------------------------------------------


@node
async def receber(ctx: Context, node_input: str) -> str:
    ctx.state["texto_original"] = node_input
    ctx.state["conversa"] = []
    ctx.state["tentativas_interpretacao"] = 0
    return _texto_para_agente(ctx)


def _ids_niveis(niveis: list[str], valor: str) -> str | None:
    alvo = normalizar(valor)
    for nivel in niveis:
        if alvo == normalizar(nivel):
            return nivel
    # "plena" -> "pleno", "júnior" já foi tratado pela normalização de acento
    if alvo.endswith("a") and alvo[:-1] + "o" in niveis:
        return alvo[:-1] + "o"
    return None


def _id_cargo(cargos: list[dict[str, Any]], valor: str) -> str | None:
    alvo = normalizar(valor).replace("-", " ")
    for cargo in cargos:
        if alvo in (normalizar(cargo["id"]).replace("-", " "), normalizar(cargo["nome"])):
            return cargo["id"]
    return None


@node(retry_config=RETRY_DIRETORIO)
async def conferir(ctx: Context, node_input: Any):
    """Confere o que o agente extraiu contra o diretório (MCP). Determinístico.

    Nada é criado antes de este nó aprovar o pedido; qualquer dado faltante ou
    inexistente vira uma pergunta ao RH.
    """
    pedido_id = _pedido_id(ctx)
    extraido = node_input if isinstance(node_input, dict) else None
    if extraido is None:
        tentativas = ctx.state.get("tentativas_interpretacao", 0) + 1
        ctx.state["tentativas_interpretacao"] = tentativas
        auditoria.registrar(pedido_id, "interpretacao_vazia", {"tentativa": tentativas, "saida": node_input})
        if tentativas < MAX_TENTATIVAS_INTERPRETACAO:
            return Event(output=_texto_para_agente(ctx), route="reinterpretar")
        return Event(
            output={"mensagem": "Não consegui entender o pedido. É admissão ou desligamento, de quem, e "
                    "(na admissão) qual time, cargo e nível?"},
            route="perguntar",
        )
    ctx.state["tentativas_interpretacao"] = 0
    auditoria.registrar(pedido_id, "pedido_extraido_pelo_agente", extraido)

    tipo = extraido.get("tipo")
    pessoa = (extraido.get("pessoa") or "").strip()
    problemas: list[str] = []

    if tipo not in ("admissao", "desligamento"):
        alvo = f" de {pessoa}" if pessoa else ""
        problemas.append(f"O pedido{alvo} é de admissão ou de desligamento?")
    if not pessoa:
        problemas.append("Qual é o nome completo da pessoa?")
    elif tipo == "admissao" and len(pessoa.split()) < 2:
        problemas.append(f"Qual é o nome completo (nome e sobrenome) de {pessoa}?")

    pedido: dict[str, Any] = {"tipo": tipo, "pessoa": pessoa or None}

    if tipo == "desligamento" and pessoa:
        colaborador = await diretorio.consultar_colaborador(pessoa)
        if not colaborador.get("encontrado") or colaborador.get("situacao") != "ativo":
            problemas.append(
                f"Não encontrei {pessoa} entre os colaboradores ativos do diretório. "
                "Qual é o nome completo ou o e-mail corporativo de quem será desligado?"
            )
        else:
            pedido.update(pessoa=colaborador["nome"], email=colaborador["email"], time=colaborador.get("time"))

    if tipo == "admissao":
        time_citado = (extraido.get("time") or "").strip()
        cargo_citado = (extraido.get("cargo") or "").strip()
        nivel_citado = (extraido.get("nivel") or "").strip()
        quem = pessoa or "a pessoa"
        catalogo = await diretorio.listar_cargos()

        if not time_citado:
            problemas.append(f"Qual é o time do {quem}?" if pessoa else "Qual é o time da pessoa?")
        else:
            time = await diretorio.consultar_time(time_citado)
            if time.get("encontrado"):
                pedido["time"] = time["id"]
                pedido["gestor"] = time["gestor"]
            else:
                nomes = ", ".join(t["nome"] for t in await diretorio.listar_times())
                problemas.append(
                    f"O time \"{time_citado}\" não existe no diretório (times: {nomes}). Qual é o time de {quem}?"
                )

        if not cargo_citado:
            problemas.append(f"Qual é o cargo de {quem}?")
        else:
            cargo = _id_cargo(catalogo["cargos"], cargo_citado)
            if cargo:
                pedido["cargo"] = cargo
            else:
                nomes = ", ".join(c["nome"] for c in catalogo["cargos"])
                problemas.append(
                    f"O cargo \"{cargo_citado}\" não existe no diretório (cargos: {nomes}). Qual é o cargo de {quem}?"
                )

        if not nivel_citado:
            problemas.append(f"Qual é o nível de {quem} ({', '.join(catalogo['niveis'])})?")
        else:
            nivel = _ids_niveis(catalogo["niveis"], nivel_citado)
            if nivel:
                pedido["nivel"] = nivel
            else:
                problemas.append(
                    f"O nível \"{nivel_citado}\" não existe (níveis: {', '.join(catalogo['niveis'])}). "
                    f"Qual é o nível de {quem}?"
                )

        if pessoa and len(pessoa.split()) >= 2:
            pedido["email"] = gerar_email(pessoa)

    ctx.state["pedido_parcial"] = pedido
    if problemas:
        return Event(output={"mensagem": " ".join(problemas)}, route="perguntar")

    ctx.state["pedido"] = pedido
    auditoria.registrar(pedido_id, "pedido_estruturado", pedido, chave="pedido_estruturado")
    return Event(output=pedido, route=tipo)


@node(rerun_on_resume=True)
async def perguntar(ctx: Context, node_input: Any):
    """Pausa o fluxo com uma pendência `dado_faltante` e retoma com a resposta do RH."""
    pedido_id = _pedido_id(ctx)
    pendencia = ctx.state.get("pendencia")
    if pendencia and pendencia["tipo"] == "dado_faltante" and pendencia["id"] in ctx.resume_inputs:
        resposta = ctx.resume_inputs[pendencia["id"]]
        texto = resposta.get("texto") if isinstance(resposta, dict) else str(resposta)
        ctx.state["conversa"] = [*ctx.state.get("conversa", []), {"pergunta": pendencia["mensagem"], "resposta": texto}]
        ctx.state["pendencia"] = None
        auditoria.registrar(pedido_id, "resposta_rh", {"pendencia_id": pendencia["id"], "resposta": texto},
                            chave=f"resposta:{pendencia['id']}")
        yield _texto_para_agente(ctx)
        return

    mensagem = node_input["mensagem"] if isinstance(node_input, dict) else str(node_input)
    pendencia = {"id": f"pend-{uuid.uuid4().hex[:12]}", "tipo": "dado_faltante", "mensagem": mensagem}
    ctx.state["pendencia"] = pendencia
    auditoria.registrar(pedido_id, "pergunta_rh", pendencia, chave=f"pergunta:{pendencia['id']}")
    yield RequestInput(interrupt_id=pendencia["id"], message=mensagem, payload=pendencia)


# ----------------------------------------------------------------------
# Admissão
# ----------------------------------------------------------------------


@node
async def calcular_acessos(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    """Garantia 1: a lista de acessos sai da política, em código."""
    plano = calcular_plano(node_input["email"], node_input["time"], node_input["nivel"])
    auditoria.registrar(_pedido_id(ctx), "acessos_calculados_pela_politica", plano.para_dict(), chave="plano")
    ctx.state["plano"] = plano.para_dict()
    return plano.para_dict()


def _guardar(ctx: Context, chave: str, itens: list[str]) -> None:
    ctx.state[chave] = itens


@node(retry_config=RETRY_SISTEMAS)
async def provisionar_email(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    plano = PlanoAcessos.de_dict(node_input)
    criados: list[str] = []
    async with ClienteSistemas(_pedido_id(ctx)) as cliente:
        if plano.conta_email:
            await cliente.garantir_conta_email(plano.email)
            criados.append(f"email:{plano.email}")
    _guardar(ctx, "criados_email", criados)
    return {"sistema": "email", "criados": criados}


@node(retry_config=RETRY_SISTEMAS)
async def provisionar_github(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    plano = PlanoAcessos.de_dict(node_input)
    async with ClienteSistemas(_pedido_id(ctx)) as cliente:
        await em_paralelo(*(cliente.garantir_membro_github(t, plano.email) for t in plano.times_github))
    criados = [f"github:{t}" for t in plano.times_github]
    _guardar(ctx, "criados_github", criados)
    return {"sistema": "github", "criados": criados}


@node(retry_config=RETRY_SISTEMAS)
async def provisionar_chat(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    plano = PlanoAcessos.de_dict(node_input)
    async with ClienteSistemas(_pedido_id(ctx)) as cliente:
        await em_paralelo(*(cliente.garantir_membro_chat(c, plano.email) for c in plano.canais))
    criados = [f"chat:{c}" for c in plano.canais]
    _guardar(ctx, "criados_chat", criados)
    return {"sistema": "chat", "criados": criados}


@node(retry_config=RETRY_SISTEMAS)
async def provisionar_nuvem(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    plano = PlanoAcessos.de_dict(node_input)
    async with ClienteSistemas(_pedido_id(ctx)) as cliente:
        await em_paralelo(*(cliente.garantir_papel_nuvem(p, plano.email) for p in plano.papeis_nuvem))
    criados = [f"nuvem:{p}" for p in plano.papeis_nuvem]
    _guardar(ctx, "criados_nuvem", criados)
    return {"sistema": "nuvem", "criados": criados}


@node(rerun_on_resume=True)
async def aprovacao_gestor(ctx: Context, node_input: dict[str, Any]):
    """Garantia 2: sensível só com o gestor. Pausa apenas este ramo."""
    pedido_id = _pedido_id(ctx)
    plano = PlanoAcessos.de_dict(node_input)
    if not plano.tem_sensiveis():
        yield {"decisao": "nao_necessaria", "aprovado": False, "plano": plano.para_dict()}
        return

    pendencia = ctx.state.get("pendencia")
    if pendencia and pendencia["tipo"] == "aprovacao" and pendencia["id"] in ctx.resume_inputs:
        resposta = ctx.resume_inputs[pendencia["id"]]
        aprovado = resposta.get("aprovado") is True if isinstance(resposta, dict) else False
        decisao = {
            "pendencia_id": pendencia["id"],
            "gestor": pendencia["gestor"],
            "aprovado": aprovado,
            "acessos_sensiveis": pendencia["acessos_sensiveis"],
        }
        ctx.state["decisao_gestor"] = decisao
        ctx.state["pendencia"] = None
        auditoria.registrar(pedido_id, "decisao_gestor", decisao, chave=f"decisao:{pendencia['id']}")
        yield {"decisao": "aprovado" if aprovado else "recusado", "aprovado": aprovado, "plano": plano.para_dict()}
        return

    pedido = ctx.state["pedido"]
    gestor = pedido["gestor"]
    sensiveis = plano.descrever_sensiveis()
    pendencia = {
        "id": f"aprov-{uuid.uuid4().hex[:12]}",
        "tipo": "aprovacao",
        "mensagem": (
            f"{gestor['nome']}, gestor(a) do time {pedido['time']}, precisa aprovar os acessos sensíveis "
            f"de {pedido['pessoa']}: {', '.join(sensiveis)}."
        ),
        "gestor": gestor,
        "acessos_sensiveis": sensiveis,
    }
    ctx.state["pendencia"] = pendencia
    auditoria.registrar(pedido_id, "aprovacao_solicitada", pendencia, chave=f"aprovacao:{pendencia['id']}")
    yield RequestInput(interrupt_id=pendencia["id"], message=pendencia["mensagem"], payload=pendencia)


@node(retry_config=RETRY_SISTEMAS)
async def provisionar_sensiveis(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    plano = PlanoAcessos.de_dict(node_input["plano"])
    if not node_input.get("aprovado"):
        _guardar(ctx, "criados_sensiveis", [])
        return {"sistema": "sensiveis", "criados": [], "decisao": node_input.get("decisao")}
    async with ClienteSistemas(_pedido_id(ctx)) as cliente:
        await em_paralelo(
            *(cliente.garantir_membro_github(t, plano.email) for t in plano.sensiveis_github),
            *(cliente.garantir_membro_chat(c, plano.email) for c in plano.sensiveis_canais),
            *(cliente.garantir_papel_nuvem(p, plano.email) for p in plano.sensiveis_nuvem),
        )
    criados = plano.descrever_sensiveis()
    _guardar(ctx, "criados_sensiveis", criados)
    return {"sistema": "sensiveis", "criados": criados, "decisao": node_input.get("decisao")}


juntar_admissao = JoinNode(name="juntar_admissao")


@node
async def concluir_admissao(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    criados = [item for saida in node_input.values() for item in saida.get("criados", [])]
    ctx.state["situacao"] = "concluido"
    auditoria.registrar(_pedido_id(ctx), "pedido_concluido", {"criados": criados}, chave="concluido")
    return {"situacao": "concluido", "criados": criados}


# ----------------------------------------------------------------------
# Desligamento
# ----------------------------------------------------------------------


@node
async def planejar_revogacao(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    """Garantia 5: procura a pessoa em todo time e canal que a política cita."""
    universo = universo_da_politica()
    plano = {"email": node_input["email"], **universo}
    auditoria.registrar(_pedido_id(ctx), "revogacao_planejada", plano, chave="plano_revogacao")
    return plano


@node(retry_config=RETRY_SISTEMAS)
async def revogar_email(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    async with ClienteSistemas(_pedido_id(ctx)) as cliente:
        resultado = await cliente.remover_conta_email(node_input["email"])
    revogados = [f"email:{node_input['email']}"] if resultado == "removido" else []
    _guardar(ctx, "revogados_email", revogados)
    return {"sistema": "email", "revogados": revogados}


@node(retry_config=RETRY_SISTEMAS)
async def revogar_github(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    times = node_input["times_github"]
    async with ClienteSistemas(_pedido_id(ctx)) as cliente:
        resultados = await em_paralelo(*(cliente.remover_membro_github(t, node_input["email"]) for t in times))
    revogados = [f"github:{t}" for t, r in zip(times, resultados) if r == "removido"]
    _guardar(ctx, "revogados_github", revogados)
    return {"sistema": "github", "revogados": revogados}


@node(retry_config=RETRY_SISTEMAS)
async def revogar_chat(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    canais = node_input["canais"]
    async with ClienteSistemas(_pedido_id(ctx)) as cliente:
        resultados = await em_paralelo(*(cliente.remover_membro_chat(c, node_input["email"]) for c in canais))
    revogados = [f"chat:{c}" for c, r in zip(canais, resultados) if r == "removido"]
    _guardar(ctx, "revogados_chat", revogados)
    return {"sistema": "chat", "revogados": revogados}


@node(retry_config=RETRY_SISTEMAS)
async def revogar_nuvem(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    async with ClienteSistemas(_pedido_id(ctx)) as cliente:
        papeis = await cliente.remover_papeis_nuvem(node_input["email"])
    revogados = [f"nuvem:{p}" for p in papeis]
    _guardar(ctx, "revogados_nuvem", revogados)
    return {"sistema": "nuvem", "revogados": revogados}


juntar_desligamento = JoinNode(name="juntar_desligamento")


@node
async def concluir_desligamento(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    revogados = [item for saida in node_input.values() for item in saida.get("revogados", [])]
    ctx.state["situacao"] = "concluido"
    auditoria.registrar(_pedido_id(ctx), "pedido_concluido", {"revogados": revogados}, chave="concluido")
    return {"situacao": "concluido", "revogados": revogados}


# ----------------------------------------------------------------------
# Grafo e App
# ----------------------------------------------------------------------

SISTEMAS_ADMISSAO = (provisionar_email, provisionar_github, provisionar_chat, provisionar_nuvem)
SISTEMAS_DESLIGAMENTO = (revogar_email, revogar_github, revogar_chat, revogar_nuvem)


def criar_no_interpretar(agente: LlmAgent):
    """Nó que roda o agente numa ramificação própria a cada rodada.

    Limitação do ADK 2.9.2: com o App resumível, um LlmAgent posto direto como
    nó de um ciclo (interpretar -> conferir -> perguntar -> interpretar) roda
    sempre na mesma invocação e no mesmo branch. Na segunda rodada o fluxo do
    LLM enxerga a chamada `set_model_response` da rodada anterior como
    pendente e a "repete" sem chamar o modelo, devolvendo a extração antiga e
    ignorando a resposta do RH. Rodar o agente com `ctx.run_node` em um
    sub-branch e um escopo de isolamento por rodada (derivados do run_id deste
    nó, que é estável na retomada) dá a cada rodada um histórico limpo.
    """

    @node(name="interpretar", rerun_on_resume=True)
    async def interpretar(ctx: Context, node_input: str) -> Any:
        rodada = f"rodada_{ctx.run_id}"
        return await ctx.run_node(
            agente,
            node_input=node_input,
            run_id=rodada,
            use_sub_branch=True,
            override_isolation_scope=f"interpretacao:{ctx.session.id}:{rodada}",
        )

    return interpretar


def criar_workflow() -> Workflow:
    interpretar = criar_no_interpretar(criar_interpretador())
    return Workflow(
        name="esteira_acessos",
        description="Pedido do RH em texto livre -> acessos da política, criados uma única vez.",
        edges=[
            (START, receber, interpretar, conferir),
            (conferir, {
                "perguntar": perguntar,
                "reinterpretar": interpretar,
                "admissao": calcular_acessos,
                "desligamento": planejar_revogacao,
            }),
            (perguntar, interpretar),
            # Admissão: quatro sistemas + aprovação em paralelo, depois a junção.
            (calcular_acessos, (*SISTEMAS_ADMISSAO, aprovacao_gestor)),
            (aprovacao_gestor, provisionar_sensiveis),
            ((*SISTEMAS_ADMISSAO, provisionar_sensiveis), juntar_admissao, concluir_admissao),
            # Desligamento: quatro sistemas em paralelo, depois a junção.
            (planejar_revogacao, SISTEMAS_DESLIGAMENTO),
            (SISTEMAS_DESLIGAMENTO, juntar_desligamento, concluir_desligamento),
        ],
    )


def criar_app() -> App:
    return App(
        name="esteira_acessos",
        root_agent=criar_workflow(),
        plugins=[auditoria.AuditoriaPlugin()],
        resumability_config=ResumabilityConfig(is_resumable=True),
    )
