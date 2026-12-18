"""Automatische databasebackup vóór elke wijziging.

**Hoe een wijziging wordt herkend.** Niet per module een aanroep (dan mist er
altijd één), maar via SQLite's *authorizer*: een callback die SQLite bij het
voorbereiden van elk statement aanroept, vóórdat er iets wordt uitgevoerd.
Meldt die een schrijfactie (INSERT/UPDATE/DELETE/ALTER/DROP) op een gewone
tabel, dan wordt eerst een backup gemaakt. ``CREATE TABLE IF NOT EXISTS`` meldt
zich als INSERT op ``sqlite_master`` — ook als de tabel al bestaat — en de
schema-aanmaak bij elke verbinding zou dus steeds een backup triggeren; tabellen
die met ``sqlite_`` beginnen tellen daarom niet mee.

**Toestand van vóór de wijziging.** De backup loopt via een aparte verbinding
met :meth:`sqlite3.Connection.backup` (de online backup-API, consistent ook
terwijl de app draait). Die tweede verbinding ziet alleen gecommitte data, dus
de backup bevat precies de toestand van vóór de schrijfactie die hem triggerde.

**Bundelen.** Meerdere writes binnen één handeling (een hele krachtsessie, een
Garmin-sync) leveren één backup op: is de nieuwste backup jonger dan
``cooldown_min`` minuten, dan wordt er geen nieuwe gemaakt. Afgesproken met de
atleet op 28-09-2026 (een set loggen is een eigen klik; zonder cooldown gaf
één training ~20 backups en besloegen de laatste 50 maar twee trainingen).

**Mislukt = geblokkeerd.** Lukt de backup niet, dan weigert de authorizer het
statement; de write gaat niet door. :class:`GuardedConnection` vertaalt SQLite's
kale "not authorized" naar een :class:`BackupError` met de echte oorzaak, zodat
de gebruiker een duidelijke melding ziet.

**Retentie** (:func:`select_to_keep`, afgesproken 28-09-2026): de laatste
``keep_last`` (3) backups — om een fout van vandaag/gisteren terug te kunnen
draaien — plus de nieuwste van elk van de laatste ``keep_weeks`` (4)
kalenderweken, plus de nieuwste van elk van de ``keep_months`` (5)
kalendermaanden daarvóór. Samen ~12 backups die ~6 maanden terugreiken; al het
andere wordt opgeruimd.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

log = logging.getLogger("tricoach.backup")

FILENAME_RE = re.compile(r"^training_(\d{8}_\d{6})(?:_(\d+))?\.db$")
LOGFILE = "backup.log"

# Authorizer-actiecodes die de database wijzigen. Voor de eerste groep is
# arg1 de tabelnaam (om sqlite_master/sqlite_sequence uit te sluiten).
_TABLE_WRITES = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE}
# Pure boekhoudtabellen van de Garmin-sync (laatste sync-moment, status per
# datatype): die worden bij élke periodieke sync (elke 20 min) bijgewerkt
# zonder dat er trainings- of gezondheidsdata verandert. Een backup daarvoor
# zou elke run een kopie van de hele database opleveren; echte data-writes in
# dezelfde run (nieuwe activiteit, gewijzigde wellnessdag) triggeren de backup
# nog steeds. Afgesproken 04-11-2026 bij de Garmin-cron.
_NO_BACKUP_TABLES = {"sync_state", "garmin_sync_status"}
_SCHEMA_WRITES = {
    sqlite3.SQLITE_ALTER_TABLE, sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_DROP_INDEX,
    sqlite3.SQLITE_DROP_VIEW, sqlite3.SQLITE_DROP_TRIGGER,
}


class BackupError(sqlite3.DatabaseError):
    """De automatische backup is mislukt; de schrijfactie is afgebroken."""


@dataclass
class BackupSettings:
    backup_dir: Path
    cooldown_min: float = 10.0
    keep_last: int = 3
    keep_weeks: int = 4
    keep_months: int = 5


def settings_from_config(config: dict, project_root: Path) -> BackupSettings:
    """Lees de backupinstellingen uit config.yaml (met defaults).

    ``paths.backups`` mag absoluut zijn (bijv. een andere schijf) of
    relatief aan de projectroot.
    """
    pad = Path((config.get("paths") or {}).get("backups", "data/backups"))
    if not pad.is_absolute():
        pad = project_root / pad
    b = config.get("backup") or {}
    return BackupSettings(
        backup_dir=pad,
        cooldown_min=float(b.get("cooldown_min", 10)),
        keep_last=int(b.get("keep_last", 3)),
        keep_weeks=int(b.get("keep_weeks", 4)),
        keep_months=int(b.get("keep_months", 5)),
    )


# ------------------------------------------------------------------ bestanden --


def _stamp(path: Path) -> datetime | None:
    m = FILENAME_RE.match(path.name)
    return datetime.strptime(m.group(1), "%Y%m%d_%H%M%S") if m else None


def list_backups(backup_dir: Path) -> list[tuple[datetime, Path]]:
    """Alle backupbestanden in de map, oudste eerst."""
    if not backup_dir.exists():
        return []
    uit = [(ts, p) for p in backup_dir.iterdir() if (ts := _stamp(p))]
    return sorted(uit, key=lambda x: (x[0], x[1].name))


def _log_regel(backup_dir: Path, tekst: str) -> None:
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        with open(backup_dir / LOGFILE, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now().isoformat(timespec='seconds')} {tekst}\n")
    except OSError:
        pass  # het logbestand zelf mag een backup niet laten mislukken


def make_backup(db_path: Path | str, settings: BackupSettings, reason: str = "") -> Path:
    """Maak nu een backup van ``db_path`` en ruim daarna op volgens de retentie.

    Schrijft eerst naar een ``.part``-bestand en hernoemt pas na succes, zodat
    een half geschreven backup nooit voor een echte wordt aangezien.
    """
    d = settings.backup_dir
    d.mkdir(parents=True, exist_ok=True)
    nu = datetime.now()
    basis = f"training_{nu:%Y%m%d_%H%M%S}"
    doel, n = d / f"{basis}.db", 1
    while doel.exists():
        n += 1
        doel = d / f"{basis}_{n}.db"
    tmp = doel.with_name(doel.name + ".part")

    t0 = time.monotonic()
    src = sqlite3.connect(str(db_path), timeout=30)
    try:
        dst = sqlite3.connect(str(tmp))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    tmp.replace(doel)
    duur = time.monotonic() - t0

    _log_regel(d, f"OK {doel.name} ({duur:.1f}s){f' — {reason}' if reason else ''}")
    log.info("Backup %s gemaakt (%s)", doel.name, reason)
    prune(settings)
    return doel


# ------------------------------------------------------------------- retentie --


def select_to_keep(stamps: list[datetime], now: datetime, keep_last: int = 3,
                   keep_weeks: int = 4, keep_months: int = 5) -> set[datetime]:
    """Welke backups blijven bewaard (pure functie, zie moduledocstring).

    Rollend op kalendergrenzen: het weekvenster zijn de lopende ISO-week en de
    ``keep_weeks - 1`` weken ervóór; de maanden zijn de ``keep_months``
    kalendermaanden die vóór dat venster vallen (een maand die deels in het
    weekvenster valt, telt mee met zijn oudere deel)."""
    if not stamps:
        return set()
    oplopend = sorted(stamps)
    houden = set(oplopend[-keep_last:]) if keep_last > 0 else set()

    week_start = datetime.combine(now.date() - timedelta(days=now.weekday()), datetime.min.time())
    venster_start = week_start - timedelta(weeks=max(keep_weeks, 1) - 1)
    per_week: dict[tuple, datetime] = {}
    per_maand: dict[tuple, datetime] = {}
    for ts in oplopend:  # oplopend: de laatste per sleutel wint
        if keep_weeks > 0 and ts >= venster_start:
            per_week[ts.isocalendar()[:2]] = ts
        else:
            per_maand[(ts.year, ts.month)] = ts
    houden |= set(per_week.values())
    if keep_months > 0:
        maanden = sorted(per_maand, reverse=True)[:keep_months]
        houden |= {per_maand[m] for m in maanden}
    return houden


def prune(settings: BackupSettings, now: datetime | None = None) -> list[Path]:
    """Verwijder backups die buiten de retentie vallen. Geeft de verwijderde paden."""
    alle = list_backups(settings.backup_dir)
    houden = select_to_keep([ts for ts, _ in alle], now or datetime.now(),
                            settings.keep_last, settings.keep_weeks, settings.keep_months)
    weg = []
    for ts, p in alle:
        if ts not in houden:
            try:
                p.unlink()
                weg.append(p)
            except OSError as e:
                _log_regel(settings.backup_dir, f"FOUT opruimen {p.name}: {e}")
    # Bij meerdere bestanden met dezelfde tijdstempel (_2, _3) houden we ze
    # allemaal: ze delen dezelfde sleutel in `houden`.
    return weg


# -------------------------------------------------------------------- bewaking --


class BackupGuard:
    """De authorizer-callback plus de bundel-/foutadministratie per verbinding."""

    def __init__(self, db_path: Path | str, settings: BackupSettings):
        self.db_path = Path(db_path)
        self.settings = settings
        self.last_error: Exception | None = None

    def recent_backup_exists(self) -> bool:
        alle = list_backups(self.settings.backup_dir)
        if not alle or self.settings.cooldown_min <= 0:
            return False
        return datetime.now() - alle[-1][0] < timedelta(minutes=self.settings.cooldown_min)

    def authorizer(self, action, arg1, arg2, db_name, trigger):
        if db_name == "temp":
            return sqlite3.SQLITE_OK
        if action in _TABLE_WRITES:
            if (arg1 or "").startswith("sqlite_") or arg1 in _NO_BACKUP_TABLES:
                return sqlite3.SQLITE_OK
        elif action not in _SCHEMA_WRITES:
            return sqlite3.SQLITE_OK
        try:
            if self.recent_backup_exists():
                return sqlite3.SQLITE_OK
            make_backup(self.db_path, self.settings, reason=f"vóór schrijfactie op {arg1}")
        except Exception as e:  # noqa: BLE001 — elke oorzaak blokkeert de write
            self.last_error = e
            _log_regel(self.settings.backup_dir, f"FOUT backup mislukt, write geblokkeerd: {e!r}")
            log.error("Backup mislukt, schrijfactie geblokkeerd: %r", e)
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK


def _vertaal(conn: "GuardedConnection", exc: sqlite3.DatabaseError):
    guard = getattr(conn, "backup_guard", None)
    if guard is not None and guard.last_error is not None:
        oorzaak, guard.last_error = guard.last_error, None
        return BackupError(
            f"Automatische backup mislukt ({oorzaak}). De wijziging is afgebroken "
            f"en NIET opgeslagen. Controleer de backupmap "
            f"({guard.settings.backup_dir}) en probeer het opnieuw.")
    return None


class GuardedCursor(sqlite3.Cursor):
    def _run(self, fn, *a, **k):
        try:
            return fn(*a, **k)
        except sqlite3.DatabaseError as e:
            nieuw = _vertaal(self.connection, e)
            if nieuw is not None:
                raise nieuw from e
            raise

    def execute(self, *a, **k):
        return self._run(super().execute, *a, **k)

    def executemany(self, *a, **k):
        return self._run(super().executemany, *a, **k)

    def executescript(self, *a, **k):
        return self._run(super().executescript, *a, **k)


class GuardedConnection(sqlite3.Connection):
    """``sqlite3.Connection`` die backupfouten als :class:`BackupError` doorgeeft."""

    backup_guard: BackupGuard | None = None

    def cursor(self, factory=GuardedCursor):
        return super().cursor(factory)

    def _run(self, fn, *a, **k):
        try:
            return fn(*a, **k)
        except sqlite3.DatabaseError as e:
            nieuw = _vertaal(self, e)
            if nieuw is not None:
                raise nieuw from e
            raise

    def execute(self, *a, **k):
        return self._run(super().execute, *a, **k)

    def executemany(self, *a, **k):
        return self._run(super().executemany, *a, **k)

    def executescript(self, *a, **k):
        return self._run(super().executescript, *a, **k)


def install(conn: GuardedConnection, db_path: Path | str, settings: BackupSettings) -> BackupGuard:
    guard = BackupGuard(db_path, settings)
    conn.backup_guard = guard
    conn.set_authorizer(guard.authorizer)
    return guard

