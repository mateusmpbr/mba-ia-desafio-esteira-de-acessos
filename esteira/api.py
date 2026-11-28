"""API HTTP da esteira de acessos (http://localhost:8000)."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import config
from .servico import Esteira, PedidoNaoEncontrado, PendenciaInexistente, RespostaInvalida

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
for ruidoso in ("httpx", "google_adk", "google_genai", "mcp"):
    logging.getLogger(ruidoso).setLevel(logging.WARNING)


class NovoPedido(BaseModel):
    texto: str = Field(min_length=1)


class Resposta(BaseModel):
    pendencia_id: str
    resposta: dict[str, Any]


@asynccontextmanager
async def ciclo_de_vida(app: FastAPI):
    app.state.esteira = Esteira()
    try:
        yield
    finally:
        await app.state.esteira.fechar()


app = FastAPI(title="Esteira de acessos da Nimbus", lifespan=ciclo_de_vida)


def _esteira(request: Request) -> Esteira:
    return request.app.state.esteira


@app.exception_handler(PedidoNaoEncontrado)
async def _nao_encontrado(_: Request, erro: PedidoNaoEncontrado) -> JSONResponse:
    return JSONResponse(status_code=404, content={"erro": f"pedido não encontrado: {erro}"})


@app.exception_handler(PendenciaInexistente)
async def _sem_pendencia(_: Request, erro: PendenciaInexistente) -> JSONResponse:
    return JSONResponse(status_code=409, content={"erro": f"não existe pendência {erro} neste pedido"})


@app.exception_handler(RespostaInvalida)
async def _resposta_invalida(_: Request, erro: RespostaInvalida) -> JSONResponse:
    return JSONResponse(status_code=422, content={"erro": str(erro)})


@app.post("/pedidos", status_code=201)
async def abrir_pedido(corpo: NovoPedido, request: Request) -> dict[str, Any]:
    return await _esteira(request).abrir(corpo.texto)


@app.post("/pedidos/{pedido_id}/respostas")
async def responder_pendencia(pedido_id: str, corpo: Resposta, request: Request) -> dict[str, Any]:
    return await _esteira(request).responder(pedido_id, corpo.pendencia_id, corpo.resposta)


@app.get("/pedidos/{pedido_id}")
async def consultar_pedido(pedido_id: str, request: Request) -> dict[str, Any]:
    return await _esteira(request).consultar(pedido_id)


@app.get("/pedidos/{pedido_id}/trilha")
async def consultar_trilha(pedido_id: str, request: Request) -> list[dict[str, Any]]:
    return await _esteira(request).trilha(pedido_id)


def main() -> None:
    print(f"Esteira de acessos em http://localhost:{config.API_PORTA}")
    uvicorn.run(app, host=config.API_HOST, port=config.API_PORTA)


if __name__ == "__main__":
    main()
