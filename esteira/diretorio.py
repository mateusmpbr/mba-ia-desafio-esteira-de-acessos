"""Cliente MCP do diretório da Nimbus, usado pelo código para conferir o pedido.

O agente também consulta o diretório pelo MCP (via `McpToolset`), mas a
conferência que libera o pedido é feita aqui, em código, pelo mesmo servidor.
Nada lê `dados/diretorio.json` direto.
"""

from __future__ import annotations

import json
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from . import config


class DiretorioIndisponivel(RuntimeError):
    pass


async def chamar(ferramenta: str, argumentos: dict[str, Any] | None = None) -> dict[str, Any]:
    try:
        async with streamablehttp_client(config.DIRETORIO_MCP_URL) as (leitura, escrita, _):
            async with ClientSession(leitura, escrita) as sessao:
                await sessao.initialize()
                resultado = await sessao.call_tool(ferramenta, argumentos or {})
    except Exception as erro:  # noqa: BLE001 - qualquer falha de transporte vira indisponibilidade
        raise DiretorioIndisponivel(f"diretório MCP indisponível em {config.DIRETORIO_MCP_URL}: {erro}") from erro
    if resultado.isError:
        raise DiretorioIndisponivel(f"erro na ferramenta {ferramenta}: {resultado.content}")
    if resultado.structuredContent is not None:
        dados = resultado.structuredContent
        # FastMCP embrulha retornos em {"result": ...} quando não são objetos.
        return dados.get("result", dados) if isinstance(dados, dict) and set(dados) == {"result"} else dados
    texto = "".join(getattr(c, "text", "") for c in resultado.content)
    return json.loads(texto)


async def listar_times() -> list[dict[str, Any]]:
    return (await chamar("listar_times"))["times"]


async def consultar_time(nome_ou_id: str) -> dict[str, Any]:
    return await chamar("consultar_time", {"nome_ou_id": nome_ou_id})


async def listar_cargos() -> dict[str, Any]:
    return await chamar("listar_cargos")


async def consultar_colaborador(nome_ou_email: str) -> dict[str, Any]:
    return await chamar("consultar_colaborador", {"nome_ou_email": nome_ou_email})
