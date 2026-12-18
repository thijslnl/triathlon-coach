"""OAuth 2.1-authorization-server voor één gebruiker (de atleet).

De MCP Python SDK levert de protocol-kant (``/authorize``, ``/token``,
``/register``, ``/revoke``, de ``.well-known``-metadata, PKCE-controle,
redirect-URI-controle en de Bearer-check op ``/mcp``). Deze module levert de
:class:`OAuthAuthorizationServerProvider`: opslag en beleid.

Beleid:

- **Registratie (DCR)** alleen met Claude's eigen callback-URL's
  (``settings.ALLOWED_REDIRECT_URIS``) en hooguit ``MAX_CLIENTS`` actieve
  clients — een vreemde app kan zich dus niet eens registreren.
- **/authorize** stuurt naar de eigen inlogpagina (wachtwoord + TOTP, zie
  :mod:`mcp_server.login`); pas daarna ontstaat een autorisatiecode (5 min,
  eenmalig).
- **Tokens**: access 1 uur, refresh 30 dagen met rotatie. Een al gebruikte
  refresh-token opnieuw aanbieden (diefstal-signaal) trekt de hele
  token-familie in. Opgeslagen worden alleen SHA-256-hashes.
- **Intrekken**: ``/revoke``, of de admin-CLI (``python -m mcp_server.admin``):
  per client of alles. Een ingetrokken client krijgt bij ``/token`` een 401
  ``invalid_client``, waarna Claude zich opnieuw registreert en je opnieuw
  moet inloggen.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import threading
import time

from pydantic import AnyUrl

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from mcp_server import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS owner (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    password_hash TEXT NOT NULL,
    totp_secret   TEXT NOT NULL,
    last_totp_step INTEGER,
    failed_logins INTEGER DEFAULT 0,
    locked_until  REAL,
    updated_at    TEXT
);
CREATE TABLE IF NOT EXISTS clients (
    client_id   TEXT PRIMARY KEY,
    info_json   TEXT NOT NULL,
    client_name TEXT,
    created_at  REAL NOT NULL,
    last_used_at REAL,
    revoked_at  REAL
);
CREATE TABLE IF NOT EXISTS login_requests (
    id          TEXT PRIMARY KEY,
    client_id   TEXT NOT NULL,
    params_json TEXT NOT NULL,
    created_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS auth_codes (
    code_hash  TEXT PRIMARY KEY,
    client_id  TEXT NOT NULL,
    data_json  TEXT NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS tokens (
    token_hash TEXT PRIMARY KEY,
    kind       TEXT NOT NULL CHECK (kind IN ('access', 'refresh')),
    client_id  TEXT NOT NULL,
    family_id  TEXT NOT NULL,
    scopes     TEXT NOT NULL,
    resource   TEXT,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    revoked_at REAL,
    rotated_at REAL
);
CREATE INDEX IF NOT EXISTS idx_tokens_family ON tokens(family_id);
CREATE INDEX IF NOT EXISTS idx_tokens_client ON tokens(client_id);
"""

SUBJECT = "owner"


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


# --------------------------------------------------------------- opslag --

class AuthStore:
    """Dunne, thread-veilige laag om auth.db (eigen bestand, eigen container-map)."""

    def __init__(self, path=None):
        self.path = path or settings.AUTH_DB
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.execute("PRAGMA journal_mode = DELETE")
        self._conn.execute("PRAGMA busy_timeout = 5000")
        self._conn.executescript(SCHEMA)
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    def execute(self, sql: str, params=()) -> list[tuple]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def cleanup(self) -> None:
        """Verlopen codes/aanvragen en lang verlopen tokens opruimen."""
        nu = time.time()
        self.execute("DELETE FROM auth_codes WHERE expires_at < ?", (nu,))
        self.execute("DELETE FROM login_requests WHERE created_at < ?",
                     (nu - settings.LOGIN_REQUEST_TTL_S,))
        self.execute("DELETE FROM tokens WHERE expires_at < ?", (nu - 7 * 86400,))

    # -- eigenaar (wachtwoord + TOTP) --
    def owner(self) -> dict | None:
        rows = self.execute("SELECT password_hash, totp_secret, last_totp_step, failed_logins, "
                            "locked_until FROM owner WHERE id = 1")
        if not rows:
            return None
        return dict(zip(("password_hash", "totp_secret", "last_totp_step", "failed_logins",
                         "locked_until"), rows[0]))


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    n, r, p = 2 ** 15, 8, 1
    dk = hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, maxmem=64 * 1024 * 1024)
    return f"scrypt${n}${r}${p}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, dk = stored.split("$")
        kandidaat = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n),
                                   r=int(r), p=int(p), maxmem=64 * 1024 * 1024)
        return hmac.compare_digest(kandidaat.hex(), dk)
    except (ValueError, TypeError):
        return False


# ------------------------------------------------------------- provider --

class TricoachAuthProvider:
    """Implementeert ``OAuthAuthorizationServerProvider`` uit de MCP SDK."""

    def __init__(self, store: AuthStore):
        self.store = store

    # -- clients --
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        rows = self.store.execute(
            "SELECT info_json FROM clients WHERE client_id = ? AND revoked_at IS NULL", (client_id,))
        if not rows:
            return None
        return OAuthClientInformationFull.model_validate_json(rows[0][0])

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in (client_info.redirect_uris or [])]
        if not uris or any(u not in settings.ALLOWED_REDIRECT_URIS for u in uris):
            raise RegistrationError(
                error="invalid_redirect_uri",
                error_description="this server only accepts Claude's OAuth callback")
        actief = self.store.execute("SELECT count(*) FROM clients WHERE revoked_at IS NULL")[0][0]
        if actief >= settings.MAX_CLIENTS:
            raise RegistrationError(
                error="invalid_client_metadata",
                error_description="too many registered clients; revoke old ones with the admin CLI")
        self.store.execute(
            "INSERT INTO clients (client_id, info_json, client_name, created_at) VALUES (?,?,?,?)",
            (client_info.client_id, client_info.model_dump_json(),
             (client_info.client_name or "")[:80], time.time()))

    # -- /authorize: naar de inlogpagina --
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource and not params.resource.rstrip("/").startswith(settings.PUBLIC_URL):
            raise AuthorizeError(error="invalid_target", error_description="unknown resource")
        self.store.cleanup()
        req_id = secrets.token_urlsafe(32)
        self.store.execute(
            "INSERT INTO login_requests (id, client_id, params_json, created_at) VALUES (?,?,?,?)",
            (req_id, client.client_id, params.model_dump_json(), time.time()))
        return f"{settings.PUBLIC_URL}/login?req={req_id}"

    def pending_request(self, req_id: str) -> tuple[str, AuthorizationParams] | None:
        rows = self.store.execute(
            "SELECT client_id, params_json, created_at FROM login_requests WHERE id = ?", (req_id,))
        if not rows or rows[0][2] < time.time() - settings.LOGIN_REQUEST_TTL_S:
            return None
        return rows[0][0], AuthorizationParams.model_validate_json(rows[0][1])

    def drop_request(self, req_id: str) -> None:
        self.store.execute("DELETE FROM login_requests WHERE id = ?", (req_id,))

    def issue_code(self, client_id: str, params: AuthorizationParams) -> str:
        """Na geslaagde login: eenmalige autorisatiecode (alleen de hash bewaard)."""
        code = secrets.token_urlsafe(32)
        data = AuthorizationCode(
            code=code, scopes=[settings.SCOPE], expires_at=time.time() + settings.AUTH_CODE_TTL_S,
            client_id=client_id, code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource, subject=SUBJECT)
        self.store.execute(
            "INSERT INTO auth_codes (code_hash, client_id, data_json, expires_at) VALUES (?,?,?,?)",
            (_hash(code), client_id, data.model_dump_json(exclude={"code"}), data.expires_at))
        return code

    # -- codes --
    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> AuthorizationCode | None:
        rows = self.store.execute(
            "SELECT client_id, data_json FROM auth_codes WHERE code_hash = ?",
            (_hash(authorization_code),))
        if not rows or rows[0][0] != client.client_id:
            return None
        data = json.loads(rows[0][1])
        return AuthorizationCode(code=authorization_code, **data)

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        weg = self.store.execute("DELETE FROM auth_codes WHERE code_hash = ? RETURNING client_id",
                                 (_hash(authorization_code.code),))
        if not weg:
            raise TokenError(error="invalid_grant", error_description="code already used")
        return self._issue(client.client_id, secrets.token_hex(16), authorization_code.resource)

    # -- tokens --
    def _issue(self, client_id: str, family: str, resource: str | None) -> OAuthToken:
        nu = time.time()
        access, refresh = secrets.token_urlsafe(40), secrets.token_urlsafe(48)
        for tok, kind, ttl in ((access, "access", settings.ACCESS_TOKEN_TTL_S),
                               (refresh, "refresh", settings.REFRESH_TOKEN_TTL_S)):
            self.store.execute(
                "INSERT INTO tokens (token_hash, kind, client_id, family_id, scopes, resource, "
                "created_at, expires_at) VALUES (?,?,?,?,?,?,?,?)",
                (_hash(tok), kind, client_id, family, settings.SCOPE, resource, nu, nu + ttl))
        self.store.execute("UPDATE clients SET last_used_at = ? WHERE client_id = ?", (nu, client_id))
        return OAuthToken(access_token=access, token_type="Bearer",
                          expires_in=settings.ACCESS_TOKEN_TTL_S, scope=settings.SCOPE,
                          refresh_token=refresh)

    def _revoke_family(self, family: str) -> None:
        self.store.execute("UPDATE tokens SET revoked_at = ? WHERE family_id = ? AND revoked_at IS NULL",
                           (time.time(), family))

    async def load_refresh_token(self, client: OAuthClientInformationFull,
                                 refresh_token: str) -> RefreshToken | None:
        rows = self.store.execute(
            "SELECT client_id, family_id, scopes, resource, expires_at, revoked_at, rotated_at "
            "FROM tokens WHERE token_hash = ? AND kind = 'refresh'", (_hash(refresh_token),))
        if not rows:
            return None
        cid, family, scopes, resource, exp, revoked, rotated = rows[0]
        if cid != client.client_id:
            return None
        if rotated is not None and revoked is None:
            # Hergebruik van een al geroteerde refresh-token: mogelijk gestolen.
            self._revoke_family(family)
            return None
        if revoked is not None:
            return None
        return RefreshToken(token=refresh_token, client_id=cid, scopes=scopes.split(),
                            expires_at=int(exp), resource=resource, subject=SUBJECT)

    async def exchange_refresh_token(self, client: OAuthClientInformationFull,
                                     refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        if scopes and any(s != settings.SCOPE for s in scopes):
            raise TokenError(error="invalid_scope", error_description="unknown scope")
        rows = self.store.execute(
            "UPDATE tokens SET rotated_at = ? WHERE token_hash = ? AND rotated_at IS NULL "
            "AND revoked_at IS NULL RETURNING family_id", (time.time(), _hash(refresh_token.token)))
        if not rows:
            raise TokenError(error="invalid_grant", error_description="refresh token no longer valid")
        family = rows[0][0]
        # Oude access-tokens van deze familie vervallen bij rotatie.
        self.store.execute("UPDATE tokens SET revoked_at = ? WHERE family_id = ? AND kind = 'access' "
                           "AND revoked_at IS NULL", (time.time(), family))
        return self._issue(client.client_id, family, refresh_token.resource)

    async def load_access_token(self, token: str) -> AccessToken | None:
        rows = self.store.execute(
            "SELECT t.client_id, t.scopes, t.resource, t.expires_at FROM tokens t "
            "JOIN clients c USING(client_id) WHERE t.token_hash = ? AND t.kind = 'access' "
            "AND t.revoked_at IS NULL AND c.revoked_at IS NULL", (_hash(token),))
        if not rows or rows[0][3] < time.time():
            return None
        cid, scopes, resource, exp = rows[0]
        return AccessToken(token=token, client_id=cid, scopes=scopes.split(),
                           expires_at=int(exp), resource=resource, subject=SUBJECT)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        rows = self.store.execute("SELECT family_id FROM tokens WHERE token_hash = ?",
                                  (_hash(token.token),))
        if rows:
            self._revoke_family(rows[0][0])

    async def exchange_identity_assertion(self, client, params):  # pragma: no cover
        raise TokenError(error="unsupported_grant_type", error_description="not supported")


# ------------------------------------------------------- beheer (CLI) --

def revoke_client(store: AuthStore, client_id: str) -> int:
    nu = time.time()
    n = store.execute("UPDATE clients SET revoked_at = ? WHERE client_id = ? AND revoked_at IS NULL "
                      "RETURNING client_id", (nu, client_id))
    store.execute("UPDATE tokens SET revoked_at = ? WHERE client_id = ? AND revoked_at IS NULL",
                  (nu, client_id))
    return len(n)


def revoke_all(store: AuthStore) -> int:
    nu = time.time()
    n = store.execute("UPDATE clients SET revoked_at = ? WHERE revoked_at IS NULL RETURNING client_id",
                      (nu,))
    store.execute("UPDATE tokens SET revoked_at = ? WHERE revoked_at IS NULL", (nu,))
    store.execute("DELETE FROM login_requests")
    store.execute("DELETE FROM auth_codes")
    return len(n)


def _anyurl(u: str) -> AnyUrl:  # voor tests
    return AnyUrl(u)
