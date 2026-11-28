"""Trilha de auditoria por pedido, persistida em SQLite (`var/esteira-auditoria.db`).

Duas fontes alimentam a trilha:

- `AuditoriaPlugin`, um plugin do ADK registrado no `App`, que vê cada evento
  do workflow (saída de cada nó) e cada ferramenta MCP chamada pelo agente;
- chamadas explícitas a `registrar` nos pontos que o plugin não enxerga bem:
  o pedido estruturado conferido, as perguntas e respostas do RH, a decisão
  do gestor e cada chamada HTTP aos sistemas, com o resultado.

Como o arquivo é SQLite, a trilha sobrevive ao reinício da API.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

from google.adk.agents.invocation_context import InvocationContext
from google.adk.events import Event
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext

from . import config

logger = logging.getLogger("esteira.auditoria")

_lock = threading.Lock()
_conexao: sqlite3.Connection | None = None


def _db() -> sqlite3.Connection:
    global _conexao
    if _conexao is None:
        config.DIR_VAR.mkdir(parents=True, exist_ok=True)
        _conexao = sqlite3.connect(config.DB_AUDITORIA, check_same_thread=False, isolation_level=None)
        _conexao.execute("PRAGMA journal_mode=WAL")
        _conexao.executescript(
            """
            CREATE TABLE IF NOT EXISTS pedidos (
                id TEXT PRIMARY KEY,
                criado_em TEXT NOT NULL,
                texto TEXT NOT NULL,
                erro TEXT
            );
            CREATE TABLE IF NOT EXISTS trilha (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                pedido_id TEXT NOT NULL,
                horario TEXT NOT NULL,
                etapa TEXT NOT NULL,
                detalhe TEXT NOT NULL,
                chave TEXT,
                UNIQUE (pedido_id, chave)
            );
            CREATE INDEX IF NOT EXISTS trilha_pedido ON trilha (pedido_id, seq);
            """
        )
    return _conexao


def agora() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def registrar(pedido_id: str, etapa: str, detalhe: Any, chave: str | None = None) -> None:
    """Acrescenta um item à trilha. Com `chave`, o item é gravado uma vez só."""
    texto = json.dumps(detalhe, ensure_ascii=False, default=str)
    with _lock:
        _db().execute(
            "INSERT OR IGNORE INTO trilha (pedido_id, horario, etapa, detalhe, chave) VALUES (?, ?, ?, ?, ?)",
            (pedido_id, agora(), etapa, texto, chave),
        )
    logger.info("[%s] %s %s", pedido_id[:8], etapa, texto[:300])


def trilha(pedido_id: str) -> list[dict[str, Any]]:
    with _lock:
        linhas = _db().execute(
            "SELECT horario, etapa, detalhe FROM trilha WHERE pedido_id = ? ORDER BY seq", (pedido_id,)
        ).fetchall()
    return [{"horario": h, "etapa": e, "detalhe": json.loads(d)} for h, e, d in linhas]


def criar_pedido(pedido_id: str, texto: str) -> None:
    with _lock:
        _db().execute(
            "INSERT INTO pedidos (id, criado_em, texto) VALUES (?, ?, ?)", (pedido_id, agora(), texto)
        )


def pedido_existe(pedido_id: str) -> bool:
    with _lock:
        return _db().execute("SELECT 1 FROM pedidos WHERE id = ?", (pedido_id,)).fetchone() is not None


def marcar_erro(pedido_id: str, erro: str | None) -> None:
    with _lock:
        _db().execute("UPDATE pedidos SET erro = ? WHERE id = ?", (erro, pedido_id))


def erro_do_pedido(pedido_id: str) -> str | None:
    with _lock:
        linha = _db().execute("SELECT erro FROM pedidos WHERE id = ?", (pedido_id,)).fetchone()
    return linha[0] if linha else None


class AuditoriaPlugin(BasePlugin):
    """Plugin do ADK que grava na trilha a saída de cada nó e as consultas do agente ao MCP."""

    def __init__(self) -> None:
        super().__init__(name="auditoria")

    async def on_event_callback(self, *, invocation_context: InvocationContext, event: Event) -> Event | None:
        pedido_id = invocation_context.session.id
        caminho = event.node_info.path if event.node_info else None
        if caminho and event.output is not None:
            # Na retomada o ADK reapresenta as saídas já gravadas; a chave pelo
            # caminho do nó (que inclui o número da execução) evita repetir.
            registrar(pedido_id, "no_concluido", {"no": caminho, "saida": event.output}, chave=f"no:{caminho}")
        if event.error_code or event.error_message:
            registrar(pedido_id, "erro_evento", {"no": caminho, "codigo": event.error_code, "mensagem": event.error_message})
        return None

    async def before_tool_callback(
        self, *, tool: BaseTool, tool_args: dict[str, Any], tool_context: ToolContext
    ) -> dict[str, Any] | None:
        registrar(tool_context.session.id, "agente_consulta_diretorio", {"ferramenta": tool.name, "argumentos": tool_args})
        return None

    async def after_tool_callback(
        self, *, tool: BaseTool, tool_args: dict[str, Any], tool_context: ToolContext, result: dict[str, Any]
    ) -> dict[str, Any] | None:
        registrar(tool_context.session.id, "agente_resposta_diretorio", {"ferramenta": tool.name, "resultado": result})
        return None

    async def on_tool_error_callback(
        self, *, tool: BaseTool, tool_args: dict[str, Any], tool_context: ToolContext, error: Exception
    ) -> dict[str, Any] | None:
        registrar(tool_context.session.id, "agente_erro_ferramenta", {"ferramenta": tool.name, "erro": str(error)})
        return None
