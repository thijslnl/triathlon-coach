"""Testscript voor de automatische databasebackup (tricoach.backup).

Gebruik:  python tests/test_backup.py

Draait op tijdelijke databases en backupmappen; raakt de echte data niet aan.
"""

import sys
from pathlib import Path as _Path
sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))


import sqlite3
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

from tricoach import backup, body
from tricoach.strength import catalog, store
from tricoach.storage import connect

GESLAAGD, GEFAALD = [], []


def check(naam: str, voorwaarde: bool, toelichting: str = "") -> None:
    if voorwaarde:
        GESLAAGD.append(naam)
        print(f"  ✅ {naam}" + (f" — {toelichting}" if toelichting else ""))
    else:
        GEFAALD.append(naam)
        print(f"  ❌ {naam}" + (f" — {toelichting}" if toelichting else ""))


def _db_met_schema() -> tuple[Path, Path]:
    """Een database met alle tabellen al aangemaakt en geseed (zonder bewaking),
    zoals de echte database er bij het openen van de app bij ligt."""
    tmp = Path(tempfile.mkdtemp(prefix="tricoach_backup_test_"))
    db = tmp / "training.db"
    conn = connect(db)
    store.ensure_tables(conn)
    body.ensure_table(conn)
    conn.close()
    return db, tmp / "backups"


def _aantal(d: Path) -> int:
    return len(backup.list_backups(d))


def test_lezen_maakt_geen_backup() -> None:
    print("\n== Alleen lezen / schema-check: geen backup ==")
    db, bdir = _db_met_schema()
    conn = connect(db, backup.BackupSettings(bdir))
    store.ensure_tables(conn)
    body.ensure_table(conn)
    store.load_workouts(conn)
    store.load_sets(conn)
    catalog.load_implements(conn)
    check("geen backup na connect + ensure_tables + reads", _aantal(bdir) == 0, f"{_aantal(bdir)}")


def test_een_backup_per_sessie() -> None:
    print("\n== Sessie opslaan: precies één backup ==")
    db, bdir = _db_met_schema()
    conn = connect(db, backup.BackupSettings(bdir))
    tpl = catalog.load_templates(conn)
    wid = store.start_workout(conn, int(tpl.iloc[0]["id"]), 1, legs_feel=4)
    ex = int(catalog.load_exercises(conn).iloc[0]["id"])
    impl = int(catalog.load_implements(conn).iloc[1]["id"])
    for nr in range(1, 6):
        store.log_set(conn, wid, ex, nr, reps=8, implement_id=impl, plates_kg=10)
    store.complete_workout(conn, wid, 7.0, "goed")
    check("precies één backup", _aantal(bdir) == 1, f"{_aantal(bdir)}")

    # De backup bevat de toestand van vóór de eerste schrijfactie.
    _, pad = backup.list_backups(bdir)[0]
    b = sqlite3.connect(pad)
    check("backup = toestand vóór de wijziging (0 workouts)",
          b.execute("SELECT COUNT(*) FROM strength_workout").fetchone()[0] == 0)
    b.close()
    log = (bdir / backup.LOGFILE).read_text(encoding="utf-8")
    check("succes gelogd", " OK training_" in log)

    # Na de cooldown volgt bij de volgende wijziging wél een nieuwe backup.
    conn2 = connect(db, backup.BackupSettings(bdir, cooldown_min=0))
    store.update_workout(conn2, wid, notes="later aangepast")
    check("na de cooldown een nieuwe backup", _aantal(bdir) == 2, f"{_aantal(bdir)}")


def test_mislukte_backup_blokkeert() -> None:
    print("\n== Mislukte backup blokkeert de write ==")
    db, bdir = _db_met_schema()
    bdir.write_text("dit is een bestand, geen map")  # mkdir faalt
    conn = connect(db, backup.BackupSettings(bdir))
    tpl = catalog.load_templates(conn)
    try:
        store.start_workout(conn, int(tpl.iloc[0]["id"]), 1)
        check("BackupError", False, "geen fout")
    except backup.BackupError as e:
        check("BackupError met duidelijke melding", "NIET opgeslagen" in str(e), str(e)[:90])
    n = sqlite3.connect(db).execute("SELECT COUNT(*) FROM strength_workout").fetchone()[0]
    check("niets weggeschreven", n == 0, f"{n}")
    # Ook de catalogus (ander codepad) wordt geblokkeerd, niet alleen de sessie.
    try:
        catalog.add_implement(conn, "Kettlebell", 16)
        check("ook andere writes geblokkeerd", False)
    except backup.BackupError:
        check("ook andere writes geblokkeerd", True)


def test_retentie() -> None:
    print("\n== Retentie: laatste 3 + 4 weken + 5 maanden ==")
    nu = datetime(2026, 9, 28, 12, 0, 0)  # maandag
    # Elke 3 uur een backup, 400 dagen lang.
    stamps = [nu - timedelta(hours=3 * i) for i in range(8 * 400)]
    houden = backup.select_to_keep(stamps, nu, keep_last=3, keep_weeks=4, keep_months=5)
    oplopend = sorted(stamps)
    check("de laatste 3 blijven", set(oplopend[-3:]) <= houden)
    check("~12 backups in totaal", len(houden) == 3 + 4 + 5 - 1, f"{len(houden)} gehouden")
    # (-1: de nieuwste van deze week is ook een van de laatste 3.)

    venster = datetime(2026, 9, 7)  # maandag 3 weken vóór de lopende week
    weken = {s.isocalendar()[:2] for s in stamps if s >= venster}
    per_week = [max(s for s in stamps if s.isocalendar()[:2] == w) for w in weken]
    check("nieuwste van elk van de 4 weken", len(weken) == 4 and set(per_week) <= houden)

    ouder = [s for s in houden if s < venster]
    maanden = sorted({(s.year, s.month) for s in ouder})
    # September telt mee met zijn deel vóór het weekvenster (1 t/m 6 sept),
    # anders zou er een gat van bijna een week tussen weken en maanden vallen.
    check("5 maanden daarvóór, één per maand",
          maanden == [(2026, 5), (2026, 6), (2026, 7), (2026, 8), (2026, 9)] and len(ouder) == 5,
          f"{maanden}")
    aug = max(s for s in stamps if s < venster and (s.year, s.month) == (2026, 8))
    check("per maand de nieuwste (31-8)", aug in houden, f"{aug}")
    check("niets ouder dan ~5 maanden", min(houden) >= datetime(2026, 5, 1))
    sept_oud = [s for s in houden if s < venster and s.month == 9]
    check("september: de nieuwste vóór het weekvenster (6-9)",
          sept_oud == [datetime(2026, 9, 6, 21, 0)], f"{sept_oud}")

    # Op schijf: prune verwijdert precies wat buiten de retentie valt.
    d = Path(tempfile.mkdtemp(prefix="tricoach_retentie_"))
    for s in stamps[:600]:
        (d / f"training_{s:%Y%m%d_%H%M%S}.db").write_bytes(b"")
    (d / "iets_anders.txt").write_text("blijft")
    weg = backup.prune(backup.BackupSettings(d), now=nu)
    over = {ts for ts, _ in backup.list_backups(d)}
    check("prune houdt precies de selectie over",
          over == backup.select_to_keep(stamps[:600], nu), f"{len(weg)} verwijderd, {len(over)} over")
    check("andere bestanden blijven staan", (d / "iets_anders.txt").exists())


def main() -> int:
    print("Automatische backup — tests")
    for test in (test_lezen_maakt_geen_backup, test_een_backup_per_sessie,
                 test_mislukte_backup_blokkeert, test_retentie):
        test()
    print(f"\n{'=' * 60}")
    print(f"{len(GESLAAGD)} geslaagd, {len(GEFAALD)} gefaald")
    for naam in GEFAALD:
        print(f"  ❌ {naam}")
    return 1 if GEFAALD else 0


if __name__ == "__main__":
    sys.exit(main())
