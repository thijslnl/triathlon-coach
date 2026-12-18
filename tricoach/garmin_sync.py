"""Synchronisatie met Garmin Connect: wellness-data en activiteiten.

Gebruikt ``python-garminconnect`` (cyberjunky) — een **onofficiële** wrapper om
de Connect-sessie, niet de officiële Health API. Sinds 0.3.x gebruikt die
library niet meer ``garth`` (deprecated nadat Garmin de auth-flow wijzigde)
maar een eigen login met DI-OAuth-tokens. Daarom is alles hier op zacht falen
gebouwd: elke netwerk- of API-fout wordt een :class:`GarminSyncError` (of een
overgeslagen dag/activiteit), nooit een crash van het dashboard.

Twee ingangen gebruiken deze module:

- de app (sync-knop en de stille auto-sync bij openen), en
- de periodieke sync via ``python -m tricoach.garmin_cli sync`` (cron,
  elk kwartier). Een gedeelde lock (:func:`sync_lock`) voorkomt
  dat die twee tegelijk schrijven.

Inloggen:

- Credentials komen uit environment variables ``GARMIN_EMAIL`` en
  ``GARMIN_PASSWORD`` (via ``.env``, dat buiten git blijft) — nooit uit code
  of config.yaml.
- Na de eerste login worden de tokens bewaard in ``data/garmin_tokens/``
  (binnen de al-geïgnoreerde ``data/``-map); ze verversen zichzelf, dus een
  wachtwoord of MFA is pas weer nodig als Garmin de refresh-token intrekt.
- MFA wordt ondersteund zonder blocking prompt: :func:`connect_client` geeft
  dan status ``"mfa"`` terug en de UI (of de CLI) vraagt de code op, waarna
  :func:`complete_mfa` de login afmaakt.

Activiteiten-sync:

- Nieuwe activiteiten worden als origineel FIT-bestand gedownload en door de
  bestaande import-pipeline (:func:`tricoach.importer.import_zip`) gehaald —
  dus mét archief (``uploads/yyyy/mm/...``), trainingslog en dedup.
- Deduplicatie in drie lagen:

  1. **Garmin activity-ID** vóór het downloaden (``activities.garmin_activity_id``
     plus de tabel ``garmin_activity_seen``, die ook overgeslagen dubbele
     opnames onthoudt). Soft-verwijderde sessies blijven daardoor verwijderd.
  2. **Starttijd-sleutel** in de pipeline zelf (exact dezelfde FIT-sessie).
  3. **Overlap**: dezelfde sport(familie) en óf de start binnen 3 minuten óf
     minstens 50% overlap in tijd. Dat vangt de dubbele fietsopname bij een
     brick/triatlon (fietscomputer naast het multisport-horloge) en een
     virtuele rit die ook op het horloge stond.

- **Welk toestel wint** bij overlap (afgesproken 04-11-2026): fietscomputer
  boven indoor-apps, en die boven het horloge (:func:`device_rank`). Komt de
  betere opname later binnen dan de mindere, dan wordt de mindere
  soft-verwijderd (herstelbaar) en neemt de nieuwe haar plek in een combo,
  haar notitie/label en haar feedback over (:func:`_replace_activity`).
- Handmatige upload blijft gewoon bestaan en is ongewijzigd (terugvaloptie en
  voor gecorrigeerde/samengevoegde bestanden).

Logging: alleen aantallen en foutsoorten, nooit gezondheidswaarden of
credentials.
"""

from __future__ import annotations

import dataclasses
import fcntl
import io
import json
import logging
import os
import re
import sqlite3
import time
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from tricoach import wellness
from tricoach.config import PROJECT_ROOT
from tricoach.importer import ImportResult, import_zip
from tricoach.sportzones import TRANSITION

log = logging.getLogger("tricoach.garmin_sync")

# Tokens van garminconnect; in data/ zodat ze buiten git blijven en een
# container-herstart overleven (data/ is een bind-mount).
TOKEN_DIR = PROJECT_ROOT / "data" / "garmin_tokens"

# Dagen die bij een wellness-sync altijd opnieuw worden opgehaald, ook als ze
# al gevuld zijn: Garmin werkt recente dagen gedurende de dag nog bij.
REFRESH_DAYS = 2

# Lock die app en periodieke sync delen. /tmp in de container: de CLI draait
# via `docker exec` in dezelfde container als de app, dus ze zien hetzelfde
# bestand (en flock werkt betrouwbaar op tmpfs/overlay, niet altijd op shfs).
LOCK_PATH = Path(os.getenv("TRICOACH_SYNC_LOCK", "/tmp/tricoach-garmin-sync.lock"))

# Dedup op overlap: zelfde sportfamilie en start binnen dit venster, óf de
# opnames overlappen minstens deze fractie van de kortste van de twee.
OVERLAP_START_WINDOW_S = 180.0
OVERLAP_MIN_FRACTION = 0.5

# Een download die blijft mislukken wordt na zoveel pogingen niet meer
# geprobeerd (status 'failed' in garmin_activity_seen; zichtbaar via
# `garmin_cli status`).
MAX_DOWNLOAD_ATTEMPTS = 3

# Coach-feedback alleen voor verse sessies: een backfill van weken terug hoort
# geen stapel feedback op oude trainingen op te leveren bij het openen van de app.
FEEDBACK_MAX_AGE_DAYS = 3


class GarminSyncError(Exception):
    """Sync kon niet (verder): duidelijke melding voor de UI, geen crash."""


class GarminAuthError(GarminSyncError):
    """Tokens/credentials geweigerd: opnieuw inloggen nodig (CLI exit 2)."""


class GarminRateLimitError(GarminSyncError):
    """Garmin geeft herhaald 429: deze run stopt, de volgende probeert opnieuw."""


class SyncBusy(Exception):
    """Er loopt al een sync (app of periodiek); deze wordt overgeslagen."""


# Fouten die per-onderdeel-vangnetten niet mogen inslikken: die moeten de hele
# run stoppen in plaats van stilletjes elke volgende call ook te laten falen.
_FATAL = (GarminAuthError, GarminRateLimitError)


def safe_message(e: BaseException, limit: int = 240) -> str:
    """Foutmelding zonder e-mailadressen of tokens, voor logs en de status-tabel."""
    msg = f"{type(e).__name__}: {e}"
    msg = re.sub(r"[\w.+-]+@[\w-]+\.[\w.-]+", "<email>", msg)
    msg = re.sub(r"(?i)(token|ticket|password|secret|cookie)[\"'=: ]+\S+", r"\1=<redacted>", msg)
    return msg[:limit]


# ------------------------------------------------------------------- login --

def credentials() -> tuple[str | None, str | None]:
    """GARMIN_EMAIL en GARMIN_PASSWORD uit de environment (.env)."""
    return os.getenv("GARMIN_EMAIL"), os.getenv("GARMIN_PASSWORD")


def has_tokens() -> bool:
    """Staan er bewaarde login-tokens? (Zegt niet of ze nog geldig zijn.)"""
    return TOKEN_DIR.exists() and any(TOKEN_DIR.iterdir())


def connect_client(tokens_only: bool = False, fresh: bool = False):
    """Maak verbinding met Garmin Connect.

    Geeft ``("ok", client)`` bij succes of ``("mfa", (client, state))`` als
    Garmin een MFA-code vraagt — de UI toont dan een invoerveld en rondt af
    met :func:`complete_mfa`. Probeert eerst de bewaarde tokens; pas daarna
    (tenzij ``tokens_only``, voor de stille automatische sync) een verse
    login met de credentials uit de environment. ``fresh`` slaat de bewaarde
    tokens over (CLI ``login --force``); die worden pas bij succes vervangen.

    Raises:
        GarminAuthError: geen geldige tokens bij ``tokens_only``.
        GarminSyncError: geen credentials, of het inloggen mislukt
            (verkeerd wachtwoord, Garmin-wijziging, geen netwerk).
    """
    try:
        from garminconnect import Garmin
    except ImportError as e:
        raise GarminSyncError(
            "Package 'garminconnect' is niet geïnstalleerd — de container "
            "draait op een image van vóór de requirements-wijziging. Bouw de "
            "image opnieuw ('docker build -t triatlon-coach:latest .' in de "
            "projectmap) en maak de container daarop opnieuw aan."
        ) from e

    if has_tokens() and not fresh:
        try:
            client = Garmin()
            client.login(str(TOKEN_DIR))
            return "ok", client
        except Exception:
            pass  # tokens verlopen/ongeldig: door naar een verse login

    if tokens_only:
        raise GarminAuthError(
            "Geen geldige Garmin-tokens — log eenmalig in via de sync-knop "
            "in de zijbalk of met 'python -m tricoach.garmin_cli login'."
        )

    email, password = credentials()
    if not email or not password:
        raise GarminSyncError(
            "Geen Garmin-inloggegevens: zet GARMIN_EMAIL en GARMIN_PASSWORD "
            "in .env (naast de ANTHROPIC_API_KEY) en herstart de container."
        )
    try:
        client = Garmin(email=email, password=password, return_on_mfa=True)
        result1, result2 = client.login()
    except Exception as e:
        raise GarminSyncError(f"Inloggen bij Garmin mislukt: {safe_message(e)}") from e

    if result1 == "needs_mfa":
        return "mfa", (client, result2)
    _save_tokens(client)
    # Bij return_on_mfa keert login() vroeg terug ZONDER het profiel te laden;
    # endpoints die de display name in de URL zetten (o.a. de dagsamenvatting
    # met rustpols/stress/body battery) falen dan stilletjes. Opnieuw inloggen
    # via de zojuist bewaarde tokens laadt het profiel wél.
    return "ok", _relogin_via_tokens(client)


def complete_mfa(client, client_state: dict, mfa_code: str):
    """Rond een MFA-login af met de code van de gebruiker en bewaar tokens."""
    try:
        client.resume_login(client_state, mfa_code.strip())
    except Exception as e:
        raise GarminSyncError(f"MFA-code niet geaccepteerd: {safe_message(e)}") from e
    _save_tokens(client)
    return _relogin_via_tokens(client)


def _garth(client):
    """Het interne token-object: ``garth`` (<=0.2.x) of ``client`` (0.3.x)."""
    return getattr(client, "garth", None) or getattr(client, "client", None)


def _save_tokens(client) -> None:
    """Bewaar de tokens; mislukken is niet fataal (dan volgende keer
    opnieuw inloggen)."""
    try:
        TOKEN_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(TOKEN_DIR, 0o700)
        _garth(client).dump(str(TOKEN_DIR))
    except Exception:
        pass


def _relogin_via_tokens(client):
    """Verse client via de bewaarde tokens (mét profiel); anders de oude."""
    from garminconnect import Garmin

    if not has_tokens():
        return client
    try:
        vers = Garmin()
        vers.login(str(TOKEN_DIR))
        return vers
    except Exception:
        return client


def logout() -> None:
    """Vergeet de bewaarde tokens (koppeling verwijderen)."""
    if TOKEN_DIR.exists():
        for p in TOKEN_DIR.iterdir():
            p.unlink()


# --------------------------------------------------------------- throttling --

def _classify(e: BaseException) -> str:
    """Soort fout op naam (geen harde afhankelijkheid van garminconnect)."""
    naam = type(e).__name__
    tekst = str(e)
    if "TooManyRequests" in naam or re.search(r"\b429\b", tekst):
        return "rate"
    if "Authentication" in naam or re.search(r"\b401\b", tekst):
        return "auth"
    if "ConnectionError" in naam or isinstance(e, (ConnectionError, TimeoutError, OSError)):
        return "transient"
    if re.search(r"\b5\d\d\b", tekst) and "Error" in naam:
        return "transient"
    return "other"


class ThrottledClient:
    """Proxy om een Garmin-client: pauze vóór elke API-call, backoff bij 429
    en tijdelijke fouten, en duidelijke fouttypen bij auth-problemen.

    Garmin heeft geen gedocumenteerde limieten voor deze (onofficiële)
    endpoints; accounts die te hard pollen krijgen 429's en in het ergste geval
    een tijdelijke blokkade. Daarom: rustig aan, en bij herhaald 429 stoppen.
    """

    def __init__(self, client, pause: float = 1.0, max_retries: int = 3,
                 backoff: tuple[float, ...] = (30.0, 90.0, 240.0), sleep=time.sleep):
        self._client = client
        self._pause = pause
        self._max_retries = max_retries
        self._backoff = backoff
        self._sleep = sleep
        self._last = 0.0
        self.calls = 0

    def _wait(self) -> None:
        tekort = self._pause - (time.monotonic() - self._last)
        if tekort > 0:
            self._sleep(tekort)
        self._last = time.monotonic()

    def __getattr__(self, name):
        attr = getattr(self._client, name)
        if not callable(attr):
            return attr

        def wrapped(*args, **kwargs):
            for poging in range(self._max_retries + 1):
                self._wait()
                self.calls += 1
                try:
                    return attr(*args, **kwargs)
                except Exception as e:  # noqa: BLE001 — hieronder per soort
                    soort = _classify(e)
                    if soort == "auth":
                        raise GarminAuthError(
                            f"Garmin weigert de sessie ({name}): opnieuw inloggen nodig") from e
                    if soort in ("rate", "transient") and poging < self._max_retries:
                        wacht = self._backoff[min(poging, len(self._backoff) - 1)]
                        log.warning("%s bij %s, poging %d — %ds wachten",
                                    soort, name, poging + 1, int(wacht))
                        self._sleep(wacht)
                        continue
                    if soort == "rate":
                        raise GarminRateLimitError(
                            f"Garmin geeft herhaald 429 ({name}); run gestopt") from e
                    raise
        return wrapped


# --------------------------------------------------------------------- lock --

@contextmanager
def sync_lock(blocking: bool = False):
    """Exclusieve lock voor één sync tegelijk (app én periodieke CLI).

    Raises:
        SyncBusy: er loopt al een sync en ``blocking`` is False.
    """
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    fh = open(LOCK_PATH, "a+")
    try:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError as e:
            raise SyncBusy("er loopt al een Garmin-sync") from e
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
    finally:
        fh.close()


# --------------------------------------------------------------- sync-status --

SYNC_STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS sync_state (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""

# Eigen tabellen van de Garmin-sync (04-11-2026). Los van de trainingsdata;
# garmin_sync_status is pure boekhouding en triggert geen databasebackup
# (zie tricoach.backup._NO_BACKUP_TABLES).
SYNC_SCHEMA = SYNC_STATE_SCHEMA + """
CREATE TABLE IF NOT EXISTS garmin_sync_status (
    data_type     TEXT PRIMARY KEY,   -- 'activities' / 'wellness'
    last_attempt  TEXT,               -- begin van de laatste poging
    last_success  TEXT,               -- einde van de laatste geslaagde run
    last_error    TEXT,               -- laatste foutmelding (zonder data/credentials)
    last_error_at TEXT,
    last_result   TEXT                -- aantallen van de laatste geslaagde run (JSON)
);
CREATE TABLE IF NOT EXISTS garmin_activity_seen (
    garmin_id      TEXT PRIMARY KEY,
    start_time     TEXT,              -- startTimeGMT uit de Garmin-lijst
    activity_type  TEXT,              -- typeKey (road_biking, multi_sport, ...)
    device_id      TEXT,
    device_product TEXT,              -- uit het FIT-bestand (productnaam)
    status         TEXT NOT NULL,     -- imported / duplicate / replaced / deleted_kept /
                                      -- manual / empty / error / failed
    matched_key    TEXT,              -- activity_key waar hij dubbel mee was / die hij verving
    detail         TEXT,
    attempts       INTEGER DEFAULT 0,
    first_seen     TEXT,
    last_seen      TEXT
);
CREATE TABLE IF NOT EXISTS garmin_pending_feedback (
    activity_key        TEXT PRIMARY KEY,
    garmin_id           TEXT,
    observation         TEXT,
    wind_json           TEXT,
    transport_suggested INTEGER,
    created_at          TEXT
);
"""


def ensure_sync_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(SYNC_SCHEMA)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _set_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.executescript(SYNC_STATE_SCHEMA)
    conn.execute(
        "INSERT INTO sync_state (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    conn.commit()


def get_state(conn: sqlite3.Connection, key: str) -> str | None:
    conn.executescript(SYNC_STATE_SCHEMA)
    row = conn.execute(
        "SELECT value FROM sync_state WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def last_sync(conn: sqlite3.Connection) -> datetime | None:
    """Wanneer is er voor het laatst (succesvol) gesynct?"""
    val = get_state(conn, "last_sync")
    try:
        return datetime.fromisoformat(val) if val else None
    except ValueError:
        return None


def mark_synced(conn: sqlite3.Connection, samenvatting: str) -> None:
    """Leg het sync-moment en een korte samenvatting vast (voor de UI)."""
    _set_state(conn, "last_sync", _now())
    _set_state(conn, "last_sync_summary", samenvatting)


def status_attempt(conn: sqlite3.Connection, data_type: str) -> None:
    ensure_sync_tables(conn)
    conn.execute(
        "INSERT INTO garmin_sync_status (data_type, last_attempt) VALUES (?, ?) "
        "ON CONFLICT(data_type) DO UPDATE SET last_attempt = excluded.last_attempt",
        (data_type, _now()))
    conn.commit()


def status_success(conn: sqlite3.Connection, data_type: str, counts: dict) -> None:
    ensure_sync_tables(conn)
    conn.execute(
        "INSERT INTO garmin_sync_status (data_type, last_success, last_result) "
        "VALUES (?, ?, ?) ON CONFLICT(data_type) DO UPDATE SET "
        "last_success = excluded.last_success, last_result = excluded.last_result",
        (data_type, _now(), json.dumps(counts, sort_keys=True)))
    conn.commit()


def status_failure(conn: sqlite3.Connection, data_type: str, message: str) -> None:
    ensure_sync_tables(conn)
    conn.execute(
        "INSERT INTO garmin_sync_status (data_type, last_error, last_error_at) "
        "VALUES (?, ?, ?) ON CONFLICT(data_type) DO UPDATE SET "
        "last_error = excluded.last_error, last_error_at = excluded.last_error_at",
        (data_type, message[:500], _now()))
    conn.commit()


def load_status(conn: sqlite3.Connection) -> dict[str, dict]:
    ensure_sync_tables(conn)
    cols =["data_type", "last_attempt", "last_success", "last_error",
            "last_error_at", "last_result"]
    return {r[0]: dict(zip(cols, r)) for r in conn.execute(
        f"SELECT {','.join(cols)} FROM garmin_sync_status")}


def last_success(conn: sqlite3.Connection, data_type: str) -> datetime | None:
    val = load_status(conn).get(data_type, {}).get("last_success")
    try:
        return datetime.fromisoformat(val) if val else None
    except ValueError:
        return None


# ------------------------------------------------------------- wellness-sync --

@dataclass
class WellnessSyncResult:
    """Uitkomst van één wellness-sync, voor de melding in de UI."""

    days: int = 0            # dagen bekeken
    fetched: int = 0         # dagen daadwerkelijk opgehaald
    changed: int = 0         # dagen waarvan iets in de database veranderde
    rhr_filled: int = 0      # dagen met rustpols
    hrv_filled: int = 0      # dagen met HRV
    weight_days: int = 0     # dagen met een gewichtsmeting uit Garmin
    errors: list[str] = field(default_factory=list)


def _get(d, *pad, default=None):
    """Veilig genest uitlezen van de (wisselvallige) Garmin-antwoorden."""
    for sleutel in pad:
        if isinstance(d, list):
            if not isinstance(sleutel, int) or sleutel >= len(d):
                return default
            d = d[sleutel]
        elif isinstance(d, dict):
            d = d.get(sleutel)
        else:
            return default
        if d is None:
            return default
    return d


def _fetch_day(client, dag: date) -> dict:
    """Haal de wellness-waarden van één dag op; elk deel mag los mislukken
    (behalve auth- en rate-limitfouten: die stoppen de run)."""
    iso = dag.isoformat()
    waarden: dict = {}

    try:
        stats = client.get_stats(iso) or {}
        waarden.update({
            "resting_hr": stats.get("restingHeartRate"),
            "stress_avg": stats.get("averageStressLevel"),
            "body_battery_high": stats.get("bodyBatteryHighestValue"),
            "body_battery_low": stats.get("bodyBatteryLowestValue"),
        })
    except _FATAL:
        raise
    except Exception:
        pass

    if waarden.get("resting_hr") is None:
        # De dagsamenvatting kan falen of de rustpols weglaten; het aparte
        # rustpols-endpoint is dan de terugval.
        try:
            rhr = client.get_rhr_day(iso)
            waarden["resting_hr"] = _get(
                rhr, "allMetrics", "metricsMap",
                "WELLNESS_RESTING_HEART_RATE", 0, "value")
        except _FATAL:
            raise
        except Exception:
            pass

    try:
        hrv = client.get_hrv_data(iso) or {}
        s = hrv.get("hrvSummary") or {}
        waarden.update({
            "hrv_last_night": s.get("lastNightAvg"),
            "hrv_weekly_avg": s.get("weeklyAvg"),
            "hrv_status": s.get("status"),
            "hrv_baseline_low": _get(s, "baseline", "balancedLow"),
            "hrv_baseline_high": _get(s, "baseline", "balancedUpper"),
        })
    except _FATAL:
        raise
    except Exception:
        pass

    try:
        slaap = client.get_sleep_data(iso) or {}
        dto = slaap.get("dailySleepDTO") or {}
        waarden.update({
            "sleep_s": dto.get("sleepTimeSeconds"),
            "deep_s": dto.get("deepSleepSeconds"),
            "light_s": dto.get("lightSleepSeconds"),
            "rem_s": dto.get("remSleepSeconds"),
            "awake_s": dto.get("awakeSleepSeconds"),
            "sleep_score": _get(dto, "sleepScores", "overall", "value"),
        })
    except _FATAL:
        raise
    except Exception:
        pass

    try:
        readiness = client.get_training_readiness(iso)
        waarden.update({
            "training_readiness": _get(readiness, 0, "score"),
            "readiness_level": _get(readiness, 0, "level"),
        })
    except _FATAL:
        raise
    except Exception:
        pass

    try:
        metrics = client.get_max_metrics(iso)
        # Antwoordvorm wisselt per accounttype: soms een lijst, soms een dict.
        eerste = metrics[0] if isinstance(metrics, list) and metrics else metrics
        waarden.update({
            "vo2max_run": _get(eerste, "generic", "vo2MaxPreciseValue")
            or _get(eerste, "generic", "vo2MaxValue"),
            "vo2max_bike": _get(eerste, "cycling", "vo2MaxPreciseValue")
            or _get(eerste, "cycling", "vo2MaxValue"),
        })
    except _FATAL:
        raise
    except Exception:
        pass

    return waarden


def _fetch_weights(client, start: date, end: date) -> dict[date, dict]:
    """Gewicht (en vetpercentage) per dag uit Garmin Connect, in één call.

    Garmin levert het gewicht in grammen; bij meerdere metingen op één dag
    telt de laatste. Geeft een lege dict als er niets is of het endpoint
    faalt (de rest van de wellness-sync gaat dan gewoon door).
    """
    try:
        bc = client.get_body_composition(start.isoformat(), end.isoformat()) or {}
    except _FATAL:
        raise
    except Exception:
        return {}
    per_dag: dict[date, dict] = {}
    for m in sorted(bc.get("dateWeightList") or [],
                    key=lambda m: m.get("timestampGMT") or m.get("date") or 0):
        try:
            dag = date.fromisoformat(m["calendarDate"])
        except (KeyError, TypeError, ValueError):
            continue
        gewicht = m.get("weight")
        if gewicht is None:
            continue
        kg = float(gewicht) / 1000.0 if float(gewicht) > 500 else float(gewicht)
        per_dag[dag] = {"weight_kg": round(kg, 2), "body_fat_pct": m.get("bodyFat")}
    return per_dag


def sync_wellness(client, conn: sqlite3.Connection, days: int = 30,
                  since: date | None = None) -> WellnessSyncResult:
    """Haal de wellness-data van de laatste ``days`` dagen (of vanaf
    ``since``) op en sla ze op.

    Dagen die al compleet in de database staan (rustpols én HRV) worden
    overgeslagen, behalve de laatste :data:`REFRESH_DAYS` — die werkt Garmin
    gedurende de dag nog bij. Een dag die mislukt wordt overgeslagen, nooit
    fataal; alleen auth- en rate-limitfouten stoppen de run. Idempotent: een
    tweede run zonder nieuwe Garmin-data schrijft niets.
    """
    vandaag = date.today()
    if since is not None:
        days = max(1, (vandaag - since).days + 1)
    res = WellnessSyncResult(days=days)
    status_attempt(conn, "wellness")
    try:
        for terug in range(days):
            dag = vandaag - timedelta(days=terug)
            if terug >= REFRESH_DAYS and wellness.day_is_complete(conn, dag):
                continue
            try:
                waarden = _fetch_day(client, dag)
            except _FATAL:
                raise
            except Exception as e:  # vangnet; _fetch_day vangt zelf al per deel
                res.errors.append(f"{dag}: {safe_message(e, 120)}")
                continue
            if not any(v is not None for v in waarden.values()):
                continue
            res.fetched += 1
            if wellness.upsert_day(conn, dag, waarden):
                res.changed += 1
            if waarden.get("resting_hr") is not None:
                res.rhr_filled += 1
            if waarden.get("hrv_last_night") is not None:
                res.hrv_filled += 1

        gewichten = _fetch_weights(client, vandaag - timedelta(days=days - 1), vandaag)
        for dag, waarden in gewichten.items():
            res.weight_days += 1
            if wellness.upsert_day(conn, dag, waarden):
                res.changed += 1
    except _FATAL as e:
        status_failure(conn, "wellness", safe_message(e))
        raise
    except Exception as e:
        status_failure(conn, "wellness", safe_message(e))
        raise GarminSyncError(f"Wellness-sync mislukt: {safe_message(e)}") from e

    status_success(conn, "wellness", {
        "days": res.days, "fetched": res.fetched, "changed": res.changed,
        "weight_days": res.weight_days, "errors": len(res.errors)})
    if res.errors:
        status_failure(conn, "wellness", f"{len(res.errors)} dag(en) mislukt; eerste: {res.errors[0]}")
    return res


# ------------------------------------------------------- toestel-voorkeur --

# Productnamen van fietscomputers in FIT-bestanden beginnen hiermee.
BIKE_COMPUTER_PREFIXES = ("edge",)


def device_rank(manufacturer: str | None, product: str | None) -> int:
    """Hoe zwaar telt een opname bij een dubbele registratie van dezelfde rit?

    Afgesproken 04-11-2026: een fietscomputer (vermogen, cadans en
    GPS direct van de fiets) wint van alles; een app/trainer-opname
    (manufacturer ≠ garmin) van een horloge; het horloge is
    de terugval. Bij gelijke rang blijft wat er al was.
    """
    p = (product or "").lower()
    m = (manufacturer or "").lower()
    if p.startswith(BIKE_COMPUTER_PREFIXES):
        return 30
    if m and m not in ("garmin", "development"):
        return 20
    return 10


def fit_device(source) -> tuple[str | None, str | None]:
    """(manufacturer, product) uit het file_id-bericht van een FIT-bestand
    (pad of bytes). Leest alleen tot het eerste file_id-bericht."""
    import fitdecode

    stream = io.BytesIO(source) if isinstance(source, (bytes, bytearray)) else source
    try:
        with fitdecode.FitReader(stream) as fit:
            for frame in fit:
                if isinstance(frame, fitdecode.FitDataMessage) and frame.name == "file_id":
                    m = frame.get_value("manufacturer", fallback=None)
                    p = (frame.get_value("garmin_product", fallback=None)
                         or frame.get_value("product", fallback=None))
                    return (str(m) if m is not None else None,
                            str(p) if p is not None else None)
    except Exception:
        pass
    return None, None


def _device_of_existing(conn: sqlite3.Connection, garmin_id: str | None,
                        archived_path: str | None) -> tuple[str | None, str | None]:
    """Toestel van een al opgeslagen sessie: uit garmin_activity_seen, anders
    uit het gearchiveerde origineel."""
    if garmin_id:
        row = conn.execute(
            "SELECT device_product FROM garmin_activity_seen WHERE garmin_id = ?",
            (garmin_id,)).fetchone()
        if row and row[0]:
            # manufacturer is voor de rang alleen relevant bij niet-Garmin;
            # die staat dan als product "<manufacturer>:<product>" opgeslagen.
            if ":" in row[0]:
                m, p = row[0].split(":", 1)
                return m, p
            return "garmin", row[0]
    if archived_path:
        pad = Path(archived_path)
        pad = pad if pad.is_absolute() else PROJECT_ROOT / pad
        if pad.exists():
            return fit_device(str(pad))
    return None, None


def _device_label(manufacturer: str | None, product: str | None) -> str | None:
    if not product and not manufacturer:
        return None
    if (manufacturer or "garmin").lower() in ("garmin", "development"):
        return product
    return f"{manufacturer}:{product or ''}"


# ------------------------------------------------------- overlap-dedup --

_SPORT_FAMILY = {"cycling": "cycling", "running": "running", "swimming": "swimming"}


def _family(sport: str | None) -> str:
    return _SPORT_FAMILY.get(sport or "", sport or "")


def _ts(value):
    import pandas as pd

    t = pd.Timestamp(value)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def find_overlap(conn: sqlite3.Connection, act) -> dict | None:
    """Zoek een opgeslagen sessie die dezelfde training is als ``act`` (zelfde
    sportfamilie; start binnen 3 min of ≥50% overlap).

    Een niet-verwijderde sessie gaat voor; anders telt ook een soft-verwijderde
    (``deleted`` = True) — zodat een bewust verwijderde of handmatig
    samengevoegde opname niet via een ander Garmin-ID terugkomt.
    Wisselsessies tellen niet mee (die horen altijd bij hun multisport-bestand).
    """
    if act.sport == TRANSITION:
        return None
    start = _ts(act.start_time)
    dur = float(act.summary.get("total_elapsed_time") or act.duration_s or 0.0)
    end = start + _td(dur)
    venster_van = (start - _td(86400)).isoformat()
    venster_tot = (end + _td(86400)).isoformat()
    rows = conn.execute(
        "SELECT activity_key, sport, start_time, "
        # Verstreken tijd (incl. pauzes/rust tussen banen), niet de timertijd:
        # anders valt bijv. een losse zwemopname buiten een samengevoegde
        # zwemsessie met veel rust aan de kant.
        "COALESCE(json_extract(summary_json, '$.total_elapsed_time'), duration_s), "
        "garmin_activity_id, archived_path, deleted_at IS NOT NULL FROM activities "
        "WHERE sport != ? AND start_time BETWEEN ? AND ? AND activity_key != ?",
        (TRANSITION, venster_van, venster_tot, act.activity_key)).fetchall()
    beste = None
    for key, sport, st, dur_s, gid, archived, deleted in rows:
        if _family(sport) != _family(act.sport):
            continue
        s2 = _ts(st)
        e2 = s2 + _td(float(dur_s or 0.0))
        overlap = (min(end, e2) - max(start, s2)).total_seconds()
        kortste = max(1.0, min(dur, float(dur_s or 0.0)))
        if (abs((s2 - start).total_seconds()) <= OVERLAP_START_WINDOW_S
                or overlap / kortste >= OVERLAP_MIN_FRACTION):
            frac = overlap / kortste
            kandidaat = (not deleted, frac)
            if beste is None or kandidaat > (not beste["deleted"], beste["fraction"]):
                beste = {"activity_key": key, "garmin_id": gid, "deleted": bool(deleted),
                         "archived_path": archived, "fraction": frac}
    return beste


def _td(seconds: float):
    import pandas as pd

    return pd.Timedelta(seconds=seconds)


def _replace_activity(conn: sqlite3.Connection, memory_dir: Path, old_key: str,
                      new_key: str, garmin_id: str, label: str | None) -> bool:
    """De nieuwe (betere) opname neemt de plek van de oude in.

    De oude sessie wordt soft-verwijderd (herstelbaar via de app), met een
    statusregel in het trainingslog. De nieuwe neemt over: de plek in een
    combo (brick/triatlon), notitie, sessielabel, een transport-markering en
    de al gegeven coach-feedback — het is dezelfde rit, alleen beter gemeten.
    Geeft True als er feedback is overgenomen (dan hoeft er geen nieuwe).
    """
    from tricoach.removal import note_in_trainingslog
    from tricoach.storage import soft_delete_activity

    oud = conn.execute(
        "SELECT user_note, training_label, excluded_reason FROM activities "
        "WHERE activity_key = ?", (old_key,)).fetchone()
    if oud is None:
        return False
    note, training_label, excluded = oud
    conn.execute(
        "UPDATE activities SET user_note = COALESCE(user_note, ?), "
        "training_label = COALESCE(training_label, ?) WHERE activity_key = ?",
        (note, training_label, new_key))
    if excluded == "transport":
        conn.execute(
            "UPDATE activities SET excluded_reason = COALESCE(excluded_reason, ?) "
            "WHERE activity_key = ?", (excluded, new_key))

    def _bestaat(tabel: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (tabel,)).fetchone() is not None

    if _bestaat("combo_members"):
        conn.execute("UPDATE combo_members SET activity_key = ? WHERE activity_key = ?",
                     (new_key, old_key))
    carried = False
    if _bestaat("session_feedback") and conn.execute(
            "SELECT 1 FROM session_feedback WHERE activity_key = ? LIMIT 1",
            (old_key,)).fetchone():
        conn.execute("UPDATE session_feedback SET activity_key = ? WHERE activity_key = ?",
                     (new_key, old_key))
        carried = True
    conn.execute("DELETE FROM garmin_pending_feedback WHERE activity_key = ?", (old_key,))
    conn.commit()

    soft_delete_activity(conn, old_key)
    note_in_trainingslog(
        memory_dir, old_key,
        f"vervangen op {date.today():%d-%m-%Y} door de opname van "
        f"{label or 'een ander toestel'} (Garmin {garmin_id}) — zelfde rit, "
        "telt niet dubbel; herstellen kan op de Sessie-tab")
    return carried


# ---------------------------------------------------------- activiteiten-sync --

@dataclass
class ActivitySyncResult:
    """Uitkomst van één activiteiten-sync."""

    new: list[ImportResult] = field(default_factory=list)  # vers geïmporteerd
    skipped_known: int = 0    # al bekend (activity-ID), niet gedownload
    duplicates: int = 0       # gedownload maar dubbel (starttijd-sleutel of overlap)
    deleted_kept: int = 0     # soft-verwijderd en verwijderd gebleven
    replaced: list[tuple[str, str]] = field(default_factory=list)  # (oud, nieuw)
    feedback_carried: set[str] = field(default_factory=set)  # nieuw, feedback overgenomen
    queued_feedback: int = 0  # in garmin_pending_feedback gezet (CLI-sync)
    manual_skipped: int = 0   # handmatig ingevoerde Garmin-activiteit (geen FIT)
    errors: list[str] = field(default_factory=list)

    def counts(self) -> dict:
        return {"new": len(self.new), "known": self.skipped_known,
                "duplicates": self.duplicates, "deleted_kept": self.deleted_kept,
                "replaced": len(self.replaced), "queued_feedback": self.queued_feedback,
                "manual": self.manual_skipped, "errors": len(self.errors)}


def ensure_garmin_ids(conn: sqlite3.Connection) -> int:
    """Vul ``garmin_activity_id`` terug uit de bestandsnamen van eerdere imports.

    Garmin-exports heten ``<activityid>_ACTIVITY.fit`` (dezelfde conventie
    als :func:`tricoach.archive.activity_id`), dus voor handmatig geüploade
    sessies is de ID uit ``source_file`` te halen. Zo herkent de sync een
    handmatig geüploade activiteit vóór het downloaden — en andersom. Geeft
    het aantal aangevulde rijen terug; idempotent (schrijft niets als er
    niets aan te vullen is).
    """
    rows = conn.execute(
        "SELECT activity_key, source_file FROM activities "
        "WHERE garmin_activity_id IS NULL AND source_file IS NOT NULL"
    ).fetchall()
    n = 0
    for key, source_file in rows:
        m = re.search(r"\d{6,}", Path(source_file).name)
        if not m:
            continue
        conn.execute(
            "UPDATE activities SET garmin_activity_id = ? WHERE activity_key = ?",
            (m.group(), key),
        )
        n += 1
    if n:
        conn.commit()
    return n


def known_garmin_ids(conn: sqlite3.Connection) -> set[str]:
    """Alle Garmin activity-ID's die niet (meer) gedownload hoeven te worden:
    opgeslagen sessies (ook soft-verwijderde — een verwijderde activiteit mag
    de sync niet opnieuw binnenhalen) en eerder overgeslagen dubbele/handmatige
    activiteiten. Mislukte downloads tellen pas na
    :data:`MAX_DOWNLOAD_ATTEMPTS` pogingen als bekend."""
    ensure_sync_tables(conn)
    ids = {row[0] for row in conn.execute(
        "SELECT garmin_activity_id FROM activities "
        "WHERE garmin_activity_id IS NOT NULL")}
    ids |= {row[0] for row in conn.execute(
        "SELECT garmin_id FROM garmin_activity_seen WHERE status != 'error'")}
    return ids


def _record_seen(conn: sqlite3.Connection, aid: str, meta: dict, status: str,
                 device: str | None = None, matched: str | None = None,
                 detail: str | None = None) -> None:
    nu = _now()
    poging = 1 if status in ("error", "failed") else 0
    conn.execute(
        "INSERT INTO garmin_activity_seen (garmin_id, start_time, activity_type, "
        "device_id, device_product, status, matched_key, detail, attempts, "
        "first_seen, last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(garmin_id) DO UPDATE SET status = excluded.status, "
        "device_product = COALESCE(excluded.device_product, device_product), "
        "matched_key = COALESCE(excluded.matched_key, matched_key), "
        "detail = excluded.detail, attempts = attempts + excluded.attempts, "
        "last_seen = excluded.last_seen",
        (aid, meta.get("startTimeGMT"), _get(meta, "activityType", "typeKey"),
         str(meta.get("deviceId") or "") or None, device, status, matched,
         detail, poging, nu, nu))
    if status == "error":
        # Na te veel pogingen niet meer proberen.
        conn.execute(
            "UPDATE garmin_activity_seen SET status = 'failed' "
            "WHERE garmin_id = ? AND attempts >= ?", (aid, MAX_DOWNLOAD_ATTEMPTS))
    conn.commit()


def store_activity_name(conn: sqlite3.Connection, aid: str, meta: dict) -> None:
    """Zet de Garmin-naam ("Utrecht Hardlopen") bij de sessie met dit Garmin-ID."""
    naam = str(meta.get("activityName") or "").strip()
    conn.execute(
        "UPDATE activities SET activity_name = ? "
        "WHERE garmin_activity_id = ? AND activity_name IS NULL", (naam, aid))
    conn.commit()


def backfill_activity_names(client, conn: sqlite3.Connection) -> int:
    """Haal eenmalig de Garmin-namen op voor sessies die er nog geen hebben.

    Eén lijstopvraag over de periode van de oudste naamloze sessie tot nu.
    Niet (meer) gevonden ID's krijgen '' zodat ze niet elke sync opnieuw
    worden gevraagd. Geeft het aantal bijgewerkte sessies terug.
    """
    rij = conn.execute(
        "SELECT MIN(start_time), COUNT(*) FROM activities "
        "WHERE garmin_activity_id IS NOT NULL AND activity_name IS NULL").fetchone()
    if not rij or not rij[1]:
        return 0
    van = date.fromisoformat(str(rij[0])[:10]) - timedelta(days=1)
    lijst = client.get_activities_by_date(van.isoformat(), date.today().isoformat())
    namen = {str(m.get("activityId")): m for m in lijst or [] if m.get("activityId")}
    ids = [r[0] for r in conn.execute(
        "SELECT garmin_activity_id FROM activities "
        "WHERE garmin_activity_id IS NOT NULL AND activity_name IS NULL")]
    for aid in ids:
        store_activity_name(conn, aid, namen.get(str(aid), {}))
    return sum(1 for aid in ids if str(namen.get(str(aid), {}).get("activityName") or "").strip())


def _download_fit(client, aid: str) -> bytes:
    """Download het originele bestand en geef de FIT-bytes terug."""
    from garminconnect import Garmin

    data = client.download_activity(
        aid, dl_fmt=Garmin.ActivityDownloadFormat.ORIGINAL)
    if data[:2] == b"PK":  # zip
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for info in zf.infolist():
                if info.filename.lower().endswith(".fit"):
                    return zf.read(info)
        raise GarminSyncError(f"Download van activiteit {aid} bevat geen FIT-bestand")
    if not data:
        raise GarminSyncError(f"Download van activiteit {aid} is leeg")
    return data


def _as_zip(aid: str, fit_bytes: bytes) -> bytes:
    """Verpak als zip met de standaard-bestandsnaam ``<activityid>_ACTIVITY.fit``,
    zodat archief en dedup dezelfde naamconventie zien als bij een handmatige
    upload."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{aid}_ACTIVITY.fit", fit_bytes)
    return buf.getvalue()


def _download_as_zip(client, aid: str) -> bytes:
    """Achterwaarts compatibel: download + herverpakken in één stap."""
    return _as_zip(aid, _download_fit(client, aid))


def _queue_feedback(conn: sqlite3.Connection, r: ImportResult, aid: str) -> None:
    wind = dataclasses.asdict(r.wind) if r.wind is not None and dataclasses.is_dataclass(r.wind) else None
    conn.execute(
        "INSERT OR REPLACE INTO garmin_pending_feedback (activity_key, garmin_id, "
        "observation, wind_json, transport_suggested, created_at) VALUES (?,?,?,?,?,?)",
        (r.activity.activity_key, aid, r.observation,
         json.dumps(wind) if wind else None, int(bool(r.transport_suggested)), _now()))
    conn.commit()


def activity_window_start(conn: sqlite3.Connection, days: int) -> date:
    """Vanaf welke startdatum de activiteitenlijst wordt opgevraagd.

    Standaard de laatste ``days`` dagen (een activiteit kan dagen later bij
    Garmin binnenkomen als het horloge niet synct — de lijst kost één call);
    lag de laatste geslaagde sync verder terug, dan vanaf dat moment."""
    vandaag = date.today()
    start = vandaag - timedelta(days=days)
    laatste = last_success(conn, "activities")
    if laatste and laatste.date() - timedelta(days=1) < start:
        start = laatste.date() - timedelta(days=1)
    return start


def sync_activities(
    client,
    conn: sqlite3.Connection,
    config: dict,
    memory_dir: Path,
    days: int = 14,
    observation_fn=None,
    weather_fn=None,
    uploads_dir: Path | None = None,
    tmp_dir: Path | None = None,
    since: date | None = None,
    queue_feedback: bool = False,
) -> ActivitySyncResult:
    """Haal nieuwe activiteiten op en importeer ze.

    Venster: vanaf ``since`` (backfill), anders :func:`activity_window_start`.
    Elke onbekende activiteit gaat als origineel FIT-bestand door
    :func:`tricoach.importer.import_zip` — precies dezelfde route als een
    handmatige upload (archief, trainingslog, observatie, wind, dedup), plus
    de overlap-dedup met toestelvoorkeur (zie moduledocstring).

    ``queue_feedback`` (de periodieke CLI-sync): nieuwe sessies komen in
    ``garmin_pending_feedback`` en krijgen hun coach-feedback (of
    transport-vraag) bij het eerstvolgende openen van de app. De app-sync laat
    dit uit en genereert de feedback zelf meteen.
    """
    res = ActivitySyncResult()
    ensure_sync_tables(conn)
    status_attempt(conn, "activities")
    ensure_garmin_ids(conn)
    bekend = known_garmin_ids(conn)

    vandaag = date.today()
    van = since or activity_window_start(conn, days)
    try:
        lijst = client.get_activities_by_date(van.isoformat(), vandaag.isoformat())
    except _FATAL as e:
        status_failure(conn, "activities", safe_message(e))
        raise
    except Exception as e:
        status_failure(conn, "activities", safe_message(e))
        raise GarminSyncError(f"Activiteitenlijst ophalen mislukt: {safe_message(e)}") from e

    tmp_dir = tmp_dir or (PROJECT_ROOT / "data" / "sync_tmp")
    tmp_dir.mkdir(parents=True, exist_ok=True)

    # 1. Downloaden van wat nog onbekend is.
    downloads: list[tuple[str, dict, bytes, str | None, str | None]] = []
    try:
        for meta in lijst or []:
            aid = str(meta.get("activityId") or "")
            if not aid:
                continue
            if aid in bekend:
                res.skipped_known += 1
                continue
            if meta.get("manualActivity") or meta.get("isManualActivity"):
                _record_seen(conn, aid, meta, "manual", detail="handmatig ingevoerd, geen FIT")
                res.manual_skipped += 1
                continue
            try:
                fit_bytes = _download_fit(client, aid)
            except _FATAL:
                raise
            except Exception as e:
                res.errors.append(f"Activiteit {aid}: {safe_message(e, 120)}")
                _record_seen(conn, aid, meta, "error", detail=safe_message(e, 200))
                continue
            manufacturer, product = fit_device(fit_bytes)
            downloads.append((aid, meta, fit_bytes, manufacturer, product))
    except _FATAL as e:
        status_failure(conn, "activities", safe_message(e))
        # Wat al binnen is gewoon nog importeren; daarna de fout doorgeven.
        _import_downloads(conn, config, memory_dir, downloads, res, observation_fn,
                          weather_fn, uploads_dir, tmp_dir, queue_feedback)
        raise

    # 2. Importeren: beste toestel eerst, dan op starttijd. Komen fietscomputer
    #    en horloge in dezelfde run binnen, dan wint de eerste zonder vervanging.
    _import_downloads(conn, config, memory_dir, downloads, res, observation_fn,
                      weather_fn, uploads_dir, tmp_dir, queue_feedback)

    status_success(conn, "activities", res.counts())
    if res.errors:
        status_failure(conn, "activities",
                       f"{len(res.errors)} activiteit(en) mislukt; eerste: {res.errors[0]}")
    return res


def _import_downloads(conn, config, memory_dir, downloads, res, observation_fn,
                      weather_fn, uploads_dir, tmp_dir, queue_feedback) -> None:
    downloads = sorted(
        downloads,
        key=lambda d: (-device_rank(d[3], d[4]), str(d[1].get("startTimeGMT") or "")))
    for aid, meta, fit_bytes, manufacturer, product in downloads:
        rang = device_rank(manufacturer, product)
        label = _device_label(manufacturer, product)
        vervangingen: dict[str, str] = {}
        overgeslagen: dict[str, str] = {}

        def accept(act, _rang=rang):
            gevonden = find_overlap(conn, act)
            if not gevonden:
                return None
            oud_m, oud_p = _device_of_existing(
                conn, gevonden["garmin_id"], gevonden["archived_path"])
            if _rang > device_rank(oud_m, oud_p):
                if not gevonden["deleted"]:
                    vervangingen[act.activity_key] = gevonden["activity_key"]
                return None
            overgeslagen[act.activity_key] = gevonden["activity_key"]
            return f"dubbele opname van {gevonden['activity_key']}"

        tmp_zip = tmp_dir / f"{aid}.zip"
        try:
            tmp_zip.write_bytes(_as_zip(aid, fit_bytes))
            try:
                results = import_zip(
                    tmp_zip, conn, config, memory_dir,
                    observation_fn=observation_fn, weather_fn=weather_fn,
                    uploads_dir=uploads_dir, accept_fn=accept,
                )
            finally:
                tmp_zip.unlink(missing_ok=True)
        except Exception as e:
            res.errors.append(f"Activiteit {aid}: {safe_message(e, 120)}")
            _record_seen(conn, aid, meta, "error", device=label, detail=safe_message(e, 200))
            continue

        statussen = set()
        matched = None
        for r in results:
            key = r.activity.activity_key
            if r.status == "overgeslagen":
                res.duplicates += 1
                statussen.add("duplicate")
                matched = overgeslagen.get(key, matched)
                continue
            # ID registreren, óók bij duplicaten en verwijderde sessies:
            # dan slaat de volgende sync de download meteen over.
            conn.execute(
                "UPDATE activities SET garmin_activity_id = ? "
                "WHERE activity_key = ? AND garmin_activity_id IS NULL",
                (aid, key),
            )
            conn.commit()
            store_activity_name(conn, aid, meta)
            if r.status == "nieuw":
                res.new.append(r)
                statussen.add("imported")
                carried = False
                if key in vervangingen:
                    oud = vervangingen[key]
                    carried = _replace_activity(conn, memory_dir, oud, key, aid, label)
                    res.replaced.append((oud, key))
                    statussen.add("replaced")
                    matched = oud
                    if carried:
                        res.feedback_carried.add(key)
                vers = (_ts(datetime.now().astimezone()) - _ts(r.activity.start_time)
                        ).total_seconds() <= FEEDBACK_MAX_AGE_DAYS * 86400
                if (queue_feedback and vers and not carried
                        and r.activity.sport != TRANSITION):
                    _queue_feedback(conn, r, aid)
                    res.queued_feedback += 1
            elif r.status == "verwijderd":
                res.deleted_kept += 1
                statussen.add("deleted_kept")
            else:
                res.duplicates += 1
                statussen.add("duplicate")

        if "replaced" in statussen:
            status = "replaced"
        elif "imported" in statussen:
            status = "imported"
        elif "deleted_kept" in statussen:
            status = "deleted_kept"
        elif "duplicate" in statussen:
            status = "duplicate"
        else:
            status = "empty"
        _record_seen(conn, aid, meta, status, device=label, matched=matched)
