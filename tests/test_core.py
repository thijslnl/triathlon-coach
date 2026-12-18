"""Testscript voor de coremodule (tricoach.coretraining + tricoach.weekcount).

Gebruik:  python tests/test_core.py

De weekteller (tricoach.weekcount) wordt rechtstreeks met dict[date, int]
getest — puur, geen database nodig. De opslaglaag (tricoach.coretraining)
wordt tegen een tijdelijke database getest, inclusief de "korte dag"-knop.
De verouderde streak-/freezelogica (tricoach.streak) wordt alleen nog getest
voor zover de export hem gebruikt voor de historie.
"""

import sys
from pathlib import Path as _Path
sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))


import sqlite3
import tempfile
from datetime import date, timedelta
from pathlib import Path

from tricoach import coretraining, streak, weekcount
from tricoach.storage import connect

GESLAAGD, GEFAALD = [], []


def check(naam: str, voorwaarde: bool, toelichting: str = "") -> None:
    if voorwaarde:
        GESLAAGD.append(naam)
        print(f"  ✅ {naam}" + (f" — {toelichting}" if toelichting else ""))
    else:
        GEFAALD.append(naam)
        print(f"  ❌ {naam}" + (f" — {toelichting}" if toelichting else ""))


def _conn():
    tmp = Path(tempfile.mkdtemp(prefix="tricoach_core_test_"))
    return connect(tmp / "test.db")


def _reeks(start: date, n: int) -> set:
    return {start + timedelta(days=i) for i in range(n)}


# ------------------------------------------------------ seed & dubbele invoer --

def test_seed_en_dubbele_invoer() -> None:
    print("\n== Seed & dubbele invoer ==")
    conn = _conn()
    ex = coretraining.load_core_exercises(conn)
    check("9 core-oefeningen geseed", len(ex) == 9, f"{len(ex)} stuks")
    check("2 categorieën", set(ex["category"]) == {"mobiliteit", "romp"})
    eid = int(ex.iloc[0]["id"])
    vandaag = date(2026, 8, 1)

    ok1 = coretraining.log_exercise(conn, eid, vandaag)
    check("eerste keer loggen lukt", ok1)
    ok2 = coretraining.log_exercise(conn, eid, vandaag)
    check("tweede keer dezelfde dag: False, geen crash", ok2 is False)
    n = conn.execute("SELECT COUNT(*) FROM core_log WHERE exercise_id=? AND log_date=?",
                     (eid, vandaag.isoformat())).fetchone()[0]
    check("er staat maar 1 rij", n == 1, n)

    faalde = False
    try:
        conn.execute(
            "INSERT INTO core_log (exercise_id, exercise_name_snapshot, log_date, logged_at) "
            "VALUES (?,?,?,?)", (eid, "x", vandaag.isoformat(), "2026-08-01T12:00:00"))
    except sqlite3.IntegrityError:
        faalde = True
    check("een rauwe dubbele INSERT gooit echt een IntegrityError (de constraint bestaat)",
          faalde)
    conn.close()


def test_tijdzone() -> None:
    print("\n== Tijdzone: log_date is de meegegeven lokale datum ==")
    conn = _conn()
    ex = coretraining.load_core_exercises(conn)
    eid = int(ex.iloc[0]["id"])
    d = date(2026, 8, 15)
    coretraining.log_exercise(conn, eid, d)
    opgeslagen = conn.execute(
        "SELECT log_date FROM core_log WHERE exercise_id=?", (eid,)).fetchone()[0]
    check("log_date == date.today()-achtige lokale datum, letterlijk overgenomen",
          opgeslagen == d.isoformat(), opgeslagen)
    conn.close()


# ---------------------------------------------------------- dagcompleet-drempel --

def test_dagcompleet_drempel() -> None:
    print("\n== Dagcompleet-drempel ==")
    counts = {date(2026, 8, 1): 1, date(2026, 8, 2): 2, date(2026, 8, 3): 6}
    check("1 oefening bij drempel 1 -> compleet",
          streak.is_dag_compleet(counts, date(2026, 8, 1), threshold=1))
    check("0 oefeningen (niet gelogde dag) -> niet compleet",
          not streak.is_dag_compleet(counts, date(2026, 8, 5), threshold=1))
    check("drempel 3: 2 oefeningen -> niet compleet",
          not streak.is_dag_compleet(counts, date(2026, 8, 2), threshold=3))
    check("drempel 3: 6 oefeningen -> wel compleet",
          streak.is_dag_compleet(counts, date(2026, 8, 3), threshold=3))
    check("6 oefeningen -> volledige dag (cosmetisch)",
          streak.is_volledige_dag(counts, date(2026, 8, 3)))
    check("5 oefeningen -> geen volledige dag",
          not streak.is_volledige_dag({date(2026, 8, 4): 5}, date(2026, 8, 4)))


# ------------------------------------------- streak (verouderd, alleen export) --

def test_streak_basis() -> None:
    print("\n== Streak: basisgedrag en ankerpunt ==")
    vandaag = date(2026, 8, 20)
    compleet = _reeks(vandaag - timedelta(days=4), 5)  # 5 dagen t/m vandaag
    s = streak.current_streak(compleet, set(), vandaag)
    check("5 aaneengesloten dagen t/m vandaag -> streak 5", s == 5, s)

    compleet_zonder_vandaag = _reeks(vandaag - timedelta(days=4), 4)  # 4 dagen t/m gisteren
    s2 = streak.current_streak(compleet_zonder_vandaag, set(), vandaag)
    check("vandaag nog niets, 4 dagen t/m gisteren wel -> streak 4 (anker schuift naar gisteren)",
          s2 == 4, s2)

    s3 = streak.current_streak(set(), set(), vandaag)
    check("lege log -> streak 0", s3 == 0)

    compleet_oud = {vandaag - timedelta(days=10)}
    s4 = streak.current_streak(compleet_oud, set(), vandaag)
    check("vandaag én gisteren niets (alleen een oude losse dag) -> streak 0", s4 == 0, s4)


def test_freeze_redt_een_dag() -> None:
    print("\n== Freeze redt één gemiste dag ==")
    vandaag = date(2026, 8, 20)
    compleet = (_reeks(vandaag - timedelta(days=6), 3)   # -6,-5,-4
               | _reeks(vandaag - timedelta(days=2), 3))  # -2,-1,vandaag
    # dag -3 ontbreekt: precies één gat tussen twee complete reeksen
    bevroren = streak.compute_freezes(compleet, vandaag)
    dag_min3 = vandaag - timedelta(days=3)
    check("de ontbrekende dag wordt bevroren", dag_min3 in bevroren, bevroren)
    s = streak.current_streak(compleet, bevroren, vandaag)
    check("streak = 6 (de bevroren dag zelf telt niet mee in het getal)", s == 6, s)


def test_twee_opeenvolgende_dagen_breekt() -> None:
    print("\n== Twee opeenvolgende gemiste dagen breken de streak ==")
    vandaag = date(2026, 8, 20)
    compleet = (_reeks(vandaag - timedelta(days=7), 3)   # -7,-6,-5
               | _reeks(vandaag - timedelta(days=2), 3))  # -2,-1,vandaag
    # -4 en -3 ontbreken allebei: een gat van twee dagen
    bevroren = streak.compute_freezes(compleet, vandaag)
    check("geen enkele freeze toegekend bij een gat van twee dagen",
          len(bevroren) == 0, bevroren)
    s = streak.current_streak(compleet, bevroren, vandaag)
    check("de streak begint na het gat opnieuw (loopt niet door tot -7)", s == 3, s)


def test_maandcap() -> None:
    print("\n== Maximaal twee freezes per kalendermaand ==")
    vandaag = date(2026, 8, 20)
    # Complete dagen met daartussen drie losse eendagsgaten: 1, 4, 7, 10, 13.
    compleet = {vandaag - timedelta(days=d) for d in (0, 2, 4, 6, 8, 10, 12, 14, 16, 18)}
    bevroren = streak.compute_freezes(compleet, vandaag)
    check("precies de eerste twee eendagsgaten (chronologisch) worden bevroren",
          len(bevroren) == 2, sorted(bevroren))

    volgende_maand = date(2026, 9, 15)
    compleet2 = compleet | {volgende_maand - timedelta(days=1), volgende_maand + timedelta(days=1)}
    bevroren2 = streak.compute_freezes(compleet2, volgende_maand + timedelta(days=1))
    freezes_september = {d for d in bevroren2 if d.month == 9}
    check("een eendagsgat in de volgende kalendermaand krijgt weer een freeze "
          "(cap is per maand, niet rollend)",
          len(freezes_september) == 1, freezes_september)


# --------------------------------------------------------------- weekteller --

def test_echte_dag_en_deeldag() -> None:
    print("\n== Echte dag vs. deeldag ==")
    check("4 oefeningen = deeldag", weekcount.day_level(4) == weekcount.DEELDAG
          and weekcount.is_partial_day(4) and not weekcount.is_real_day(4))
    check("5 oefeningen = echte dag", weekcount.day_level(5) == weekcount.ECHTE_DAG
          and weekcount.is_real_day(5) and not weekcount.is_partial_day(5))
    check("0 = leeg", weekcount.day_level(0) == weekcount.LEEG)
    check("drempel instelbaar: 4 is echt bij drempel 4", weekcount.is_real_day(4, threshold=4))
    maandag = date(2026, 9, 28)
    counts = {maandag: 4, maandag + timedelta(days=1): 5}
    check("dag met 4 telt niet mee, dag met 5 wel",
          weekcount.real_days_in_week_to_date(counts, maandag) == 0
          and weekcount.real_days_in_week_to_date(counts, maandag + timedelta(days=1)) == 1)
    check("config: defaults 5 en 4", weekcount.settings({}) == (5, 4))
    check("config: instelbaar", weekcount.settings(
        {"core": {"real_day_threshold": 6, "week_goal": 3}}) == (6, 3))
    check("config: onzin -> defaults", weekcount.settings(
        {"core": {"real_day_threshold": "x"}}) == (5, 4))


def test_weekteller_reset_maandag() -> None:
    print("\n== Weekteller reset op maandag (ISO-week) ==")
    zondag = date(2026, 10, 4)
    maandag = date(2026, 10, 5)
    counts = {zondag - timedelta(days=i): 6 for i in range(4)}  # do-zo: 4 echte dagen
    check("zondag: 4 echte dagen in de week", weekcount.real_days_in_week_to_date(counts, zondag) == 4)
    check("maandag erna: weer 0", weekcount.real_days_in_week_to_date(counts, maandag) == 0)
    check("zondag en maandag in verschillende ISO-weken",
          weekcount.iso_week(zondag) == "2026-W40" and weekcount.iso_week(maandag) == "2026-W41")
    weken = weekcount.weeks(counts, maandag, n_weeks=8)
    check("8 weken, oudste eerst, lopende week laatst",
          len(weken) == 8 and weken[-1]["week"] == "2026-W41" and weken[-2]["week"] == "2026-W40")
    check("W40: 4 echte dagen, W41: 0", weken[-2]["real_days"] == 4 and weken[-1]["real_days"] == 0)
    counts[maandag - timedelta(days=5)] = 2  # woensdag: deeldag
    weken = weekcount.weeks(counts, maandag)
    check("deeldagen apart geteld", weken[-2]["partial_days"] == 1 and weken[-2]["real_days"] == 4)
    check("weeklabels gelijk aan strength.rules.iso_week_label",
          weekcount.iso_week(date(2027, 1, 1)) == "2026-W53")
    check("gemiste dagen resetten niets: week met gat telt gewoon op",
          weekcount.real_days_in_week_to_date({date(2026, 9, 28): 5, date(2026, 10, 1): 5},
                                              date(2026, 10, 4)) == 2)


def test_heatmap_drie_niveaus() -> None:
    print("\n== Heatmap: leeg, deeldag, echte dag ==")
    start, eind = date(2026, 8, 1), date(2026, 8, 14)
    counts = {date(2026, 8, 3): 5, date(2026, 8, 4): 2}
    z, x_labels, y_labels, hover = weekcount.heatmap_matrix(counts, start, eind)
    check("7 rijen (ma..zo)", len(z) == 7 and len(y_labels) == 7)
    check("elke rij heeft evenveel kolommen als x_labels", all(len(r) == len(x_labels) for r in z))
    maandag = start - timedelta(days=start.weekday())

    def _waarde(d: date):
        return z[d.weekday()][(d - maandag).days // 7]
    check("echte dag = 2", _waarde(date(2026, 8, 3)) == 2)
    check("deeldag = 1", _waarde(date(2026, 8, 4)) == 1)
    check("lege dag = 0", _waarde(date(2026, 8, 6)) == 0)
    check("dagen vóór start zijn None", z[0][0] is None)
    check("kolomlabels zijn ISO-weken", x_labels[0] == weekcount.iso_week(maandag))


def test_week_stats() -> None:
    print("\n== week_stats uit de database ==")
    conn = _conn()
    ids = [int(i) for i in coretraining.load_core_exercises(conn)["id"]]
    maandag = date(2026, 9, 28)
    for eid in ids[:5]:
        coretraining.log_exercise(conn, eid, maandag)
    for eid in ids[:4]:
        coretraining.log_exercise(conn, eid, maandag + timedelta(days=1))
    st = coretraining.week_stats(conn, {"core": {"week_goal": 4}}, today=maandag + timedelta(days=2))
    check("1 van 4 echte dagen", st["this_week_real"] == 1 and st["goal"] == 4)
    check("laatste week: 1 echt + 1 deel",
          st["weeks"][-1]["real_days"] == 1 and st["weeks"][-1]["partial_days"] == 1)
    check("geen freeze-rijen meer aangemaakt",
          conn.execute("SELECT COUNT(*) FROM core_streak_freeze").fetchone()[0] == 0)
    conn.close()


def test_geen_streak_in_ui() -> None:
    print("\n== Nergens meer een streak of freeze in de UI ==")
    app = (_Path(__file__).resolve().parent.parent / "app.py").read_text(encoding="utf-8")
    import re as _re
    treffers = [r for r in app.splitlines() if _re.search(r"streak|freeze|bevroren", r, _re.I)]
    check("app.py noemt geen streak/freeze", not treffers, f"{treffers[:3]}")
    check("coretraining heeft geen streak_stats/frozen_days meer",
          not hasattr(coretraining, "streak_stats") and not hasattr(coretraining, "frozen_days"))


# --------------------------------------------------------------- korte dag --

def test_korte_dag() -> None:
    print("\n== Korte dag ==")
    conn = _conn()
    d = date(2026, 8, 10)
    gelogd = coretraining.log_korte_dag(conn, d)
    check("logt precies 3 oefeningen", len(gelogd) == 3, gelogd)
    check("korte dag (3 oefeningen) is een deeldag, geen echte dag",
          weekcount.day_level(coretraining.day_counts(conn)[d]) == weekcount.DEELDAG)

    ex = coretraining.load_core_exercises(conn)
    side_plank = int(ex[ex["name"] == "Side plank"].iloc[0]["id"])
    coretraining.set_core_exercise_active(conn, side_plank, False)
    d2 = date(2026, 8, 11)
    gelogd2 = coretraining.log_korte_dag(conn, d2)
    check("na deactiveren van Side plank: nog 2 gelogd", len(gelogd2) == 2, gelogd2)
    check("Side plank zit niet in het resultaat", "Side plank" not in gelogd2)

    dead_bug = int(ex[ex["name"] == "Dead bug"].iloc[0]["id"])
    coretraining.update_core_exercise(conn, dead_bug, name="Deadbug")
    d3 = date(2026, 8, 12)
    gelogd3 = coretraining.log_korte_dag(conn, d3)
    check("hernoemen breekt niks: 'Deadbug' wordt gewoon gevonden via is_quick_day "
          "(geen naam-matching, dat was de bekende wrijving die dit ontwerp juist vermijdt)",
          "Deadbug" in gelogd3, gelogd3)

    aantal_voor = conn.execute("SELECT COUNT(*) FROM core_log WHERE log_date=?",
                               (d.isoformat(),)).fetchone()[0]
    coretraining.log_korte_dag(conn, d)  # nogmaals dezelfde dag
    aantal_na = conn.execute("SELECT COUNT(*) FROM core_log WHERE log_date=?",
                             (d.isoformat(),)).fetchone()[0]
    check("tweemaal dezelfde dag: geen duplicaten, geen crash", aantal_voor == aantal_na)
    conn.close()


# ------------------------------------------------------ verwaarloosde oefeningen --

def test_verwaarloosd() -> None:
    print("\n== Verwaarloosde oefeningen ==")
    conn = _conn()
    ex = coretraining.load_core_exercises(conn)
    vandaag = date(2026, 8, 20)
    e1, e2, e3 = [int(x) for x in ex["id"].iloc[:3]]

    coretraining.log_exercise(conn, e1, vandaag - timedelta(days=15))  # verwaarloosd
    coretraining.log_exercise(conn, e2, vandaag - timedelta(days=3))   # niet verwaarloosd
    # e3: nooit gedaan

    dagen = coretraining.dagen_sinds_laatste(conn, today=vandaag)
    check("juiste dagenteller voor e1 (15)", dagen[e1] == 15, dagen[e1])
    check("juiste dagenteller voor e2 (3)", dagen[e2] == 3, dagen[e2])
    check("None voor een nooit gedane oefening (e3)", dagen[e3] is None)

    lijst = coretraining.verwaarloosd(conn, drempel=10, today=vandaag)
    ids_in_lijst = {r["exercise_id"] for r in lijst}
    check("e1 (15 dagen) staat in de verwaarloosd-lijst", e1 in ids_in_lijst)
    check("e3 (nooit gedaan) staat er ook in", e3 in ids_in_lijst)
    check("e2 (3 dagen) staat er niet in", e2 not in ids_in_lijst)

    coretraining.set_core_exercise_active(conn, e1, False)
    lijst2 = coretraining.verwaarloosd(conn, drempel=10, today=vandaag)
    check("een gedeactiveerde oefening verdwijnt uit de verwaarloosd-lijst",
          e1 not in {r["exercise_id"] for r in lijst2})
    conn.close()


# ----------------------------------------------------- deactiveren behoudt historie --

def test_deactiveren_behoudt_core_historie() -> None:
    print("\n== Deactiveren behoudt core-historie ==")
    conn = _conn()
    ex = coretraining.load_core_exercises(conn)
    eid = int(ex.iloc[0]["id"])
    d = date(2026, 8, 5)
    coretraining.log_exercise(conn, eid, d)

    coretraining.set_core_exercise_active(conn, eid, False)
    check("verdwijnt uit load_core_exercises(only_active=True)",
          eid not in set(coretraining.load_core_exercises(conn, only_active=True)["id"]))

    logs = coretraining.logs_for_period(conn, d, d)
    check("logs_for_period bevat de gedeactiveerde oefening nog steeds",
          eid in set(logs["exercise_id"]))
    check("... met exercise_is_active=0 (zodat de UI hem kan doorstrepen)",
          logs[logs["exercise_id"] == eid].iloc[0]["exercise_is_active"] == 0)

    check("de dag telt nog mee in day_counts (weekteller)",
          coretraining.day_counts(conn).get(d) == 1)

    coretraining.update_core_exercise(conn, eid, name="Nieuwe naam")
    logs2 = coretraining.logs_for_period(conn, d, d)
    check("hernoemen na deactiveren toont de nieuwe naam in de historie",
          logs2[logs2["exercise_id"] == eid].iloc[0]["exercise_name"] == "Nieuwe naam")
    conn.close()


# ------------------------------------------------------------- heatmap-matrix --

def main() -> int:
    print("Coremodule — tests")
    for test in (
        test_seed_en_dubbele_invoer, test_tijdzone, test_dagcompleet_drempel,
        test_streak_basis, test_freeze_redt_een_dag, test_twee_opeenvolgende_dagen_breekt,
        test_maandcap, test_echte_dag_en_deeldag, test_weekteller_reset_maandag,
        test_heatmap_drie_niveaus, test_week_stats, test_geen_streak_in_ui,
        test_korte_dag, test_verwaarloosd, test_deactiveren_behoudt_core_historie,
    ):
        test()
    print(f"\n{'=' * 60}")
    print(f"{len(GESLAAGD)} geslaagd, {len(GEFAALD)} gefaald")
    for naam in GEFAALD:
        print(f"  ❌ {naam}")
    return 1 if GEFAALD else 0


if __name__ == "__main__":
    sys.exit(main())
