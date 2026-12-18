"""End-to-end-test van de MCP-server: OAuth-flow + MCP-tools op de echte (read-only) data.

Draait in de tricoach-mcp-image (die heeft mcp/pyotp), met een tijdelijke
auth-database en een testwachtwoord — de echte auth.db wordt niet aangeraakt:

    docker run --rm --user 1000:1000 -v $PWD:/src:ro -v $PWD/data:/app/data:ro \
      -v $PWD/tricoach:/app/tricoach:ro -v $PWD/mcp_server:/app/mcp_server:ro \
      -v $PWD/config.yaml:/app/config.yaml:ro -v $PWD/memory:/app/memory:ro \
      tricoach-mcp:latest python /src/tests/test_mcp_server.py

Controleert:
 1. zonder/ongeldig token → 401 met resource_metadata in WWW-Authenticate;
 2. DCR alleen met Claude's callback (vreemde redirect → 400);
 3. /authorize → inlogpagina; fout wachtwoord → 401; goed + TOTP → code;
 4. TOTP-replay geweigerd; code eenmalig; PKCE-verifier verplicht juist;
 5. token → initialize/tools/list/tools/call op echte data, alleen read-only tools;
 6. refresh roteert; hergebruik van de oude refresh trekt de familie in;
 7. revoke-all → bestaande tokens direct ongeldig;
 8. rate limit op /login geeft 429.
"""

import base64
import hashlib
import json
import os
import secrets
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

STATE = Path(tempfile.mkdtemp(prefix="mcp_test_"))
os.environ["MCP_STATE_DIR"] = str(STATE)
os.environ["MCP_PUBLIC_URL"] = "https://mcp.example.com"
sys.path.insert(0, "/app")

import pyotp  # noqa: E402
import uvicorn  # noqa: E402

from mcp_server import server  # noqa: E402
from mcp_server.auth import hash_password, revoke_all  # noqa: E402

PW, SECRET = "correct horse battery staple", pyotp.random_base32()
server.store.execute("INSERT INTO owner (id, password_hash, totp_secret) VALUES (1, ?, ?)",
                     (hash_password(PW), SECRET))

sock = socket.socket()
sock.bind(("127.0.0.1", 0))
PORT = sock.getsockname()[1]
sock.close()
BASE = f"http://127.0.0.1:{PORT}"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


opener = urllib.request.build_opener(NoRedirect)


def req(method, path, data=None, headers=None, form=False):
    h = dict(headers or {})
    body = None
    if data is not None:
        if form:
            body = urllib.parse.urlencode(data).encode()
            h["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            body = json.dumps(data).encode()
            h["Content-Type"] = "application/json"
    r = urllib.request.Request(BASE + path, data=body, method=method, headers=h)
    try:
        resp = opener.open(r, timeout=20)
        return resp.status, dict(resp.headers), resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode()


def mcp_call(token, method, params=None, rid=1):
    s, h, b = req("POST", "/mcp", {"jsonrpc": "2.0", "id": rid, "method": method,
                                   "params": params or {}},
                  {"Authorization": f"Bearer {token}",
                   "Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": "2025-06-18"})
    return s, (json.loads(b) if b.startswith("{") else b)


def pkce():
    v = secrets.token_urlsafe(48)
    c = base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).decode().rstrip("=")
    return v, c


def authorize(client_id, challenge, state="st8"):
    q = urllib.parse.urlencode({
        "response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": state,
        "scope": "tricoach.read", "resource": "https://mcp.example.com/mcp"})
    s, h, _ = req("GET", f"/authorize?{q}")
    assert s in (302, 307), (s, h)
    loc = h["location"]
    assert loc.startswith("https://mcp.example.com/login?req="), loc
    return urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)["req"][0]


def main():
    cfg = uvicorn.Config(server.app, host="127.0.0.1", port=PORT, log_level="warning")
    srv = uvicorn.Server(cfg)
    threading.Thread(target=srv.run, daemon=True).start()
    for _ in range(50):
        try:
            if req("GET", "/healthz")[0] == 200:
                break
        except Exception:
            time.sleep(0.1)

    # 1 -------------------------------------------------------------------
    s, h, _ = req("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                  {"Accept": "application/json, text/event-stream"})
    assert s == 401 and "resource_metadata=" in h.get("www-authenticate", ""), (s, h)
    s, _ = mcp_call("bogus", "tools/list")
    assert s == 401
    print("1. zonder/ongeldig token: 401 + resource_metadata OK")

    # 2 -------------------------------------------------------------------
    s, _, b = req("POST", "/register", {"redirect_uris": ["https://evil.example/cb"],
                                        "token_endpoint_auth_method": "none"})
    assert s == 400, (s, b)
    s, _, b = req("POST", "/register", {
        "redirect_uris": [CALLBACK], "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
        "client_name": "Claude"})
    assert s == 201, (s, b)
    client_id = json.loads(b)["client_id"]
    print("2. DCR: vreemde redirect geweigerd, Claude-callback geregistreerd OK")

    # 3 -------------------------------------------------------------------
    verifier, challenge = pkce()
    rid = authorize(client_id, challenge)
    s, h, b = req("GET", f"/login?req={rid}")
    assert s == 200 and "Toestaan" in b and "frame-ancestors 'none'" in h.get("content-security-policy", "")
    s, _, _ = req("POST", "/login", {"req": rid, "password": "fout", "totp": pyotp.TOTP(SECRET).now(),
                                     "action": "allow"}, form=True)
    assert s == 401, s
    code_now = pyotp.TOTP(SECRET).now()
    s, h, _ = req("POST", "/login", {"req": rid, "password": PW, "totp": code_now,
                                     "action": "allow"}, form=True)
    assert s == 303, s
    q = urllib.parse.parse_qs(urllib.parse.urlparse(h["location"]).query)
    assert h["location"].startswith(CALLBACK) and q["state"] == ["st8"], h["location"]
    code = q["code"][0]
    print("3. /authorize → login; fout wachtwoord 401; goed + TOTP → code + state OK")

    # 4 -------------------------------------------------------------------
    rid2 = authorize(client_id, pkce()[1])
    s, _, _ = req("POST", "/login", {"req": rid2, "password": PW, "totp": code_now,
                                     "action": "allow"}, form=True)
    assert s == 401, f"TOTP-replay had geweigerd moeten worden ({s})"
    tok_form = {"grant_type": "authorization_code", "code": code, "redirect_uri": CALLBACK,
                "client_id": client_id}
    s, _, b = req("POST", "/token", {**tok_form, "code_verifier": "x" * 50}, form=True)
    assert s == 400 and "code_verifier" in b, (s, b)
    s, _, b = req("POST", "/token", {**tok_form, "code_verifier": verifier}, form=True)
    assert s == 200, (s, b)
    tokens = json.loads(b)
    assert tokens["token_type"] == "Bearer" and tokens["expires_in"] == 3600 and tokens["refresh_token"]
    s, _, b = req("POST", "/token", {**tok_form, "code_verifier": verifier}, form=True)
    assert s == 400 and "invalid_grant" in b, (s, b)
    print("4. TOTP-replay geweigerd; foute PKCE-verifier 400; code eenmalig OK")

    # 5 -------------------------------------------------------------------
    at = tokens["access_token"]
    s, r = mcp_call(at, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                       "clientInfo": {"name": "test", "version": "0"}})
    assert s == 200 and r["result"]["serverInfo"]["name"] == "tricoach", (s, r)
    s, r = mcp_call(at, "tools/list", rid=2)
    namen = sorted(t["name"] for t in r["result"]["tools"])
    assert namen == sorted(["get_athlete_profile", "list_activities", "get_activity",
                            "get_activity_samples", "get_wellness", "get_training_summary",
                            "get_strength_sessions"]), namen
    assert all(t["annotations"]["readOnlyHint"] for t in r["result"]["tools"])
    s, r = mcp_call(at, "tools/call", {"name": "list_activities",
                                       "arguments": {"start": "2026-10-20", "end": "2026-11-04"}}, rid=3)
    tekst = r["result"]["content"][0]["text"]
    assert s == 200 and "activities 2026-10-20..2026-11-04" in tekst, r
    s, r = mcp_call(at, "tools/call", {"name": "get_wellness",
                                       "arguments": {"start": "2020-01-01", "end": "2026-11-04"}}, rid=4)
    assert r["result"]["isError"] and "range too long" in r["result"]["content"][0]["text"], r
    print(f"5. MCP: {len(namen)} read-only tools, echte data ({tekst.count(chr(10))} regels), "
          "invoervalidatie OK")

    # 6 -------------------------------------------------------------------
    rf = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client_id}
    s, _, b = req("POST", "/token", rf, form=True)
    assert s == 200, (s, b)
    nieuw = json.loads(b)
    assert nieuw["refresh_token"] != tokens["refresh_token"]
    assert mcp_call(at, "tools/list")[0] == 401, "oude access-token hoort na rotatie te vervallen"
    assert mcp_call(nieuw["access_token"], "tools/list")[0] == 200
    s, _, b = req("POST", "/token", rf, form=True)  # hergebruik oude refresh
    assert s == 400, (s, b)
    assert mcp_call(nieuw["access_token"], "tools/list")[0] == 401, "familie had ingetrokken moeten zijn"
    print("6. refresh roteert; hergebruik oude refresh trekt hele familie in OK")

    # 7 -------------------------------------------------------------------
    v3, c3 = pkce()
    rid3 = authorize(client_id, c3)
    time.sleep(31 - time.time() % 30)  # volgende TOTP-stap (replay-bescherming)
    s, h, _ = req("POST", "/login", {"req": rid3, "password": PW, "totp": pyotp.TOTP(SECRET).now(),
                                     "action": "allow"}, form=True)
    assert s == 303, s
    c = urllib.parse.parse_qs(urllib.parse.urlparse(h["location"]).query)["code"][0]
    t3 = json.loads(req("POST", "/token", {"grant_type": "authorization_code", "code": c,
                                           "redirect_uri": CALLBACK, "client_id": client_id,
                                           "code_verifier": v3}, form=True)[2])
    assert mcp_call(t3["access_token"], "tools/list")[0] == 200
    revoke_all(server.store)
    assert mcp_call(t3["access_token"], "tools/list")[0] == 401
    s, _, b = req("POST", "/token", {"grant_type": "refresh_token", "client_id": client_id,
                                     "refresh_token": t3["refresh_token"]}, form=True)
    assert s == 401 and "invalid_client" in b, (s, b)
    print("7. revoke-all: tokens direct ongeldig, client moet opnieuw registreren OK")

    # 8 -------------------------------------------------------------------
    codes = [req("POST", "/login", {"req": "x", "password": "y", "totp": "000000"}, form=True)[0]
             for _ in range(12)]
    assert 429 in codes, codes
    print("8. rate limit op /login → 429 OK")
    print("\nAlle MCP-servertests geslaagd.")
    srv.should_exit = True


if __name__ == "__main__":
    main()
