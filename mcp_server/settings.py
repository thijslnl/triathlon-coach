"""Configuratie van de MCP-server, uit environment variables (zie
docker-compose.mcp.yml). Geen geheimen in code of in git: het wachtwoord
(als hash) en het TOTP-geheim staan in de auth-database buiten de repo."""

import os
from pathlib import Path

# Basis-URL waarop de client deze server ziet. Issuer én resource.
PUBLIC_URL = os.getenv("MCP_PUBLIC_URL", "http://localhost:8790").rstrip("/")

# Read-only ingehangen app-data.
APP_ROOT = Path(os.getenv("TRICOACH_ROOT", "/app"))
DB_PATH = Path(os.getenv("TRICOACH_DB", str(APP_ROOT / "data" / "training.db")))
MEMORY_DIR = Path(os.getenv("TRICOACH_MEMORY", str(APP_ROOT / "memory")))

# Schrijfbare eigen map (alleen voor deze container): auth.db + logs.
STATE_DIR = Path(os.getenv("MCP_STATE_DIR", "/state"))
AUTH_DB = STATE_DIR / "auth.db"
LOG_FILE = STATE_DIR / "logs" / "requests.log"

HOST = os.getenv("MCP_HOST", "0.0.0.0")
PORT = int(os.getenv("MCP_PORT", "8000"))

# Token-levensduren.
ACCESS_TOKEN_TTL_S = int(os.getenv("MCP_ACCESS_TTL_S", "3600"))          # 1 uur
REFRESH_TOKEN_TTL_S = int(os.getenv("MCP_REFRESH_TTL_S", str(30 * 86400)))  # 30 dagen
AUTH_CODE_TTL_S = 300
LOGIN_REQUEST_TTL_S = 600

# Alleen Claude mag zich (dynamisch) registreren: dit zijn de OAuth-callbacks
# die Anthropic documenteert (claude.com komt er later bij).
ALLOWED_REDIRECT_URIS = [
    u.strip() for u in os.getenv(
        "MCP_ALLOWED_REDIRECTS",
        "https://claude.ai/api/mcp/auth_callback,https://claude.com/api/mcp/auth_callback",
    ).split(",") if u.strip()
]
MAX_CLIENTS = int(os.getenv("MCP_MAX_CLIENTS", "10"))

SCOPE = "tricoach.read"

# Extra toegestane Host-headers naast PUBLIC_URL en localhost.
EXTRA_HOSTS = [h.strip() for h in os.getenv("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]

# Proxy waarvan X-Forwarded-For vertrouwd wordt.
TRUSTED_PROXIES = {p.strip() for p in os.getenv(
    "MCP_TRUSTED_PROXIES", "127.0.0.1").split(",") if p.strip()}
