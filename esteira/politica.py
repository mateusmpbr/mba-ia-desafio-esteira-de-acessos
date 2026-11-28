"""Garantia 1: quem decide acesso é a política.

Tudo aqui é determinístico e lê apenas `dados/politica.json`. O modelo nunca
chega a este módulo: ele só entrega time e nível já conferidos no diretório, e
a lista de acessos sai daqui.
"""

from __future__ import annotations

import json
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from . import config

CATEGORIAS = ("times_github", "canais", "papeis_nuvem")


def carregar_politica() -> dict[str, Any]:
    with config.CAMINHO_POLITICA.open(encoding="utf-8") as arquivo:
        return json.load(arquivo)


def _sem_repetir(itens: list[str]) -> list[str]:
    return list(dict.fromkeys(itens))


@dataclass
class PlanoAcessos:
    """Acessos que a política dá a uma pessoa, separados em comuns e sensíveis."""

    email: str
    conta_email: bool
    times_github: list[str] = field(default_factory=list)
    canais: list[str] = field(default_factory=list)
    papeis_nuvem: list[str] = field(default_factory=list)
    sensiveis_github: list[str] = field(default_factory=list)
    sensiveis_canais: list[str] = field(default_factory=list)
    sensiveis_nuvem: list[str] = field(default_factory=list)

    def tem_sensiveis(self) -> bool:
        return bool(self.sensiveis_github or self.sensiveis_canais or self.sensiveis_nuvem)

    def descrever_sensiveis(self) -> list[str]:
        return (
            [f"github:{t}" for t in self.sensiveis_github]
            + [f"chat:{c}" for c in self.sensiveis_canais]
            + [f"nuvem:{p}" for p in self.sensiveis_nuvem]
        )

    def para_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)

    @classmethod
    def de_dict(cls, dados: dict[str, Any]) -> "PlanoAcessos":
        return cls(**dados)


def calcular_plano(email: str, time: str, nivel: str, politica: dict[str, Any] | None = None) -> PlanoAcessos:
    """Soma `todos` + `por_time[time]` + `por_nivel[nivel]` e separa os sensíveis."""
    politica = politica or carregar_politica()
    if time not in politica.get("por_time", {}):
        raise ValueError(f"time sem bloco na política: {time}")
    if nivel not in politica.get("por_nivel", {}):
        raise ValueError(f"nível sem bloco na política: {nivel}")
    camadas = (
        politica.get("todos", {}),
        politica["por_time"][time],
        politica["por_nivel"][nivel],
    )
    total = {cat: _sem_repetir([item for c in camadas for item in c.get(cat, [])]) for cat in CATEGORIAS}
    sensiveis = politica.get("sensiveis", {})

    def comuns(cat: str) -> list[str]:
        return [i for i in total[cat] if i not in sensiveis.get(cat, [])]

    def sens(cat: str) -> list[str]:
        return [i for i in total[cat] if i in sensiveis.get(cat, [])]

    return PlanoAcessos(
        email=email,
        conta_email=any(c.get("email", False) for c in camadas),
        times_github=comuns("times_github"),
        canais=comuns("canais"),
        papeis_nuvem=comuns("papeis_nuvem"),
        sensiveis_github=sens("times_github"),
        sensiveis_canais=sens("canais"),
        sensiveis_nuvem=sens("papeis_nuvem"),
    )


def universo_da_politica(politica: dict[str, Any] | None = None) -> dict[str, list[str]]:
    """Todos os times do GitHub e canais citados em qualquer bloco da política.

    Usado no desligamento: a pessoa é procurada em cada um deles, inclusive nos
    sensíveis, sem depender do time que o diretório diz que ela tinha.
    """
    politica = politica or carregar_politica()
    blocos = [politica.get("todos", {}), politica.get("sensiveis", {})]
    blocos += list(politica.get("por_time", {}).values())
    blocos += list(politica.get("por_nivel", {}).values())
    return {
        "times_github": _sem_repetir([t for b in blocos for t in b.get("times_github", [])]),
        "canais": _sem_repetir([c for b in blocos for c in b.get("canais", [])]),
    }


def normalizar(texto: str) -> str:
    decomposto = unicodedata.normalize("NFKD", texto.strip().casefold())
    return "".join(c for c in decomposto if not unicodedata.combining(c))


def gerar_email(nome_completo: str) -> str:
    """Regra 3: primeiro nome + último sobrenome, minúsculas, sem acento, com ponto."""
    partes = ["".join(ch for ch in normalizar(p) if ch.isalnum()) for p in nome_completo.split()]
    partes = [p for p in partes if p]
    if len(partes) < 2:
        raise ValueError(f"nome precisa ter nome e sobrenome: {nome_completo!r}")
    return f"{partes[0]}.{partes[-1]}@{config.DOMINIO_EMAIL}"
