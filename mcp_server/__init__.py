"""tricoach MCP-server: read-only toegang tot de trainingsdata voor Claude.

Een aparte dienst naast de coach-app (eigen container),
achter OAuth 2.1. Leest de SQLite-database van de app strikt read-only; de
periodieke Garmin-sync (tricoach.garmin_cli) houdt die actueel — deze server
triggert zelf nooit een sync en heeft geen schrijf-tools.

Modules:
    settings   - configuratie uit environment variables
    db         - read-only SQLite-verbinding (mode=ro, query_only, busy-retry)
    tools      - de query- en formatteerfuncties achter de MCP-tools
    auth       - OAuth-authorization-server-provider (SQLite-opslag in auth.db)
    login      - inlogpagina (wachtwoord + TOTP) voor de /authorize-stap
    limits     - rate limiting en request-logging zonder inhoud
    server     - de MCP-server + ASGI-app (uvicorn)
    admin      - beheer-CLI: wachtwoord/TOTP instellen, clients/tokens intrekken
"""
