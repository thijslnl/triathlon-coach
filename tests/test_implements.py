"""Testscript voor implements, belasting, doel-snapshots, metingen en de migratie.

Gebruik:  python tests/test_implements.py

Draait op tijdelijke databases; raakt de echte data niet aan.
"""

import sys
from pathlib import Path as _Path
sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))


import tempfile
from datetime import date
from pathlib import Path

import pandas as pd

from tricoach import body
from tricoach.strength import catalog, migrate_implements, rules, store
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
    tmp = Path(tempfile.mkdtemp(prefix="tricoach_impl_test_"))
    return connect(tmp / "test.db")


def _impl_id(conn, naam: str) -> int:
    df = catalog.load_implements(conn)
    return int(df[df["name"] == naam].iloc[0]["id"])


def _ex_id(conn, naam: str) -> int:
    df = catalog.load_exercises(conn)
    return int(df[df["name"] == naam].iloc[0]["id"])


def _workout(conn, template_code: str = "A", started_at: str | None = None) -> int:
    tpl = catalog.load_templates(conn)
    tid = int(tpl[tpl["code"] == template_code].iloc[0]["id"])
    wid = store.start_workout(conn, tid, 1)
    if started_at:
        conn.execute("UPDATE strength_workout SET started_at = ? WHERE id = ?", (started_at, wid))
        conn.commit()
    return wid


# ------------------------------------------------------------------ belasting --

def test_total_load_alle_implements() -> None:
    print("\n== total_load_kg voor alle vijf implements ==")
    conn = _conn()
    wid = _workout(conn)
    ex = _ex_id(conn, "Deadlift")
    gevallen = [  # (implement, schijven per stuk, verwacht totaal)
        ("Geen (lichaamsgewicht)", 0, 0.0),
        ("Lange halterstang", 5, 25.0),
        ("SZ-curlstang", 0, 10.0),
        ("Dumbbell (1 handvat)", 12.5, 14.5),
        ("Dumbbells (2 handvatten)", 7.5, 19.0),
    ]
    for i, (naam, platen, verwacht) in enumerate(gevallen, start=1):
        sid = store.log_set(conn, wid, ex, i, reps=5,
                            implement_id=_impl_id(conn, naam), plates_kg=platen)
        rij = conn.execute("SELECT total_load_kg, implement_weight_snapshot_kg, "
                           "implement_name_snapshot, weight_kg FROM strength_set WHERE id = ?",
                           (sid,)).fetchone()
        check(f"{naam} + {platen:g} = {verwacht:g} kg", rij[0] == verwacht, f"kreeg {rij[0]}")
        check(f"{naam}: naamsnapshot", rij[2] == naam)
    rij = conn.execute("SELECT implement_weight_snapshot_kg FROM strength_set "
                       "WHERE implement_name_snapshot = 'Dumbbells (2 handvatten)'").fetchone()
    check("2 dumbbells: leeggewicht-snapshot = 2 × 2 = 4 kg", rij[0] == 4.0, f"{rij[0]}")
    check("pure rekenregel: 2 × (2,5 + 7,5) = 20", rules.total_load(2.5, 2, 7.5) == 20.0)
    geen = conn.execute("SELECT weight_kg FROM strength_set WHERE set_number = 1").fetchone()[0]
    check("0 kg: weight_kg blijft leeg (oude CSV-betekenis)", geen is None)


def test_deactiveren_implement() -> None:
    print("\n== Gedeactiveerd implement ==")
    conn = _conn()
    wid = _workout(conn)
    sz = _impl_id(conn, "SZ-curlstang")
    store.log_set(conn, wid, _ex_id(conn, "Zercher squat"), 1, reps=10,
                  implement_id=sz, plates_kg=2.5)
    catalog.set_implement_active(conn, sz, False)
    actief = catalog.load_implements(conn, only_active=True)
    check("verdwijnt uit de keuzelijst", sz not in set(actief["id"]))
    sets = store.load_sets(conn, workout_id=wid)
    r = sets.iloc[0]
    check("oude set toont nog naam en totaal",
          r["implement_name_snapshot"] == "SZ-curlstang" and r["total_load_kg"] == 12.5,
          f"{r['implement_name_snapshot']}, {r['total_load_kg']}")


def test_snapshot_bij_gewichtswijziging() -> None:
    print("\n== Gewicht van implement wijzigen raakt oude sets niet ==")
    conn = _conn()
    wid = _workout(conn)
    lang = _impl_id(conn, "Lange halterstang")
    sid = store.log_set(conn, wid, _ex_id(conn, "Deadlift"), 1, reps=8,
                        implement_id=lang, plates_kg=10)
    catalog.update_implement(conn, lang, unit_weight_kg=15.0)
    rij = conn.execute("SELECT total_load_kg, implement_weight_snapshot_kg FROM strength_set "
                       "WHERE id = ?", (sid,)).fetchone()
    check("total_load_kg blijft 30", rij[0] == 30.0, f"{rij[0]}")
    check("leeggewicht-snapshot blijft 20", rij[1] == 20.0, f"{rij[1]}")
    sid2 = store.log_set(conn, wid, _ex_id(conn, "Deadlift"), 2, reps=8,
                         implement_id=lang, plates_kg=10)
    nieuw = conn.execute("SELECT total_load_kg FROM strength_set WHERE id = ?", (sid2,)).fetchone()[0]
    check("nieuwe set gebruikt het nieuwe gewicht (25)", nieuw == 25.0, f"{nieuw}")


def test_opwarmsets_niet_mee() -> None:
    print("\n== Opwarmsets tellen niet mee (op total_load_kg) ==")
    conn = _conn()
    wid = _workout(conn)
    ex = _ex_id(conn, "Deadlift")
    lang = _impl_id(conn, "Lange halterstang")
    store.log_set(conn, wid, ex, 1, reps=10, implement_id=lang, plates_kg=40, is_warmup=True)
    store.log_set(conn, wid, ex, 2, reps=8, implement_id=lang, plates_kg=10)
    store.complete_workout(conn, wid)
    sets = store.load_sets(conn, workout_id=wid)
    check("volume alleen werkset: 8 × 30 = 240", rules.workout_volume(sets) == 240.0,
          f"{rules.workout_volume(sets)}")
    e1rm = rules.workout_1rm(sets)
    check("e1RM uit werkset (30 × (1 + 8/30))", abs(e1rm - 30 * (1 + 8 / 30)) < 1e-9, f"{e1rm}")
    reeks = rules.progression_series(sets, store.load_workouts(conn), "weight")
    pr = rules.personal_records(reeks, "weight")
    check("PR e1RM negeert de zware opwarmset", abs(pr["e1rm"]["waarde"] - e1rm) < 1e-9)
    week = store.weekly_strength_volume(conn)
    check("weekvolume negeert opwarmset", float(week["volume_kg"].iloc[0]) == 240.0,
          f"{week['volume_kg'].tolist()}")


def test_oude_exportkolommen() -> None:
    print("\n== Oude CSV-kolommen blijven gelijk ==")
    conn = _conn()
    wid = _workout(conn)
    store.log_set(conn, wid, _ex_id(conn, "Deadlift"), 1, reps=8,
                  implement_id=_impl_id(conn, "Lange halterstang"), plates_kg=5)
    sets = store.load_sets(conn)
    oud = ["set_number", "is_warmup", "reps", "weight_kg", "seconds", "meters", "side",
           "rpe", "exercise_name"]
    check("alle oude kolommen aanwezig", all(k in sets for k in oud))
    check("weight_kg = totaal (25)", sets.iloc[0]["weight_kg"] == 25.0)
    nieuw = ["implement_name_snapshot", "implement_weight_snapshot_kg", "plates_kg",
             "total_load_kg", "target_sets_snapshot", "target_reps_snapshot"]
    check("nieuwe kolommen aanwezig", all(k in sets for k in nieuw))


# --------------------------------------------------------------- doelsnapshot --

def test_doel_uit_snapshot() -> None:
    print("\n== n_sets_target en target_reps uit de snapshot ==")
    from tricoach import export
    conn = _conn()
    wid = _workout(conn, "A")
    ex = _ex_id(conn, "Deadlift")
    tpl_a = catalog.load_templates(conn)
    items = catalog.load_template_items(conn, int(tpl_a[tpl_a["code"] == "A"].iloc[0]["id"]))
    dl_item = int(items[items["exercise_name"] == "Deadlift"].iloc[0]["id"])
    # Sjabloon NA het starten aanpassen: de sessie moet het oude doel houden.
    catalog.update_template_item(conn, dl_item, target_sets_p1=9, target_reps_p1="99")
    store.log_set(conn, wid, ex, 1, reps=8,
                  implement_id=_impl_id(conn, "Lange halterstang"), plates_kg=5)
    rij = conn.execute("SELECT target_sets_snapshot, target_reps_snapshot FROM strength_set "
                       "WHERE workout_id = ?", (wid,)).fetchone()
    check("set-snapshot = 3×8 (niet 9×99)", rij == (3, "8"), f"{rij}")
    store.complete_workout(conn, wid)
    _, sessies = export.strength_frames(conn)
    # Seed A: 3+3+3+3+3+3 = 18 doelsets.
    check("n_sets_target = 18 uit de snapshot", int(sessies.iloc[0]["n_sets_target"]) == 18,
          f"{sessies.iloc[0]['n_sets_target']}")


# ------------------------------------------------------------------ metingen --

def test_lichaamsgewicht_bij_sessie() -> None:
    print("\n== bodyweight_kg: meest recente meting tot 7 dagen oud ==")
    conn = _conn()
    body.save_measurement(conn, date(2026, 9, 13), {"weight_kg": 80.5})
    body.save_measurement(conn, date(2026, 9, 20), {"weight_kg": 81.0})
    body.save_measurement(conn, date(2026, 9, 22), {"waist_cm": 98.0})  # geen gewicht
    m = body.load_measurements(conn)
    check("zelfde dag telt", body.bodyweight_on(m, date(2026, 9, 20)) == 81.0)
    check("meest recente binnen 7 dagen", body.bodyweight_on(m, date(2026, 9, 24)) == 81.0)
    check("precies 7 dagen oud telt nog", body.bodyweight_on(m, date(2026, 9, 27)) == 81.0)
    check("8 dagen oud → leeg", body.bodyweight_on(m, date(2026, 9, 28)) is None)
    check("meting ná de sessie telt niet", body.bodyweight_on(m, date(2026, 9, 12)) is None)


def test_tweede_meting_zelfde_dag() -> None:
    print("\n== Tweede meting op dezelfde dag ==")
    conn = _conn()
    d = date(2026, 9, 28)
    body.save_measurement(conn, d, {"weight_kg": 82.5, "fat_pct": 20.0})
    check("alleen buikomtrek toevoegen: geen conflict",
          body.measurement_conflicts(conn, d, {"waist_cm": 85.0}) == {})
    body.save_measurement(conn, d, {"waist_cm": 85.0, "weight_kg": None})
    rij = body.get_measurement(conn, d)
    check("samengevoegd, weegschaalwaarden niet gewist",
          rij["weight_kg"] == 82.5 and rij["fat_pct"] == 20.0 and rij["waist_cm"] == 85.0, f"{rij}")
    conflict = body.measurement_conflicts(conn, d, {"weight_kg": 81.9})
    check("ander gewicht → conflict (bevestiging nodig)",
          conflict == {"weight_kg": (82.5, 81.9)}, f"{conflict}")
    check("zelfde waarde → geen conflict",
          body.measurement_conflicts(conn, d, {"weight_kg": 82.5}) == {})


# ------------------------------------------------------------------- migratie --

def test_migratie() -> None:
    print("\n== Migratie bestaande sets ==")
    conn = _conn()
    dl, bss = _ex_id(conn, "Deadlift"), _ex_id(conn, "Bulgarian split squat")
    zs, sc = _ex_id(conn, "Zercher squat"), _ex_id(conn, "Suitcase carry")
    ht = _ex_id(conn, "Barbell hip thrust")
    # Oude sets: zoals ze vóór de implements werden gelogd (alleen weight_kg).
    w1 = _workout(conn, "A", "2026-01-05T10:00:00")
    conn.execute("UPDATE strength_workout SET targets_snapshot = NULL WHERE id = ?", (w1,))
    for nr, (ex, gew, wu) in enumerate([(dl, None, 1), (dl, 5.0, 0), (dl, 5.0, 0),
                                        (bss, None, 0), (zs, None, 0)], start=1):
        conn.execute("INSERT INTO strength_set (workout_id, exercise_id, exercise_name_snapshot, "
                     "set_number, reps, weight_kg, is_warmup) VALUES (?,?,?,?,10,?,?)",
                     (w1, ex, catalog.get_exercise(conn, ex)["name"], nr, gew, wu))
    w3 = _workout(conn, "B", "2026-01-08T20:00:00")
    for nr, (ex, gew, m) in enumerate([(ht, 20.0, None), (sc, None, 44.0)], start=1):
        conn.execute("INSERT INTO strength_set (workout_id, exercise_id, exercise_name_snapshot, "
                     "set_number, weight_kg, meters) VALUES (?,?,?,?,?,?)",
                     (w3, ex, catalog.get_exercise(conn, ex)["name"], nr, gew, m))
    conn.commit()

    migrate_implements.OVERRIDES.update({
        ("2026-01-05", "Deadlift"): ("Lange halterstang", migrate_implements.LOGGED),
        ("2026-01-05", "Bulgarian split squat"): (catalog.GEEN_IMPLEMENT, 0.0),
        ("2026-01-05", "Zercher squat"): ("SZ-curlstang", 0.0),
        ("2026-01-08", "Suitcase carry"): ("Dumbbell (1 handvat)", 10.0),
    })
    migrate_implements.migrate(conn)
    s = store.load_sets(conn).set_index(["workout_id", "set_number"])
    check("deadlift 05-01 werkset → 25 kg totaal", s.loc[(w1, 2), "total_load_kg"] == 25.0,
          f"{s.loc[(w1, 2), 'total_load_kg']}")
    check("deadlift 05-01: stang + 5 schijven",
          s.loc[(w1, 2), "implement_name_snapshot"] == "Lange halterstang"
          and s.loc[(w1, 2), "plates_kg"] == 5.0)
    check("deadlift-opwarmset 05-01 → lege stang 20 kg", s.loc[(w1, 1), "total_load_kg"] == 20.0)
    check("BSS 05-01 → zonder gewicht", s.loc[(w1, 4), "total_load_kg"] == 0.0
          and s.loc[(w1, 4), "implement_name_snapshot"] == catalog.GEEN_IMPLEMENT)
    check("Zercher → SZ-curlstang 10 kg", s.loc[(w1, 5), "total_load_kg"] == 10.0)
    check("hip thrust 08-01 → lege stang 20 kg, 0 schijven",
          s.loc[(w3, 1), "total_load_kg"] == 20.0 and s.loc[(w3, 1), "plates_kg"] == 0.0)
    check("suitcase carry → 2 + 10 = 12 kg", s.loc[(w3, 2), "total_load_kg"] == 12.0)
    check("doel-snapshot gereconstrueerd (3×8)",
          (s.loc[(w1, 2), "target_sets_snapshot"], s.loc[(w1, 2), "target_reps_snapshot"]) == (3, "8"))
    check("weight_kg = totaal voor de oude CSV", s.loc[(w1, 2), "weight_kg"] == 25.0)
    check("idempotent: tweede keer niets te doen", migrate_implements.migrate(conn) == [])


def main() -> int:
    print("Implements, metingen & migratie — tests")
    for test in (
        test_total_load_alle_implements, test_deactiveren_implement,
        test_snapshot_bij_gewichtswijziging, test_opwarmsets_niet_mee,
        test_oude_exportkolommen, test_doel_uit_snapshot,
        test_lichaamsgewicht_bij_sessie, test_tweede_meting_zelfde_dag, test_migratie,
    ):
        test()
    print(f"\n{'=' * 60}")
    print(f"{len(GESLAAGD)} geslaagd, {len(GEFAALD)} gefaald")
    for naam in GEFAALD:
        print(f"  ❌ {naam}")
    return 1 if GEFAALD else 0


if __name__ == "__main__":
    sys.exit(main())
