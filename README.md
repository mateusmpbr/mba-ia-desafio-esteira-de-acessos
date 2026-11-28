# Esteira de acessos da Nimbus

Um pedido de admissão ou de desligamento chega do RH em texto livre e termina com a pessoa tendo exatamente os acessos que `dados/politica.json` prevê, nos quatro sistemas, criados uma vez só. O que é sensível passa antes pelo gestor do time.

A solução é feita com **Google ADK 2.9.2** (versão exata em [pyproject.toml](pyproject.toml)), modelos Gemini pelo Google AI Studio e FastAPI. Tudo fica no pacote [esteira/](esteira/), que não importa nada de `nimbus/`.

O modelo lê o pedido, a política decide os acessos e o código garante que cada um aconteça uma vez só.

---

## Arquitetura

### Peças

| Arquivo | Papel |
|---|---|
| [esteira/api.py](esteira/api.py) | API HTTP (FastAPI) com as quatro rotas do contrato. |
| [esteira/servico.py](esteira/servico.py) | Liga a API ao ADK: `Runner`, `App`, sessões em SQLite e retomada das pausas. |
| [esteira/workflow.py](esteira/workflow.py) | O grafo do workflow (`Workflow` do ADK 2) com todos os nós. |
| [esteira/agente.py](esteira/agente.py) | O único agente (`LlmAgent`): lê o texto e devolve `PedidoExtraido`, usando o MCP do diretório. |
| [esteira/diretorio.py](esteira/diretorio.py) | Cliente MCP que o código usa para conferir o que o agente extraiu. |
| [esteira/politica.py](esteira/politica.py) | Política aplicada em código e regra do e-mail. |
| [esteira/sistemas.py](esteira/sistemas.py) | Cliente dos quatro sistemas, com uma estratégia de idempotência por sistema e com repetição. |
| [esteira/auditoria.py](esteira/auditoria.py) | Trilha por pedido em SQLite e `AuditoriaPlugin`, o plugin do ADK. |

### O grafo

```
START
  │
receber ──► interpretar ──► conferir ──┬─ "perguntar" ──► perguntar ──(resposta do RH)──► interpretar
                ▲                      ├─ "reinterpretar" ─────────────────────────────────┘ (saída vazia do modelo)
                │                      │
                                       ├─ "admissao" ──► calcular_acessos ──┬──► provisionar_email ───────────────┐
                                       │                                    ├──► provisionar_github ──────────────┤
                                       │                                    ├──► provisionar_chat ────────────────┤
                                       │                                    ├──► provisionar_nuvem ───────────────┤
                                       │                                    └──► aprovacao_gestor ──► provisionar_sensiveis
                                       │                                                                          ▼
                                       │                                      juntar_admissao (JoinNode) ──► concluir_admissao
                                       │
                                       └─ "desligamento" ──► planejar_revogacao ──┬──► revogar_email ──┐
                                                                                  ├──► revogar_github ─┤
                                                                                  ├──► revogar_chat ───┤
                                                                                  └──► revogar_nuvem ──┘
                                                                  juntar_desligamento (JoinNode) ──► concluir_desligamento
```

O grafo é montado em `criar_workflow` ([esteira/workflow.py:463-485](esteira/workflow.py#L463-L485)), com a sintaxe de arestas do ADK 2: tupla para encadear, tupla aninhada para abrir ramos paralelos, dicionário para rotear e `JoinNode` para juntar.

### Os nós e o motivo de cada um

| Nó | Tipo | O que faz | Por quê |
|---|---|---|---|
| `receber` | código | Guarda o texto original e zera a conversa com o RH. | Monta a entrada do agente, que sempre inclui o pedido original e as perguntas e respostas acumuladas. |
| `interpretar` | código que roda o agente `interpretador` | Transforma o texto em `PedidoExtraido` (tipo, pessoa, time, cargo, nível). | É a única parte que precisa de linguagem natural. O agente usa o `McpToolset` do diretório (`listar_times`, `consultar_time`, `listar_cargos`, `consultar_colaborador`) para traduzir "engenheira de software plena no time de Risco" nos ids oficiais. O `output_schema` limita a resposta a esses cinco campos, então o modelo não tem onde citar acesso. |
| `conferir` | código | Confere cada campo no diretório pelo MCP ([esteira/diretorio.py](esteira/diretorio.py)) e gera o e-mail. Roteia para `perguntar`, `admissao` ou `desligamento`. | A decisão de que o pedido está completo e válido é determinística. Um time citado que não existe ("Jurídico") vira pergunta, nunca um time parecido. |
| `perguntar` | código + `RequestInput` | Abre a pendência `dado_faltante` e pausa. Na retomada, junta a resposta à conversa e volta para `interpretar`. | É o laço de esclarecimento. Nada é criado antes de `conferir` liberar. |
| `calcular_acessos` | código | Aplica `todos` + `por_time` + `por_nivel` e separa os sensíveis. | É a Garantia 1. |
| `provisionar_*` (4) | código | Um nó por sistema, todos disparados juntos. | É a Garantia 4: os sistemas são atendidos em paralelo pelo próprio grafo, cada um com o seu `RetryConfig`. |
| `aprovacao_gestor` | código + `RequestInput` | Se o plano tem sensíveis, abre a pendência `aprovacao` com o gestor e os acessos. Na retomada, grava a decisão. | No ADK, a pausa vale só para o ramo do nó. Por isso fica num ramo irmão dos quatro sistemas, que terminam enquanto a decisão não chega. |
| `provisionar_sensiveis` | código | Cria os sensíveis só se `aprovado` for `true`. Se não, sai vazio. | Ter sempre esse nó, mesmo sem nada a criar, mantém a junção com o mesmo conjunto de predecessores em qualquer caso. |
| `juntar_admissao` / `juntar_desligamento` | `JoinNode` | Esperam todos os ramos. | O pedido só conclui quando todos os sistemas terminaram. |
| `planejar_revogacao` + `revogar_*` (4) | código | Revogam em paralelo tudo o que a pessoa tem, procurando em todos os times e canais que a política cita. | É a Garantia 5. |
| `concluir_*` | código | Marcam `situacao = concluido` e fecham a trilha. | |

### Execução, sessões e retomada

- `servico.Esteira` cria o `App` (com o `Workflow` como raiz, o `AuditoriaPlugin` e `ResumabilityConfig(is_resumable=True)`), um `Runner` e um `SqliteSessionService` em `var/esteira-sessoes.db`. Cada pedido é uma sessão, e o `pedido_id` é o id dela.
- `POST /pedidos` roda o workflow até ele terminar ou até todos os ramos ativos pararem numa pausa. Por isso a chamada só devolve quando o pedido conclui ou espera uma resposta humana.
- Uma pausa é um evento `adk_request_input` na sessão. Para retomar, `POST /pedidos/{id}/respostas` manda ao Runner uma `FunctionResponse` com o id da pendência e o nome `adk_request_input` ([esteira/servico.py:89-118](esteira/servico.py#L89-L118)). É assim que um cliente responde a uma pausa fora do `adk web`. O ADK reconstrói o estado dos nós a partir dos eventos gravados: o que já terminou é reaproveitado sem rodar de novo, e só o nó pausado roda outra vez (`rerun_on_resume=True`).
- A pendência aberta fica em `state["pendencia"]` da sessão. A rota de respostas só aceita o id dessa pendência. Qualquer outro, inclusive o de uma pendência já respondida, recebe `409` sem chegar ao Runner.

### Por que um agente só

Só a leitura do texto precisa de modelo. Tudo o que decide acesso, aprovação, idempotência e paralelismo é código, o que deixa o fluxo do avaliador em poucas chamadas ao modelo, uma ou duas por rodada de interpretação.

---

## Garantias

### Garantia 1: quem decide acesso é a política

- **Onde:** `calcular_plano` em [esteira/politica.py:60-90](esteira/politica.py#L60-L90), chamado pelo nó `calcular_acessos` em [esteira/workflow.py:239-245](esteira/workflow.py#L239-L245).
- **Como:** lê `dados/politica.json`, soma `todos` + `por_time[time]` + `por_nivel[nivel]` sem repetir e separa o que está em `sensiveis`. Os nós `provisionar_*` só executam esse plano.
- **Por que não depende do modelo:** o agente devolve só `PedidoExtraido` ([esteira/agente.py](esteira/agente.py)), que não tem campo de acesso. Time e nível passam pelo diretório em `conferir` antes de chegar à política. Se o modelo errar o time, o pior que acontece é uma pergunta ao RH. Ele não consegue acrescentar nem remover acesso.

### Garantia 2: nada sensível sem o gestor

- **Onde:** os nós `aprovacao_gestor` e `provisionar_sensiveis` em [esteira/workflow.py:294-351](esteira/workflow.py#L294-L351) e as arestas em [esteira/workflow.py:478-480](esteira/workflow.py#L478-L480).
- **Como:** `aprovacao_gestor` é um ramo irmão dos quatro sistemas. Ele emite `RequestInput` com o gestor do time, que vem do diretório pelo MCP (`consultar_time`), e com a lista de sensíveis. A pendência sai em `pendencia.gestor` e `pendencia.acessos_sensiveis`. Os outros quatro ramos terminam e a API responde `aguardando_resposta`. Na retomada, `provisionar_sensiveis` só cria alguma coisa se `aprovado is True`. Com `false`, o nó sai vazio, a junção conclui e o pedido termina sem erro.
- **Reinício:** a sessão e os eventos ficam em SQLite. Depois do reinício, o ADK reaproveita o que já foi feito e só o nó de aprovação roda de novo com a resposta ([esteira/servico.py](esteira/servico.py)).
- **Por que não depende do modelo:** o modelo nem participa desse trecho. O que é sensível vem de `politica.json`, e a aprovação só chega pela rota de respostas com o id exato da pendência ([esteira/servico.py:89-104](esteira/servico.py#L89-L104)). Uma segunda resposta recebe `409`.

### Garantia 3: cada acesso acontece uma vez só

- **Onde:** [esteira/sistemas.py](esteira/sistemas.py), com uma estratégia por sistema:
  - e-mail ([sistemas.py:138-163](esteira/sistemas.py#L138-L163)): `409` na criação e `404` na remoção já são o estado desejado;
  - GitHub ([sistemas.py:175-199](esteira/sistemas.py#L175-L199)): `PUT`/`DELETE` são idempotentes;
  - chat ([sistemas.py:211-224](esteira/sistemas.py#L211-L224)): consulta o canal antes de escrever e manda `Idempotency-Key: esteira:{canal}:{email}`, que é determinístico, então repetir depois de um `504` devolve o registro anterior;
  - nuvem ([sistemas.py:253-269](esteira/sistemas.py#L253-L269)): como não há chave de idempotência, **toda tentativa** começa por `GET /nuvem/papeis?email=`. Se a anterior gravou e respondeu `504` (`grava_e_falha`), o papel aparece ali e o `POST` não se repete.
- **Repetição:** `_insistir` ([sistemas.py:121-132](esteira/sistemas.py#L121-L132)) repete `503`, `504`, tempo esgotado e conexão recusada com espera exponencial. Se ainda falhar, a exceção sobe e o `RetryConfig` do nó roda o nó inteiro de novo ([workflow.py:52-58](esteira/workflow.py#L52-L58)). Isso é seguro porque cada operação confere o estado antes de escrever. `em_paralelo` espera todas as chamadas terminarem antes de propagar um erro, para não cancelar uma escrita já enviada.
- **Por que não depende do modelo:** é só código HTTP. Nunca se cria duplicado para limpar depois, e nenhuma chamada do registro chega ao efeito `duplicado`.

### Garantia 4: os quatro sistemas em paralelo

- **Onde:** as arestas `(calcular_acessos, (*SISTEMAS_ADMISSAO, aprovacao_gestor))` e `((*SISTEMAS_ADMISSAO, provisionar_sensiveis), juntar_admissao, concluir_admissao)` em [esteira/workflow.py:478-480](esteira/workflow.py#L478-L480), e as do desligamento em [workflow.py:482-483](esteira/workflow.py#L482-L483).
- **Como:** o ADK agenda os nós de um fan-out como tarefas `asyncio` simultâneas, e o `JoinNode` só dispara quando todos os predecessores terminam. Dentro de cada nó, os itens do mesmo sistema (os canais, os papéis) também vão juntos. No `GET /admin/registro`, as escritas de e-mail, GitHub, chat e nuvem começam com milissegundos de diferença e terminam cerca de 800 ms depois, juntas.
- **Por que não depende do modelo:** o paralelismo é a forma do grafo.

### Garantia 5: desligamento não deixa sobra

- **Onde:** `universo_da_politica` em [esteira/politica.py:93-106](esteira/politica.py#L93-L106), o nó `planejar_revogacao` e os `revogar_*` em [esteira/workflow.py:370-425](esteira/workflow.py#L370-L425), e as remoções em [esteira/sistemas.py](esteira/sistemas.py).
- **Como:** a pessoa é confirmada no diretório pelo MCP (`consultar_colaborador`), que dá o e-mail dela. A revogação procura esse e-mail em **todos** os times do GitHub e canais citados em qualquer bloco da política, inclusive os sensíveis, e remove só onde ele aparece. Na nuvem, lista as atribuições daquele e-mail, remove cada id e consulta de novo até a lista voltar vazia. Toda remoção é por e-mail ou pelo id de uma atribuição daquele e-mail, então ninguém mais é afetado. Com um sistema fora do ar, a mesma política de repetição da Garantia 3 insiste até concluir.
- **Por que não depende do modelo:** o modelo só identifica a pessoa, que o diretório precisa confirmar como ativa. Se não confirmar, o RH recebe uma pergunta.

### Regras de negócio que também ficam no código

- **E-mail (regra 3):** `gerar_email` em [esteira/politica.py:114-120](esteira/politica.py#L114-L120) usa o primeiro nome e o último sobrenome, sem acento e em minúsculas.
- **Pedido incompleto ou inválido (regra 5):** `conferir` em [esteira/workflow.py:109-209](esteira/workflow.py#L109-L209) faz cada campo faltante ou inexistente virar uma frase da pergunta. Nada segue para a criação de acessos enquanto houver problema (`if problemas:` em [workflow.py:204](esteira/workflow.py#L204)).

### Trilha de auditoria

Fica em [esteira/auditoria.py](esteira/auditoria.py), numa tabela `trilha` em `var/esteira-auditoria.db`, e sai por `GET /pedidos/{id}/trilha` como uma lista em ordem de `{horario, etapa, detalhe}`. Duas fontes a alimentam:

- **`AuditoriaPlugin`** (plugin do ADK registrado no `App`): `on_event_callback` grava a saída de cada nó (`no_concluido`), e os callbacks de ferramenta gravam cada consulta do agente ao MCP (`agente_consulta_diretorio` / `agente_resposta_diretorio`). Na retomada, o ADK reapresenta eventos já gravados com ids novos, então o plugin deduplica pelo caminho do nó, que inclui o número da execução.
- **Registros explícitos** nos pontos que interessam à auditoria: `pedido_recebido`, `pedido_extraido_pelo_agente`, `pedido_estruturado`, `pergunta_rh`, `resposta_recebida`, `resposta_rh`, `acessos_calculados_pela_politica`, `aprovacao_solicitada`, `decisao_gestor`, `chamada_sistema` (cada chamada HTTP com sistema, método, caminho, tentativa, status e resultado), `revogacao_planejada`, `pedido_concluido` e `falha`.

### Limitações do framework e como foram contornadas

1. **Agente em laço revia a rodada anterior.** No ADK 2.9.2 com App resumível, um `LlmAgent` posto direto como nó de um ciclo (`interpretar → conferir → perguntar → interpretar`) roda sempre na mesma invocação e no mesmo branch. Na segunda rodada, o fluxo do LLM tomava a chamada `set_model_response` da rodada anterior como pendente e a repetia **sem chamar o modelo**, ignorando a resposta do RH. **Contorno:** o nó `interpretar` é uma função que roda o agente com `ctx.run_node` em um sub-branch e um escopo de isolamento por rodada, derivados do `run_id` do nó, que é estável na retomada (`criar_no_interpretar`, [esteira/workflow.py:436-460](esteira/workflow.py#L436-L460)).
2. **A saída do agente não chega ao plugin como saída de nó.** Por isso o pedido extraído e o pedido estruturado entram na trilha por registro explícito no nó `conferir`, e não só pelo plugin.
3. **Conexão MCP lenta.** O `McpToolset` tenta configurar mTLS com as credenciais padrão do Google Cloud a cada conexão (`GOOGLE_API_USE_CLIENT_CERTIFICATE` vale `true` por padrão ali). Sem credenciais, cada conexão esperava cerca de 12 s pelo servidor de metadados. **Contorno:** [esteira/config.py](esteira/config.py) define `GOOGLE_API_USE_CLIENT_CERTIFICATE=false`, porque o diretório é local e sem TLS.
4. **Saída vazia do modelo.** Modelos menores às vezes devolvem texto vazio depois de chamar uma ferramenta. `conferir` trata isso roteando de volta para `interpretar` até 3 vezes. Depois disso, pergunta ao RH. Além disso, o modelo tem `retry_options` para `429`/`5xx`, e o agente tem `RetryConfig`.
5. **`ResumabilityConfig` ainda é experimental** no ADK 2.9.2 e emite um aviso ao subir. O comportamento usado (pausa, retomada e reaproveitamento do que já terminou depois do reinício) foi validado no fluxo completo do avaliador.

---

## Como rodar

### Pré-requisitos

- Python 3.12 ou superior e [uv](https://docs.astral.sh/uv/).
- Uma chave do Google AI Studio (https://aistudio.google.com/apikey).

### Variáveis do `.env`

Copie o exemplo e preencha a chave:

```
cp .env.example .env
```

| Variável | Obrigatória | Padrão | Uso |
|---|---|---|---|
| `GOOGLE_API_KEY` | sim | | Chave do Google AI Studio. |
| `GOOGLE_GENAI_USE_VERTEXAI` | sim | `FALSE` | Usa o AI Studio, não a Vertex AI. |
| `ESTEIRA_MODELO` | não | `gemini-3.5-flash` | Modelo Gemini do agente. Veja os limites do seu projeto no AI Studio. |
| `ESTEIRA_PORTA` | não | `8000` | Porta da API. |
| `NIMBUS_SISTEMAS_URL` | não | `http://localhost:8100` | Sistemas simulados. |
| `NIMBUS_DIRETORIO_URL` | não | `http://localhost:8765/mcp` | Diretório MCP. |

O `.env` está no `.gitignore`. Só o `.env.example`, sem segredo, é versionado.

### Subir tudo

Use três terminais, todos a partir da raiz do projeto:

```
uv sync

# terminal 1: sistemas simulados (http://localhost:8100)
uv run nimbus-sistemas

# terminal 2: diretório MCP (http://localhost:8765/mcp)
uv run nimbus-diretorio

# terminal 3: a API da esteira (http://localhost:8000)
uv run esteira-api
```

Para reiniciar a API, use Ctrl+C e o mesmo `uv run esteira-api`. Os pedidos, as pendências e a trilha ficam em `var/esteira-sessoes.db` e `var/esteira-auditoria.db`. Para começar do zero, pare a API e apague esses dois arquivos.

### Exemplo

```
curl -s -X POST localhost:8100/admin/reset

curl -s -X POST localhost:8000/pedidos -H 'content-type: application/json' \
  -d '{"texto": "Admissão da Carla Mendes, engenheira de software plena no time de Risco, início em 10/03."}'

uv run nimbus-verificar --pessoa carla.mendes@nimbus.dev --time risco --cargo engenheiro-de-software --nivel pleno
```

Para responder uma pendência:

```
curl -s -X POST localhost:8000/pedidos/<pedido_id>/respostas -H 'content-type: application/json' \
  -d '{"pendencia_id": "<id>", "resposta": {"texto": "É do time de Dados"}}'      # dado_faltante
  -d '{"pendencia_id": "<id>", "resposta": {"aprovado": true}}'                    # aprovacao
```

### Contrato

| Rota | Sucesso | Erros |
|---|---|---|
| `POST /pedidos` `{"texto"}` | `201` + objeto do pedido | `422` corpo inválido |
| `POST /pedidos/{id}/respostas` `{"pendencia_id", "resposta"}` | `200` + objeto do pedido | `404` pedido inexistente, `409` pendência inexistente ou já respondida, `422` resposta fora do formato |
| `GET /pedidos/{id}` | `200` + objeto do pedido | `404` |
| `GET /pedidos/{id}/trilha` | `200` + lista `{horario, etapa, detalhe}` | `404` |

O objeto do pedido tem `pedido_id`, `situacao` (`aguardando_resposta`, `concluido` ou `falhou`), `pendencia` (`null` ou `{id, tipo, mensagem}`, e na aprovação também `gestor` e `acessos_sensiveis`), `pedido` (`tipo`, `pessoa`, `time`, `cargo`, `nivel` e `email`) e `acessos` (`criados` e `revogados`, com itens `sistema:recurso`, como `github:risco` e `nuvem:deploy-producao`).
