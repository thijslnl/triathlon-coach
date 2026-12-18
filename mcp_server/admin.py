"""Beheer van de MCP-toegang (draai in de tricoach-mcp-container)::

    docker exec -it tricoach-mcp python -m mcp_server.admin init          # wachtwoord + TOTP
    docker exec -it tricoach-mcp python -m mcp_server.admin set-password
    docker exec -it tricoach-mcp python -m mcp_server.admin reset-totp
    docker exec    tricoach-mcp python -m mcp_server.admin clients        # wie heeft toegang
    docker exec    tricoach-mcp python -m mcp_server.admin revoke-client <client_id-prefix>
    docker exec    tricoach-mcp python -m mcp_server.admin revoke-all     # alles intrekken

Intrekken werkt direct: lopende access-tokens worden bij de eerstvolgende
request geweigerd, refresh-tokens ook, en de client moet zich opnieuw
registreren — wat een nieuwe login (wachtwoord + TOTP) vereist.
"""

from __future__ import annotations

import argparse
import getpass
import sys
import time

import pyotp

from mcp_server.auth import AuthStore, hash_password, revoke_all, revoke_client

ISSUER = "tricoach MCP"


def _ask_password() -> str:
    while True:
        pw = getpass.getpass("Nieuw wachtwoord (min. 12 tekens): ")
        if len(pw) < 12:
            print("Te kort.")
            continue
        if pw != getpass.getpass("Nogmaals: "):
            print("Komt niet overeen.")
            continue
        return pw


def _show_totp(secret: str) -> None:
    uri = pyotp.TOTP(secret).provisioning_uri(name="athlete", issuer_name=ISSUER)
    try:
        import qrcode

        qr = qrcode.QRCode(border=1)
        qr.add_data(uri)
        qr.make()
        qr.print_ascii(invert=True)
    except ImportError:
        pass
    print(f"\nTOTP-geheim (handmatig invoeren in je authenticator-app): {secret}")
    print(f"of de URI: {uri}\n")


def _confirm_totp(secret: str) -> bool:
    for _ in range(3):
        code = input("Ter controle: huidige 6-cijferige code uit de app: ").strip()
        if pyotp.TOTP(secret).verify(code, valid_window=1):
            return True
        print("Klopt niet, probeer opnieuw.")
    return False


def cmd_init(store: AuthStore, args) -> int:
    if store.owner() and not args.force:
        print("Al ingesteld. Gebruik set-password / reset-totp, of init --force.")
        return 1
    pw = _ask_password()
    secret = pyotp.random_base32()
    _show_totp(secret)
    if not _confirm_totp(secret):
        print("Niet bevestigd; er is niets opgeslagen.")
        return 1
    store.execute("INSERT INTO owner (id, password_hash, totp_secret, updated_at) VALUES (1,?,?,?) "
                  "ON CONFLICT(id) DO UPDATE SET password_hash = excluded.password_hash, "
                  "totp_secret = excluded.totp_secret, last_totp_step = NULL, failed_logins = 0, "
                  "locked_until = NULL, updated_at = excluded.updated_at",
                  (hash_password(pw), secret, time.strftime("%Y-%m-%dT%H:%M:%S")))
    print("Ingesteld. Voeg de connector nu toe in Claude.")
    return 0


def cmd_set_password(store: AuthStore, args) -> int:
    if not store.owner():
        print("Nog niet ingesteld: draai eerst init.")
        return 1
    store.execute("UPDATE owner SET password_hash = ?, failed_logins = 0, locked_until = NULL, "
                  "updated_at = ? WHERE id = 1",
                  (hash_password(_ask_password()), time.strftime("%Y-%m-%dT%H:%M:%S")))
    print("Wachtwoord gewijzigd (bestaande tokens blijven geldig; revoke-all om die ook in te trekken).")
    return 0


def cmd_reset_totp(store: AuthStore, args) -> int:
    if not store.owner():
        print("Nog niet ingesteld: draai eerst init.")
        return 1
    secret = pyotp.random_base32()
    _show_totp(secret)
    if not _confirm_totp(secret):
        print("Niet bevestigd; het oude TOTP-geheim blijft.")
        return 1
    store.execute("UPDATE owner SET totp_secret = ?, last_totp_step = NULL, updated_at = ? WHERE id = 1",
                  (secret, time.strftime("%Y-%m-%dT%H:%M:%S")))
    print("Nieuw TOTP-geheim actief.")
    return 0


def _ts(t) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t else "—"


def cmd_clients(store: AuthStore, args) -> int:
    rows = store.execute(
        "SELECT c.client_id, c.client_name, c.created_at, c.last_used_at, c.revoked_at, "
        "(SELECT count(*) FROM tokens t WHERE t.client_id = c.client_id AND t.revoked_at IS NULL "
        " AND t.expires_at > ?) FROM clients c ORDER BY c.created_at", (time.time(),))
    if not rows:
        print("Geen geregistreerde clients.")
    for cid, naam, created, used, revoked, n in rows:
        status = f"INGETROKKEN {_ts(revoked)}" if revoked else f"actief, {n} geldige tokens"
        print(f"{cid}  {naam or '?':12}  aangemaakt {_ts(created)}  laatst {_ts(used)}  {status}")
    o = store.owner()
    print(f"\neigenaar: {'ingesteld' if o else 'NIET ingesteld (init)'}"
          + (f", geblokkeerd tot {_ts(o['locked_until'])}" if o and o['locked_until']
             and o['locked_until'] > time.time() else ""))
    return 0


def cmd_revoke_client(store: AuthStore, args) -> int:
    rows = store.execute("SELECT client_id FROM clients WHERE client_id LIKE ? AND revoked_at IS NULL",
                         (args.client_id + "%",))
    if len(rows) != 1:
        print(f"{len(rows)} actieve clients passen bij {args.client_id!r}; geef een langer prefix.")
        return 1
    revoke_client(store, rows[0][0])
    print(f"Client {rows[0][0]} en al zijn tokens ingetrokken.")
    return 0


def cmd_revoke_all(store: AuthStore, args) -> int:
    n = revoke_all(store)
    print(f"{n} client(s) en alle tokens ingetrokken. Claude moet opnieuw koppelen (met login).")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m mcp_server.admin")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("init")
    s.add_argument("--force", action="store_true")
    s.set_defaults(func=cmd_init)
    sub.add_parser("set-password").set_defaults(func=cmd_set_password)
    sub.add_parser("reset-totp").set_defaults(func=cmd_reset_totp)
    sub.add_parser("clients").set_defaults(func=cmd_clients)
    s = sub.add_parser("revoke-client")
    s.add_argument("client_id")
    s.set_defaults(func=cmd_revoke_client)
    sub.add_parser("revoke-all").set_defaults(func=cmd_revoke_all)
    args = p.parse_args(argv)
    return args.func(AuthStore(), args)


if __name__ == "__main__":
    sys.exit(main())
