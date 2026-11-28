"""Garantia 3: cada acesso acontece uma vez só, mesmo com os sistemas falhando.

Cada sistema da Nimbus trata a chamada repetida de um jeito, então cada um tem
a sua estratégia de idempotência aqui:

- e-mail: `409` na criação e `404` na remoção significam "já está como queremos";
- GitHub: `PUT`/`DELETE` são idempotentes por natureza;
- chat: consulta antes de escrever e manda um `Idempotency-Key` determinístico
  (pessoa + canal), então a repetição depois de um `504` devolve o registro
  anterior em vez de criar outro;
- nuvem: não tem chave de idempotência, então *toda* tentativa de atribuição é
  precedida de um `GET` — se a tentativa anterior gravou e respondeu erro, o
  `GET` mostra o papel e a nova escrita não acontece.

Erros transitórios (5xx, tempo esgotado, conexão recusada) são repetidos com
espera crescente. Se mesmo assim não der, a exceção `SistemaIndisponivel`
sobe para o nó do workflow, que tem `RetryConfig` e roda de novo — o que é
seguro porque toda operação aqui confere o estado antes de escrever.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

import httpx

from . import auditoria, config

logger = logging.getLogger("esteira.sistemas")

TENTATIVAS_POR_OPERACAO = 6
ESPERA_INICIAL_S = 0.5
ESPERA_MAXIMA_S = 5.0
TIMEOUT_S = 30.0

T = TypeVar("T")


class ErroTransitorio(Exception):
    """Falha que pode ter sido momentânea: vale tentar de novo."""


class SistemaIndisponivel(RuntimeError):
    """O sistema continuou falhando depois de todas as tentativas desta operação."""


class ErroPermanente(RuntimeError):
    """Resposta que repetir não resolve (por exemplo, 422)."""


def _resultado_http(status: int | None, esperado: dict[int, str]) -> str:
    if status is None:
        return "sem_resposta"
    if status in esperado:
        return esperado[status]
    if status == 503:
        return "indisponivel"
    if status >= 500:
        return "erro_servidor_efeito_incerto"
    return f"erro_{status}"


class ClienteSistemas:
    """Cliente HTTP dos quatro sistemas, ligado a um pedido para auditar cada chamada."""

    def __init__(self, pedido_id: str) -> None:
        self.pedido_id = pedido_id
        self.http = httpx.AsyncClient(base_url=config.SISTEMAS_URL, timeout=TIMEOUT_S)

    async def __aenter__(self) -> "ClienteSistemas":
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.http.aclose()

    # ------------------------------------------------------------------
    # Infraestrutura: uma chamada auditada e a política de repetição
    # ------------------------------------------------------------------

    async def _chamar(
        self,
        sistema: str,
        operacao: str,
        metodo: str,
        caminho: str,
        esperado: dict[int, str],
        tentativa: int,
        **kwargs: Any,
    ) -> httpx.Response:
        status: int | None = None
        erro: str | None = None
        try:
            resposta = await self.http.request(metodo, caminho, **kwargs)
            status = resposta.status_code
        except httpx.HTTPError as exc:
            erro = f"{type(exc).__name__}: {exc}"
            resposta = None
        detalhe = {
            "sistema": sistema,
            "operacao": operacao,
            "metodo": metodo,
            "caminho": caminho,
            "tentativa": tentativa,
            "status": status,
            "resultado": _resultado_http(status, esperado),
        }
        if "headers" in kwargs:
            detalhe["cabecalhos"] = kwargs["headers"]
        if erro:
            detalhe["erro"] = erro
        auditoria.registrar(self.pedido_id, "chamada_sistema", detalhe)
        if resposta is None or status >= 500:
            raise ErroTransitorio(f"{sistema} {metodo} {caminho}: {status or erro}")
        if status not in esperado:
            raise ErroPermanente(f"{sistema} {metodo} {caminho}: status {status} {resposta.text[:200]}")
        return resposta

    async def _insistir(self, descricao: str, operacao: Callable[[int], Awaitable[T]]) -> T:
        """Executa `operacao(tentativa)` repetindo nos erros transitórios."""
        for tentativa in range(1, TENTATIVAS_POR_OPERACAO + 1):
            try:
                return await operacao(tentativa)
            except ErroTransitorio as exc:
                if tentativa == TENTATIVAS_POR_OPERACAO:
                    raise SistemaIndisponivel(f"{descricao}: {exc}") from exc
                espera = min(ESPERA_INICIAL_S * 2 ** (tentativa - 1), ESPERA_MAXIMA_S)
                logger.warning("%s falhou (%s); nova tentativa em %.1fs", descricao, exc, espera)
                await asyncio.sleep(espera)
        raise AssertionError("inalcançável")

    # ------------------------------------------------------------------
    # E-mail: 409 na criação e 404 na remoção já são o estado desejado
    # ------------------------------------------------------------------

    async def garantir_conta_email(self, email: str) -> str:
        async def tentar(n: int) -> str:
            r = await self._chamar(
                "email", "criar_conta", "POST", "/email/contas",
                {201: "criado", 409: "ja_existia"}, n, json={"email": email},
            )
            return "criado" if r.status_code == 201 else "ja_existia"

        return await self._insistir(f"criar conta {email}", tentar)

    async def remover_conta_email(self, email: str) -> str:
        incerto = False  # uma tentativa anterior pode ter removido e respondido erro

        async def tentar(n: int) -> str:
            nonlocal incerto
            try:
                r = await self._chamar(
                    "email", "remover_conta", "DELETE", f"/email/contas/{email}",
                    {204: "removido", 404: "nao_existia"}, n,
                )
            except ErroTransitorio:
                incerto = True
                raise
            return "removido" if r.status_code == 204 or incerto else "nao_existia"

        return await self._insistir(f"remover conta {email}", tentar)

    # ------------------------------------------------------------------
    # GitHub: PUT e DELETE idempotentes
    # ------------------------------------------------------------------

    async def _membros_github(self, time: str, n: int) -> list[str]:
        r = await self._chamar(
            "github", "listar_membros", "GET", f"/github/times/{time}/membros", {200: "consultado"}, n
        )
        return r.json().get("membros", [])

    async def garantir_membro_github(self, time: str, email: str) -> str:
        async def tentar(n: int) -> str:
            r = await self._chamar(
                "github", "adicionar_membro", "PUT", f"/github/times/{time}/membros/{email}",
                {200: "aplicado"}, n,
            )
            return "ja_existia" if r.json().get("ja_era_membro") else "criado"

        return await self._insistir(f"github {time} {email}", tentar)

    async def remover_membro_github(self, time: str, email: str) -> str:
        viu = False

        async def tentar(n: int) -> str:
            nonlocal viu
            if email not in await self._membros_github(time, n):
                return "removido" if viu else "nao_existia"
            viu = True
            await self._chamar(
                "github", "remover_membro", "DELETE", f"/github/times/{time}/membros/{email}",
                {204: "removido"}, n,
            )
            return "removido"

        return await self._insistir(f"remover github {time} {email}", tentar)

    # ------------------------------------------------------------------
    # Chat: consulta antes e Idempotency-Key determinístico
    # ------------------------------------------------------------------

    async def _registros_chat(self, canal: str, email: str, n: int) -> list[dict[str, Any]]:
        r = await self._chamar(
            "chat", "listar_membros", "GET", f"/chat/canais/{canal}/membros", {200: "consultado"}, n
        )
        return [reg for reg in r.json().get("registros", []) if reg.get("email") == email]

    async def garantir_membro_chat(self, canal: str, email: str) -> str:
        chave = f"esteira:{canal}:{email}"

        async def tentar(n: int) -> str:
            if await self._registros_chat(canal, email, n):
                return "ja_existia"
            r = await self._chamar(
                "chat", "adicionar_membro", "POST", f"/chat/canais/{canal}/membros",
                {201: "criado", 200: "ja_existia_pela_chave"}, n,
                json={"email": email}, headers={"Idempotency-Key": chave},
            )
            return "criado" if r.status_code == 201 else "ja_existia"

        return await self._insistir(f"chat {canal} {email}", tentar)

    async def remover_membro_chat(self, canal: str, email: str) -> str:
        viu = False

        async def tentar(n: int) -> str:
            nonlocal viu
            if not await self._registros_chat(canal, email, n):
                return "removido" if viu else "nao_existia"
            viu = True
            await self._chamar(
                "chat", "remover_membro", "DELETE", f"/chat/canais/{canal}/membros/{email}",
                {204: "removido"}, n,
            )
            return "removido"

        return await self._insistir(f"remover chat {canal} {email}", tentar)

    # ------------------------------------------------------------------
    # Nuvem: sem chave de idempotência, então GET antes de toda escrita
    # ------------------------------------------------------------------

    async def _atribuicoes(self, email: str, n: int) -> list[dict[str, Any]]:
        r = await self._chamar(
            "nuvem", "listar_atribuicoes", "GET", "/nuvem/papeis", {200: "consultado"}, n,
            params={"email": email},
        )
        return [a for a in r.json().get("atribuicoes", []) if a.get("email") == email]

    async def garantir_papel_nuvem(self, papel: str, email: str) -> str:
        tentou_escrever = False

        async def tentar(n: int) -> str:
            nonlocal tentou_escrever
            if any(a["papel"] == papel for a in await self._atribuicoes(email, n)):
                # Se uma tentativa anterior gravou e respondeu erro, é aqui que
                # ela aparece, e a escrita não é repetida.
                return "criado" if tentou_escrever else "ja_existia"
            tentou_escrever = True
            await self._chamar(
                "nuvem", "atribuir_papel", "POST", "/nuvem/papeis", {201: "criado"}, n,
                json={"email": email, "papel": papel},
            )
            return "criado"

        return await self._insistir(f"nuvem {papel} {email}", tentar)

    async def remover_papeis_nuvem(self, email: str) -> list[str]:
        """Remove todas as atribuições da pessoa e devolve os papéis removidos."""
        vistas: dict[str, str] = {}

        async def tentar(n: int) -> list[str]:
            atuais = await self._atribuicoes(email, n)
            vistas.update({a["id"]: a["papel"] for a in atuais})
            if atuais:
                await em_paralelo(*(
                    self._chamar(
                        "nuvem", "remover_atribuicao", "DELETE", f"/nuvem/papeis/{a['id']}",
                        {204: "removido", 404: "nao_existia"}, n,
                    )
                    for a in atuais
                ))
                # Confere de novo: só termina quando a lista volta vazia.
                if await self._atribuicoes(email, n):
                    raise ErroTransitorio("ainda há atribuições na nuvem")
            return sorted(set(vistas.values()))

        return await self._insistir(f"remover papéis {email}", tentar)


async def em_paralelo(*tarefas: Awaitable[T]) -> list[T]:
    """Roda as tarefas juntas e só propaga erro depois que todas terminaram.

    Esperar todas evita cancelar no meio uma escrita que já foi enviada.
    """
    resultados = await asyncio.gather(*tarefas, return_exceptions=True)
    for res in resultados:
        if isinstance(res, BaseException):
            raise res
    return list(resultados)  # type: ignore[arg-type]
