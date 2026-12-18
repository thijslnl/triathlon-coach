"""Tests voor de herkomst van de fietsdrempels (FTP en fiets-LTHR).

Draaien vanuit de projectroot::

    python tests/test_drempel_herkomst.py

Aanleiding: de coach bleef zeggen dat de FTP "handmatig
ingevuld" was en vroeg om een ramptest, terwijl die op 2 maart al op
indoor trainer was gereden (240 W). Oorzaak: een ``ftp_provisional``-vlag uit
eerder die nooit werd opgeruimd. Nu staat per drempel de bron, testdatum en
volgende test in de config, en gelden deze verificatiepunten:

1. een recente test (of een test met een geplande hertest) geeft geen
   voorbehoud; handmatig/geschat wel, en een verlopen test vraagt om een hertest;
2. het profielblok in doelen.md toont de bron en de datum;
3. de gebouwde coach-context bevat bij een ramptest van 2026-03-02 geen
   "handmatig" en geen verzoek om een ramptest (en de oude vlag deed dat wél).
"""

import copy
import re
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd

from tricoach import profile as profile_mod
from tricoach.feedback_context import build_feedback_context
from tricoach.fit_parser import ParsedActivity
from tricoach.sportzones import (
    CYCLING,
    KIND_FTP,
    KIND_LTHR,
    SOURCE_ESTIMATE,
    SOURCE_MANUAL,
    SOURCE_RAMP,
    hr_zone_bounds,
    set_threshold_origin,
    threshold_notes,
    threshold_origin,
    threshold_origin_text,
)
from tricoach.storage import connect, save_activity
from tricoach.zones import time_in_zones

TESTDAG = date(2026, 3, 2)
HERTESTWEEK = date(2026, 5, 11)


def _athlete(**cycling) -> dict:
    return {
        "max_hr": 185,
        "zone_pct_lthr": [0.80, 0.89, 0.95, 1.00],
        "thresholds": {
            "running": {"lthr": 160, "lthr_source": "Garmin-schatting"},
            "cycling": {"lthr": 152, "ftp": 240.0, **cycling},
        },
    }


def _config(athlete: dict) -> dict:
    return {"athlete": athlete, "races": [
        {"name": "Voorbeeldtriatlon", "date": "2027-06-01",
         "distances": "1,9 / 90 / 21,1 km", "target_time": "6:00"}]}


def _ramptest_athlete(next_due: date = HERTESTWEEK) -> dict:
    a = _athlete()
    set_threshold_origin(a, KIND_FTP, SOURCE_RAMP, tested_on=TESTDAG,
                         note="indoor trainer", next_test_due=next_due)
    return a


# --------------------------------------------------------------------------

def test_status_per_bron():
    """Wanneer hoort er een voorbehoud of testverzoek bij, en wanneer niet."""
    a = _ramptest_athlete()
    o = threshold_origin(a, KIND_FTP)
    assert o.describe() == ("ramptest 2026-03-02 (indoor trainer); volgende test "
                            "gepland week van 2026-05-11"), o.describe()

    # Twee weken na de test: vastgesteld, geen notitie, geen testverzoek.
    vandaag = date(2026, 3, 14)
    assert o.is_validated(vandaag) and not o.test_due(vandaag)
    assert threshold_notes(a, today=vandaag) == []

    # Test > 12 weken oud maar hertest nog gepland → nog steeds vastgesteld.
    lang = _ramptest_athlete(next_due=date(2026, 8, 3))
    assert threshold_origin(lang, KIND_FTP).is_validated(date(2026, 6, 15))

    # Test > 12 weken oud en niets gepland → hertest zinvol.
    oud = _athlete()
    set_threshold_origin(oud, KIND_FTP, SOURCE_RAMP, tested_on=TESTDAG)
    notes = threshold_notes(oud, today=date(2026, 6, 15))
    assert len(notes) == 1 and "hertest is zinvol" in notes[0], notes

    # Geplande hertest verstreken → aan de beurt.
    notes = threshold_notes(a, today=date(2026, 6, 15))
    assert "is aan de beurt" in notes[0], notes

    # Handmatig: dán wel het onderscheid noemen.
    hand = _athlete()
    set_threshold_origin(hand, KIND_FTP, SOURCE_MANUAL, tested_on=TESTDAG)
    notes = threshold_notes(hand, today=vandaag)
    assert "handmatig ingevuld, niet uit een test" in notes[0], notes

    # Geschatte fiets-LTHR met geplande test: voorbehoud, maar geen verzoek.
    set_threshold_origin(a, KIND_LTHR, SOURCE_ESTIMATE, tested_on=date(2026, 3, 3),
                         note="eigen duurdata", next_test_due=date(2026, 6, 1))
    notes = threshold_notes(a, today=vandaag)
    assert len(notes) == 1 and "fiets-LTHR (152 bpm) is een schatting" in notes[0]
    assert "gepland in de week van 2026-06-01" in notes[0]
    assert "zinvol" not in notes[0], notes

    # Herkomst vastleggen ruimt de oude provisional-vlag op.
    legacy = _athlete(ftp_provisional=True, ftp_review_reason="handmatig ingevuld",
                      ftp_review_after="2026-02-23")
    set_threshold_origin(legacy, KIND_FTP, SOURCE_RAMP, tested_on=TESTDAG)
    assert "ftp_provisional" not in legacy["thresholds"][CYCLING]
    print("1. status per bron: test geldig → stil; verlopen → hertest; "
          "handmatig/geschat → voorbehoud: OK")


def test_profielblok_toont_bron(tmp: Path):
    """Het door het dashboard beheerde blok noemt bron, testdatum en hertest."""
    a = _ramptest_athlete()
    blok = profile_mod.profile_block(_config(a))
    assert ("- **Drempel fietsen (FTP):** 240 W — ramptest 2026-03-02 "
            "(indoor trainer); volgende test gepland week van 2026-05-11") in blok, blok

    # Via update_doelen: de herkomst komt ook in de wijzigingslog.
    mem = tmp / "mem_profiel"
    mem.mkdir()
    (mem / "doelen.md").write_text("# Doelen & Voorkeuren\n", encoding="utf-8")
    wijzigingen = profile_mod.update_doelen(mem, _config(_athlete()), _config(a))
    assert any(w.startswith("FTP herkomst: — → ramptest 2026-03-02") for w in wijzigingen), wijzigingen
    print("2. profielblok en wijzigingslog tonen bron + datum: OK")


def _context(tmp: Path, athlete: dict, naam: str) -> str:
    """De volledige feedbackcontext voor één rit met vermogen, zonder API."""
    mem = tmp / naam
    mem.mkdir()
    (mem / "doelen.md").write_text(
        "# Doelen & Voorkeuren\n\n## Fysiologie\n\n- Max hartslag: 185\n",
        encoding="utf-8")
    config = _config(athlete)
    profile_mod.update_doelen(mem, config, config)

    conn = connect(tmp / f"{naam}.db")
    start = pd.Timestamp("2026-03-09 14:00", tz="UTC")
    rec = pd.DataFrame({
        "timestamp": pd.date_range(start, periods=1800, freq="s"),
        "heart_rate": [140] * 1800,
        "power": [200.0] * 1800,
    })
    act = ParsedActivity(
        activity_key="rit-20260309", sport=CYCLING, sub_sport="indoor_cycling",
        start_time=start, records=rec, lengths=pd.DataFrame(),
        summary={"total_timer_time": 1800.0, "total_distance": 15000.0,
                 "avg_heart_rate": 140, "avg_power": 200},
        source_file="test.fit")
    bounds = hr_zone_bounds(athlete, CYCLING)
    save_activity(conn, act, bounds, ftp=240.0)
    ctx = build_feedback_context(conn, mem, config, act,
                                 time_in_zones(rec, bounds))
    conn.close()
    return ctx


# Formuleringen waarmee de coach om een (ramp)test vroeg of de FTP wegzette.
VERBODEN = [
    r"handmatig",
    r"niet gevalideerd",
    r"FTP \(240 W\) is voorlopig",
    r"tijd om hem te toetsen",
    r"\b(doe|plan|rijd)\w*\s+(een|de)\s+(ramp|ftp-)test",
    r"ramptest op de trainer",
]


def test_context_zonder_handmatig_of_testverzoek(tmp: Path):
    """Regressie: met een recente ramptest geen 'handmatig' en geen testverzoek."""
    # De geplande hertest ligt altijd in de toekomst, zodat deze test ook na
    # mei 2026 de situatie "ramptest 2 maart + hertest gepland" toetst.
    hertest = max(HERTESTWEEK, date.today() + timedelta(weeks=2))
    ctx = _context(tmp, _ramptest_athlete(next_due=hertest), "nieuw")
    for patroon in VERBODEN:
        treffer = re.search(patroon, ctx, re.IGNORECASE)
        assert not treffer, f"'{treffer.group(0)}' staat in de context"
    assert "ramptest 2026-03-02 (indoor trainer)" in ctx
    assert "met een test vastgesteld en geldig" in ctx

    # Tegenproef: de oude vlag uit config.yaml leverde precies deze tekst op.
    oud = _athlete(ftp_provisional=True,
                   ftp_review_reason="handmatig ingevuld, niet uit een ramptest "
                                     "of 20-minutentest afgeleid",
                   ftp_review_after="2026-02-23")
    assert re.search("handmatig", _context(tmp, oud, "oud"), re.IGNORECASE)
    print("3. context bij ramptest 2026-03-02: geen 'handmatig', geen "
          "testverzoek (oude vlag gaf die wél): OK")


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="tricoach_herkomst_") as d:
        tmp = Path(d)
        test_status_per_bron()
        test_profielblok_toont_bron(tmp)
        test_context_zonder_handmatig_of_testverzoek(tmp)
    print("\nAlle herkomst-tests geslaagd ✓")


if __name__ == "__main__":
    main()
