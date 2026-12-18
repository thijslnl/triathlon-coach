"""Rate limiting, request-logging en security-headers (ASGI-middleware).

- **Client-IP**: alleen van een vertrouwde proxy (``settings.TRUSTED_PROXIES``) wordt ``X-Real-IP``
  (of de laatste ``X-Forwarded-For``-hop) overgenomen — anders is de header
  door iedereen te vervalsen.
- **Rate limits** per IP in een schuivend venster, strenger voor de
  inlog- en registratie-endpoints. Bij overschrijding 429 met Retry-After.
- **Logging**: één JSON-regel per request met methode, pad (zónder
  querystring — daar staan codes en state in), status, duur, IP en client-ID.
  Nooit headers, bodies of tool-resultaten.
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import time
from collections import defaultdict, deque

from mcp_server import settings

# (methode of None, padprefix) -> (max requests, venster in s)
RULES = [
    ("POST", "/login", 10, 900),
    (None, "/register", 10, 3600),
    (None, "/token", 60, 600),
    (None, "/authorize", 60, 600),
    (None, "/revoke", 30, 600),
    (None, "/mcp", 300, 300),
    (None, "/", 120, 60),
]

_SECURITY_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"strict-transport-security", b"max-age=31536000"),
]


def setup_request_log() -> logging.Logger:
    log = logging.getLogger("mcp_server.requests")
    if not log.handlers:
        settings.LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(settings.LOG_FILE, maxBytes=5_000_000,
                                                  backupCount=3)
        fh.setFormatter(logging.Formatter("%(message)s"))
        log.addHandler(fh)
        log.propagate = True  # ook naar stdout (docker logs)
        log.setLevel(logging.INFO)
    return log


def client_ip(scope) -> str:
    peer = (scope.get("client") or ("?", 0))[0]
    if peer in settings.TRUSTED_PROXIES:
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        if headers.get("x-real-ip"):
            return headers["x-real-ip"].strip()[:64]
        xff = headers.get("x-forwarded-for")
        if xff:
            return xff.split(",")[-1].strip()[:64]
    return peer


class RateLimiter:
    def __init__(self, rules=RULES, clock=time.monotonic):
        self.rules = rules
        self.clock = clock
        self.hits: dict[tuple, deque] = defaultdict(deque)

    def rule_for(self, method: str, path: str):
        for m, prefix, n, window in self.rules:
            if (m is None or m == method) and (path == prefix or path.startswith(prefix.rstrip("/") + "/")
                                               or prefix == "/"):
                return prefix, n, window
        return None

    def check(self, ip: str, method: str, path: str) -> float | None:
        """None = toegestaan; anders het aantal seconden tot het weer mag."""
        regel = self.rule_for(method, path)
        if not regel:
            return None
        prefix, n, window = regel
        nu = self.clock()
        q = self.hits[(ip, prefix, method if prefix == "/login" else None)]
        while q and q[0] <= nu - window:
            q.popleft()
        if len(q) >= n:
            return max(1.0, q[0] + window - nu)
        q.append(nu)
        if len(self.hits) > 5000:  # geheugen begrenzen
            for k in [k for k, v in self.hits.items() if not v][:2500]:
                del self.hits[k]
        return None


class GuardMiddleware:
    """Rate limit + logging + security-headers rond de hele app."""

    def __init__(self, app, limiter: RateLimiter | None = None):
        self.app = app
        self.limiter = limiter or RateLimiter()
        self.log = setup_request_log()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        start = time.monotonic()
        ip = client_ip(scope)
        method, path = scope.get("method", "?"), scope.get("path", "?")
        status = {"code": 0}

        wacht = self.limiter.check(ip, method, path)
        if wacht is not None:
            status["code"] = 429
            await send({"type": "http.response.start", "status": 429, "headers": [
                (b"content-type", b"application/json"),
                (b"retry-after", str(int(wacht)).encode()), *_SECURITY_HEADERS]})
            await send({"type": "http.response.body",
                        "body": b'{"error":"rate_limited","error_description":"too many requests"}'})
            self._log(scope, ip, method, path, 429, start)
            return

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
                message = dict(message)
                message["headers"] = list(message.get("headers", [])) + _SECURITY_HEADERS
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            self._log(scope, ip, method, path, status["code"] or 500, start)

    def _log(self, scope, ip, method, path, code, start):
        client = None
        user = scope.get("user")
        tok = getattr(user, "access_token", None)
        if tok is not None:
            client = getattr(tok, "client_id", None)
        self.log.info(json.dumps({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "ip": ip, "method": method,
            "path": path[:120], "status": code, "ms": int((time.monotonic() - start) * 1000),
            "client": client[:8] if client else None,
        }))
