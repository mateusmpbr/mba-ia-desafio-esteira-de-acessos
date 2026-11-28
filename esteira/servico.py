"""Camada entre a API e o ADK: sessões persistentes, Runner e retomada de pausas.

Cada pedido é uma sessão do ADK guardada em SQLite (`var/esteira-sessoes.db`),
com o id da sessão servindo de `pedido_id`. Uma pausa do workflow
(`RequestInput`) fica registrada nos eventos da sessão; para retomá-la, a API
manda ao Runner uma `FunctionResponse` com o id da pendência e o nome
`adk_request_input`, que é como um cliente responde a uma pausa fora do
`adk web`. Como tudo está no SQLite, a pendência sobrevive ao reinício da API.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from typing import Any

from google.adk.runners import Runner
from google.adk.sessions import Session
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.genai import types

from . import auditoria, config
from .workflow import criar_app

logger = logging.getLogger("esteira.servico")

NOME_RESPOSTA_PAUSA = "adk_request_input"
SISTEMAS = ("email", "github", "chat", "nuvem", "sensiveis")


class PedidoNaoEncontrado(Exception):
    pass


class PendenciaInexistente(Exception):
    pass


class RespostaInvalida(Exception):
    pass


class Esteira:
    def __init__(self) -> None:
        config.DIR_VAR.mkdir(parents=True, exist_ok=True)
        self.app = criar_app()
        self.sessoes = SqliteSessionService(str(config.DB_SESSOES))
        self.runner = Runner(app=self.app, session_service=self.sessoes)
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def fechar(self) -> None:
        await self.runner.close()

    # ------------------------------------------------------------------

    async def _sessao(self, pedido_id: str) -> Session:
        if not auditoria.pedido_existe(pedido_id):
            raise PedidoNaoEncontrado(pedido_id)
        sessao = await self.sessoes.get_session(
            app_name=self.app.name, user_id=config.USUARIO_RH, session_id=pedido_id
        )
        if sessao is None:
            raise PedidoNaoEncontrado(pedido_id)
        return sessao

    async def _executar(self, pedido_id: str, mensagem: types.Content) -> None:
        try:
            async for _ in self.runner.run_async(
                user_id=config.USUARIO_RH, session_id=pedido_id, new_message=mensagem
            ):
                pass
        except Exception as erro:  # noqa: BLE001 - qualquer falha vira situação "falhou"
            logger.exception("pedido %s falhou", pedido_id)
            auditoria.marcar_erro(pedido_id, f"{type(erro).__name__}: {erro}")
            auditoria.registrar(pedido_id, "falha", {"erro": f"{type(erro).__name__}: {erro}"})

    # ------------------------------------------------------------------

    async def abrir(self, texto: str) -> dict[str, Any]:
        sessao = await self.sessoes.create_session(app_name=self.app.name, user_id=config.USUARIO_RH)
        pedido_id = sessao.id
        auditoria.criar_pedido(pedido_id, texto)
        auditoria.registrar(pedido_id, "pedido_recebido", {"texto": texto})
        async with self._locks[pedido_id]:
            await self._executar(pedido_id, types.Content(role="user", parts=[types.Part(text=texto)]))
        return await self.consultar(pedido_id)

    async def responder(self, pedido_id: str, pendencia_id: str, resposta: dict[str, Any]) -> dict[str, Any]:
        async with self._locks[pedido_id]:
            sessao = await self._sessao(pedido_id)
            pendencia = sessao.state.get("pendencia")
            if not pendencia or pendencia.get("id") != pendencia_id or auditoria.erro_do_pedido(pedido_id):
                raise PendenciaInexistente(pendencia_id)
            if pendencia["tipo"] == "aprovacao":
                if not isinstance(resposta.get("aprovado"), bool):
                    raise RespostaInvalida('a resposta de aprovação é {"aprovado": true} ou {"aprovado": false}')
                carga = {"aprovado": resposta["aprovado"]}
            else:
                texto = resposta.get("texto")
                if not isinstance(texto, str) or not texto.strip():
                    raise RespostaInvalida('a resposta de dado faltante é {"texto": "..."}')
                carga = {"texto": texto.strip()}
            auditoria.registrar(
                pedido_id, "resposta_recebida", {"pendencia_id": pendencia_id, "tipo": pendencia["tipo"], "resposta": carga}
            )
            mensagem = types.Content(
                role="user",
                parts=[
                    types.Part(
                        function_response=types.FunctionResponse(
                            id=pendencia_id, name=NOME_RESPOSTA_PAUSA, response=carga
                        )
                    )
                ],
            )
            await self._executar(pedido_id, mensagem)
        return await self.consultar(pedido_id)

    async def consultar(self, pedido_id: str) -> dict[str, Any]:
        sessao = await self._sessao(pedido_id)
        estado = sessao.state
        pendencia = estado.get("pendencia")
        if auditoria.erro_do_pedido(pedido_id):
            situacao, pendencia = "falhou", None
        elif pendencia:
            situacao = "aguardando_resposta"
        elif estado.get("situacao") == "concluido":
            situacao = "concluido"
        else:
            situacao = "falhou"

        pedido = estado.get("pedido") or estado.get("pedido_parcial")
        if pedido:
            pedido = {k: v for k, v in pedido.items() if k != "gestor"}
        criados = [i for s in SISTEMAS for i in estado.get(f"criados_{s}") or []]
        revogados = [i for s in SISTEMAS for i in estado.get(f"revogados_{s}") or []]
        return {
            "pedido_id": pedido_id,
            "situacao": situacao,
            "pendencia": pendencia,
            "pedido": pedido,
            "acessos": {"criados": criados, "revogados": revogados},
        }

    async def trilha(self, pedido_id: str) -> list[dict[str, Any]]:
        await self._sessao(pedido_id)
        return auditoria.trilha(pedido_id)
