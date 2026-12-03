"""Configuração da esteira: caminhos, endereços dos serviços e modelo."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

RAIZ = Path(__file__).resolve().parent.parent
load_dotenv(RAIZ / ".env")

# O McpToolset do ADK tenta configurar mTLS com as credenciais padrão do Google
# Cloud antes de cada conexão MCP (GOOGLE_API_USE_CLIENT_CERTIFICATE vale "true"
# por padrão ali). Sem credenciais, `google.auth.default` consulta o servidor de
# metadados e cada conexão leva ~12 s. O diretório é local e sem TLS, então
# desligamos esse passo. Ver README, "Limitações do framework".
os.environ.setdefault("GOOGLE_API_USE_CLIENT_CERTIFICATE", "false")

DIR_VAR = RAIZ / "var"
CAMINHO_POLITICA = RAIZ / "dados" / "politica.json"
DB_SESSOES = DIR_VAR / "esteira-sessoes.db"
DB_AUDITORIA = DIR_VAR / "esteira-auditoria.db"

NOME_APP = "esteira_acessos"
USUARIO_RH = "rh"

SISTEMAS_URL = (os.environ.get("NIMBUS_SISTEMAS_URL") or "http://localhost:8100").rstrip("/")
DIRETORIO_MCP_URL = os.environ.get("NIMBUS_DIRETORIO_URL") or "http://localhost:8765/mcp"

MODELO = os.environ.get("ESTEIRA_MODELO") or "gemini-3.5-flash"

API_HOST = os.environ.get("ESTEIRA_HOST") or "127.0.0.1"
API_PORTA = int(os.environ.get("ESTEIRA_PORTA") or "8000")

DOMINIO_EMAIL = "nimbus.dev"
