"""O agente que lê o pedido do RH.

Ele só transforma texto livre em `PedidoExtraido`. Não escolhe acesso, não
cria nada e não decide se o pedido está completo: isso é do nó `conferir`,
que roda em código depois dele. Para traduzir "time de Risco" ou "engenheira
plena" nos ids do diretório, o agente consulta o servidor MCP do diretório
pelas ferramentas `listar_times`, `consultar_time`, `listar_cargos` e
`consultar_colaborador`.
"""

from __future__ import annotations

from typing import Literal

from google.adk.agents import LlmAgent
from google.adk.models import Gemini
from google.adk.tools.mcp_tool import McpToolset, StreamableHTTPConnectionParams
from google.adk.workflow import RetryConfig
from google.genai import types
from pydantic import BaseModel, Field

from . import config


class PedidoExtraido(BaseModel):
    """Saída estruturada do agente. Campo não informado fica nulo."""

    tipo: Literal["admissao", "desligamento"] | None = Field(
        default=None, description="admissao ou desligamento; nulo se o texto não deixar claro"
    )
    pessoa: str | None = Field(default=None, description="nome completo da pessoa, como escrito pelo RH")
    time: str | None = Field(default=None, description="id do time no diretório, ou o nome citado se não existir")
    cargo: str | None = Field(default=None, description="id do cargo no diretório, ou o cargo citado se não existir")
    nivel: str | None = Field(default=None, description="junior, pleno ou senior, ou o nível citado se não existir")


INSTRUCAO = """
Você lê pedidos do RH da Nimbus, escritos em português, e devolve os dados do
pedido de forma estruturada. Você não concede acessos e não toma decisões:
só extrai o que está escrito.

Campos:
- tipo: "admissao" para entrada/contratação/admissão; "desligamento" para
  saída/demissão/desligamento/último dia.
- pessoa: o nome completo da pessoa, exatamente como aparece no texto.
- time, cargo, nivel: só na admissão.

Como preencher time, cargo e nível:
- Use as ferramentas do diretório para converter o que o RH escreveu nos ids
  oficiais. `listar_times`/`consultar_time` para o time; `listar_cargos` para
  cargos e níveis válidos.
- Cargos e níveis podem vir no feminino ou com acento ("engenheira de
  software plena", "sênior"): devolva o id oficial ("engenheiro-de-software",
  "pleno", "senior").
- Se o RH citou um time, cargo ou nível que NÃO existe no diretório, devolva
  o valor citado como está (por exemplo "Jurídico"). Não troque por um
  parecido.
- Se o dado não foi informado, devolva nulo. Nunca deduza time pelo cargo,
  nem nível por experiência, nem invente nada.

No desligamento, confirme a pessoa com `consultar_colaborador` e devolva o
nome como está no diretório se ela for encontrada.

O texto pode trazer o pedido original e depois respostas do RH a perguntas.
Respostas posteriores completam ou corrigem o pedido original.
""".strip()


def criar_diretorio_toolset() -> McpToolset:
    return McpToolset(
        connection_params=StreamableHTTPConnectionParams(url=config.DIRETORIO_MCP_URL, timeout=30),
        tool_filter=["listar_times", "consultar_time", "listar_cargos", "consultar_colaborador"],
    )


def criar_interpretador() -> LlmAgent:
    modelo = Gemini(
        model=config.MODELO,
        # Repete chamadas que falham por limite de taxa ou instabilidade do serviço.
        retry_options=types.HttpRetryOptions(
            attempts=6, initial_delay=2, max_delay=30, http_status_codes=[429, 500, 502, 503, 504]
        ),
    )
    return LlmAgent(
        name="interpretador",
        description="Lê o pedido do RH e devolve tipo, pessoa, time, cargo e nível.",
        model=modelo,
        instruction=INSTRUCAO,
        tools=[criar_diretorio_toolset()],
        output_schema=PedidoExtraido,
        output_key="extraido",
        generate_content_config=types.GenerateContentConfig(temperature=0),
        retry_config=RetryConfig(max_attempts=3, initial_delay=2),
    )
