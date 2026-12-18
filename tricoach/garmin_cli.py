"""Command-line ingang voor de Garmin-sync (periodiek via cron).

Draait ín de triatlon-coach-container, zodat code, ``.env``, tokens en de
database precies dezelfde zijn als die van de app::

    docker exec -it -w /app triatlon-coach python -m tricoach.garmin_cli login
    docker exec -w /app triatlon-coach python -m tricoach.garmin_cli sync
    docker exec -w /app triatlon-coach python -m tricoach.garmin_cli sync --since 2026-05-31
    docker exec -w /app triatlon-coach python -m tricoach.garmin_cli status

``sync`` haalt elke run de activiteiten op (één lijst-call, plus downloads van
wat nieuw is) en de wellness alleen als de vorige geslaagde wellness-run ouder
is dan ``--wellness-every`` minuten (standaard 120): slaap/HRV/rustpols
veranderen niet elk kwartier, en zo blijft het aantal Garmin-calls laag.

Nieuwe activiteiten krijgen hun coach-feedback (of de transport-vraag) bij
het eerstvolgende openen van de app — een cron kan niets vragen.

Exitcodes (voor het cronscript):
    0  geslaagd (of niets te doen)
    1  deels mislukt (bijv. één download), de rest is binnen
    2  inloggen nodig: tokens geweigerd/verlopen → ``login`` draaien
    3  overgeslagen: er liep al een sync (app of vorige run)
    4  Garmin rate limit (429): deze run gestopt, volgende probeert opnieuw
    5  onverwachte fout

Logt alleen aantallen en foutsoorten, nooit gezondheidswaarden of credentials.
"""

from __future__ import annotations

import argparse
import getpass
import logging
import os
import sys
from datetime import date, datetime, timedelta

EXIT_OK, EXIT_PARTIAL, EXIT_AUTH, EXIT_BUSY, EXIT_RATE, EXIT_FAIL = 0, 1, 2, 3, 4, 5

log = logging.getLogger("tricoach.garmin_cli")


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    # Bibliotheken loggen URL's en soms antwoorden: alleen waarschuwingen.
    for naam in ("garminconnect", "urllib3", "httpx", "anthropic", "curl_cffi"):
        logging.getLogger(naam).setLevel(logging.WARNING)


def _context():
    """Config, databaseverbinding (mét automatische backup) en paden — exact
    zoals de app ze opbouwt."""
    import dotenv

    from tricoach import backup as db_backup
    from tricoach.archive import uploads_root
    from tricoach.config import PROJECT_ROOT, load_config, resolve_path
    from tricoach.storage import connect

    dotenv.load_dotenv(PROJECT_ROOT / ".env")
    config = load_config()
    settings = db_backup.settings_from_config(config, PROJECT_ROOT)
    conn = connect(resolve_path(config, "database"), settings)
    return config, conn, resolve_path(config, "memory_dir"), uploads_root(config)


def _date(s: str) -> date:
    try:
        return date.fromisoformat(s)
    except ValueError as e:
        raise argparse.ArgumentTypeError("gebruik YYYY-MM-DD") from e


# -------------------------------------------------------------------- login --

def cmd_login(args) -> int:
    from tricoach import garmin_sync

    if garmin_sync.has_tokens() and not args.force:
        try:
            garmin_sync.connect_client(tokens_only=True)
            print("Al ingelogd: de bewaarde tokens werken. Gebruik --force voor een verse login.")
            return EXIT_OK
        except garmin_sync.GarminSyncError:
            print("Bewaarde tokens werken niet meer; verse login.")

    email, password = garmin_sync.credentials()
    if not email:
        email = input("Garmin e-mail: ").strip()
        os.environ["GARMIN_EMAIL"] = email
    if not password:
        password = getpass.getpass("Garmin wachtwoord: ")
        os.environ["GARMIN_PASSWORD"] = password

    try:
        status, payload = garmin_sync.connect_client(fresh=True)
        if status == "mfa":
            client, state = payload
            code = input("Garmin vraagt een MFA-code (mail/app): ").strip()
            garmin_sync.complete_mfa(client, state, code)
    except garmin_sync.GarminSyncError as e:
        print(f"Inloggen mislukt: {e}")
        return EXIT_AUTH
    if not garmin_sync.has_tokens():
        print("Ingelogd, maar de tokens konden niet worden bewaard (schrijfrechten data/?).")
        return EXIT_FAIL
    print(f"Ingelogd. Tokens bewaard in {garmin_sync.TOKEN_DIR} — de periodieke sync "
          "gebruikt ze vanaf nu zonder wachtwoord.")
    return EXIT_OK


# --------------------------------------------------------------------- sync --

def _wellness_due(conn, every_min: int) -> bool:
    from tricoach import garmin_sync

    laatste = garmin_sync.last_success(conn, "wellness")
    return laatste is None or datetime.now() - laatste >= timedelta(minutes=every_min)


def cmd_sync(args) -> int:
    from tricoach import garmin_sync

    config, conn, memory_dir, uploads_dir = _context()
    g = config.get("garmin", {})
    exit_code = EXIT_OK
    meldingen: list[str] = []
    try:
        with garmin_sync.sync_lock():
            try:
                _, raw = garmin_sync.connect_client(tokens_only=True)
            except garmin_sync.GarminAuthError as e:
                garmin_sync.status_failure(conn, "activities", garmin_sync.safe_message(e))
                log.error("inloggen nodig: %s", e)
                return EXIT_AUTH
            client = garmin_sync.ThrottledClient(raw, pause=args.pause)

            if args.only in (None, "activities"):
                from tricoach.feedback import auto_feedback_enabled
                from tricoach.llm import LLMRouter
                from tricoach.llm.observations import session_observation
                from tricoach.weather import wind_for_activity

                router = LLMRouter(config, memory_dir)
                a = garmin_sync.sync_activities(
                    client, conn, config, memory_dir,
                    days=int(g.get("activities_days", 14)),
                    observation_fn=(lambda act, tiz: session_observation(router, act, tiz))
                    if auto_feedback_enabled(config) else None,
                    weather_fn=lambda act: wind_for_activity(act, memory_dir),
                    uploads_dir=uploads_dir,
                    since=args.since,
                    queue_feedback=True,
                )
                c = a.counts()
                log.info("activiteiten: %s", " ".join(f"{k}={v}" for k, v in c.items()))
                try:
                    n_namen = garmin_sync.backfill_activity_names(client, conn)
                    if n_namen:
                        log.info("namen: %d sessie(s) kregen hun Garmin-naam", n_namen)
                except Exception as e:  # cosmetisch: mag de sync nooit breken
                    log.warning("namen ophalen mislukt: %s", garmin_sync.safe_message(e))
                for fout in a.errors:
                    log.warning("activiteit mislukt: %s", fout)
                if a.new:
                    meldingen.append(f"{len(a.new)} nieuwe activiteit(en)")
                if a.replaced:
                    meldingen.append(f"{len(a.replaced)} vervangen door betere opname")
                if a.duplicates:
                    meldingen.append(f"{a.duplicates} dubbel overgeslagen")
                if a.errors:
                    exit_code = EXIT_PARTIAL

            doe_wellness = args.only in (None, "wellness") and (
                args.since or args.force_wellness or args.only == "wellness"
                or _wellness_due(conn, args.wellness_every))
            if doe_wellness:
                w = garmin_sync.sync_wellness(
                    client, conn, days=args.wellness_days, since=args.since)
                log.info("wellness: days=%d fetched=%d changed=%d weight_days=%d errors=%d",
                         w.days, w.fetched, w.changed, w.weight_days, len(w.errors))
                if w.changed:
                    meldingen.append(f"wellness {w.changed} dag(en) bijgewerkt")
                if w.errors:
                    exit_code = EXIT_PARTIAL
            else:
                log.info("wellness: niet aan de beurt (elke %d min)", args.wellness_every)

            garmin_sync.mark_synced(
                conn, "periodiek: " + (" · ".join(meldingen) or "niets nieuws"))
            log.info("klaar: %d Garmin-calls", client.calls)
    except garmin_sync.SyncBusy:
        log.info("overgeslagen: er loopt al een sync")
        return EXIT_BUSY
    except garmin_sync.GarminAuthError as e:
        log.error("inloggen nodig: %s", e)
        return EXIT_AUTH
    except garmin_sync.GarminRateLimitError as e:
        log.error("rate limit: %s", e)
        return EXIT_RATE
    except garmin_sync.GarminSyncError as e:
        log.error("sync mislukt: %s", garmin_sync.safe_message(e))
        return EXIT_FAIL
    except Exception as e:  # noqa: BLE001 — altijd een nette exitcode
        log.error("onverwachte fout: %s", garmin_sync.safe_message(e))
        return EXIT_FAIL
    finally:
        conn.close()
    return exit_code


# ------------------------------------------------------------------- status --

def cmd_status(args) -> int:
    from tricoach import garmin_sync

    _, conn, _, _ = _context()
    try:
        print(f"tokens: {'aanwezig' if garmin_sync.has_tokens() else 'ONTBREKEN'}")
        for dt, s in sorted(garmin_sync.load_status(conn).items()):
            print(f"\n[{dt}]")
            for k in ("last_attempt", "last_success", "last_result", "last_error_at", "last_error"):
                print(f"  {k:13} {s.get(k) or '—'}")
        n = conn.execute("SELECT count(*) FROM garmin_pending_feedback").fetchone()[0]
        print(f"\nwachten op feedback (bij openen app): {n}")
        rows = conn.execute(
            "SELECT garmin_id, start_time, activity_type, device_product, status, "
            "matched_key, attempts FROM garmin_activity_seen "
            "WHERE status != 'imported' ORDER BY last_seen DESC LIMIT 15").fetchall()
        if rows:
            print("\nniet (gewoon) geïmporteerd, recentst eerst:")
            for r in rows:
                print("  " + " | ".join(str(v) if v is not None else "—" for v in r))
    finally:
        conn.close()
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tricoach.garmin_cli",
                                     description="Garmin-sync voor tricoach")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("login", help="eenmalige (interactieve) login, incl. MFA")
    p.add_argument("--force", action="store_true", help="ook als de tokens nog werken")
    p.set_defaults(func=cmd_login)

    p = sub.add_parser("sync", help="activiteiten (+ wellness als die aan de beurt is)")
    p.add_argument("--since", type=_date, help="backfill vanaf YYYY-MM-DD (activiteiten én wellness)")
    p.add_argument("--only", choices=["activities", "wellness"])
    p.add_argument("--force-wellness", action="store_true", help="wellness nu, ongeacht het interval")
    p.add_argument("--wellness-every", type=int, default=120, metavar="MIN",
                   help="wellness hooguit eens per zoveel minuten (standaard 120)")
    p.add_argument("--wellness-days", type=int, default=7,
                   help="venster voor een gewone wellness-run (standaard 7 dagen)")
    p.add_argument("--pause", type=float, default=1.0,
                   help="seconden tussen Garmin-calls (standaard 1.0)")
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser("status", help="laatste sync per datatype, fouten, wachtrij")
    p.set_defaults(func=cmd_status)

    args = parser.parse_args(argv)
    _setup_logging(args.verbose)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
