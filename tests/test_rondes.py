"""Testscript voor rondes per kant, track_1rm en afgebroken sessies.

Gebruik:  python tests/test_rondes.py

Draait op tijdelijke databases; raakt de echte data niet aan.
"""

import sys
from pathlib import Path as _Path
sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))


import io
import json
import tempfile
import zipfile
from pathlib import Path

import pandas as pd

from tricoach import export
from tricoach.strength import catalog, rules, store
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
    return connect(Path(tempfile.mkdtemp(prefix="tricoach_rondes_test_")) / "test.db")


def _ex(conn, naam: str) -> int:
    df = catalog.load_exercises(conn)
    return int(df[df["name"] == naam].iloc[0]["id"])


def _impl(conn, naam: str) -> int:
    df = catalog.load_implements(conn)
    return int(df[df["name"] == naam].iloc[0]["id"])


def _tpl(conn, code: str) -> int:
    df = catalog.load_templates(conn)
    return int(df[df["code"] == code].iloc[0]["id"])


def _log(conn, wid, ex, zijden, reps=10, warmup=False, **kw):
    """Log sets met doorlopend set_number, zoals de UI dat doet."""
    start = conn.execute("SELECT COALESCE(MAX(set_number), 0) FROM strength_set "
                         "WHERE workout_id = ? AND exercise_id = ?", (wid, ex)).fetchone()[0]
    for i, kant in enumerate(zijden, start=start + 1):
        store.log_set(conn, wid, ex, i, reps=reps, side=kant, is_warmup=warmup, **kw)


def _workout_4(conn) -> int:
    """Nabouw van workout 4 (28-09-2026): 6 oefeningen × 3 rondes."""
    wid = store.start_workout(conn, _tpl(conn, "A"), 1)
    lang, db2 = _impl(conn, "Lange halterstang"), _impl(conn, "Dumbbells (2 handvatten)")
    _log(conn, wid, _ex(conn, "Deadlift"), ["both"] * 2, reps=8, warmup=True,
         implement_id=lang, plates_kg=0)
    _log(conn, wid, _ex(conn, "Deadlift"), ["both"] * 3, reps=8, implement_id=lang, plates_kg=10)
    _log(conn, wid, _ex(conn, "Bulgarian split squat"), ["left", "right"] * 3,
         implement_id=db2, plates_kg=2.5)
    _log(conn, wid, _ex(conn, "Zercher squat"), ["both"] * 3)
    _log(conn, wid, _ex(conn, "Kuitheffen gestrekt been"), ["left", "right"] * 3, reps=12)
    _log(conn, wid, _ex(conn, "Kuitheffen gebogen knie (soleus)"), ["right", "left"] * 3, reps=15)
    _log(conn, wid, _ex(conn, "Pull-ups"), ["both"] * 3, reps=5)
    store.complete_workout(conn, wid)
    return wid


def test_workout_4() -> None:
    print("\n== Workout 4: n_sets_done = 18 ==")
    conn = _conn()
    wid = _workout_4(conn)
    sets = store.load_sets(conn, workout_id=wid)
    check("27 werkrijen, maar 18 rondes", len(rules.working_sets(sets)) == 27
          and rules.rounds_done(sets) == 18, f"{rules.rounds_done(sets)}")
    _, sessies = export.strength_frames(conn)
    check("export: n_sets_done = 18", int(sessies.iloc[0]["n_sets_done"]) == 18,
          f"{sessies.iloc[0]['n_sets_done']}")
    check("export: n_sets_target = 18", int(sessies.iloc[0]["n_sets_target"]) == 18)
    check("export: n_rounds_incomplete = 0 (alleen complete rondes)",
          int(sessies.iloc[0]["n_rounds_incomplete"]) == 0)
    bss = sets[sets["exercise_name"] == "Bulgarian split squat"]
    check("links en rechts delen hun ronde",
          list(bss["round"]) == [1, 1, 2, 2, 3, 3], f"{list(bss['round'])}")


def test_ongelijke_kanten() -> None:
    print("\n== 3 rondes links, 2 rechts ==")
    conn = _conn()
    wid = store.start_workout(conn, _tpl(conn, "A"), 1)
    ex = _ex(conn, "Bulgarian split squat")
    _log(conn, wid, ex, ["left", "right", "left", "right", "left"])
    sets = store.load_sets(conn, workout_id=wid)
    check("2 complete rondes, 1 onvolledig (een ronde met één kant telt niet)",
          rules.rounds_done(sets) == 2 and rules.rounds_incomplete(sets) == 1,
          f"{rules.rounds_done(sets)}/{rules.rounds_incomplete(sets)}")
    check("rondes 1,1,2,2,3", list(sets["round"]) == [1, 1, 2, 2, 3], f"{list(sets['round'])}")
    # Een set verwijderen hernummert: de laatste linker wordt ronde 2 niet dubbel.
    tweede_links = int(sets[(sets["side"] == "left")].iloc[1]["id"])
    store.delete_set(conn, tweede_links)
    sets = store.load_sets(conn, workout_id=wid)
    check("na verwijderen hernummerd (1,1,2,2)", list(sets["round"]) == [1, 1, 2, 2],
          f"{list(sets['round'])}")


def test_opwarmsets_en_rondes() -> None:
    print("\n== Opwarmsets beïnvloeden de rondes van werksets niet ==")
    conn = _conn()
    wid = store.start_workout(conn, _tpl(conn, "A"), 1)
    ex = _ex(conn, "Bulgarian split squat")
    _log(conn, wid, ex, ["left", "right"], warmup=True)
    _log(conn, wid, ex, ["left", "right", "left", "right"])
    _log(conn, wid, ex, ["left"], warmup=True)  # opwarmset tussendoor
    sets = store.load_sets(conn, workout_id=wid)
    werk = sets[sets["is_warmup"] == 0]
    check("werksets: rondes 1,1,2,2", list(werk["round"]) == [1, 1, 2, 2], f"{list(werk['round'])}")
    check("opwarmsets eigen nummering (1,1,2)",
          list(sets[sets["is_warmup"] == 1]["round"]) == [1, 1, 2])
    check("rounds_done = 2", rules.rounds_done(sets) == 2)
    # Een werkset achteraf als opwarmset markeren hernummert ook.
    store.update_set(conn, int(werk.iloc[0]["id"]), is_warmup=1)
    sets = store.load_sets(conn, workout_id=wid)
    check("na markeren als opwarm: 1 complete ronde + 1 onvolledige (rechts)",
          rules.rounds_done(sets) == 1 and rules.rounds_incomplete(sets) == 1
          and list(sets[sets["is_warmup"] == 0]["round"]) == [1, 1, 2])


def test_track_1rm() -> None:
    print("\n== est_1rm_kg alleen bij track_1rm ==")
    conn = _conn()
    _workout_4(conn)
    sets, _ = export.strength_frames(conn)
    werk = sets[sets["is_warmup"] == 0]
    check("leeg voor Bulgarian split squat",
          werk[werk["exercise_name_snapshot"] == "Bulgarian split squat"]["est_1rm_kg"].isna().all())
    check("gevuld voor deadlift",
          werk[werk["exercise_name_snapshot"] == "Deadlift"]["est_1rm_kg"].notna().all())
    check("seed: 4 oefeningen met track_1rm",
          set(catalog.load_exercises(conn).query("track_1rm == 1")["name"]) == catalog.TRACK_1RM_SEED)

    # Omzetten (zoals het beheerscherm doet) werkt direct door.
    bss = _ex(conn, "Bulgarian split squat")
    catalog.update_exercise(conn, bss, track_1rm=1)
    sets2, _ = export.strength_frames(conn)
    check("export: na aanzetten gevuld voor BSS",
          sets2[(sets2["exercise_name_snapshot"] == "Bulgarian split squat")
                & (sets2["is_warmup"] == 0)]["est_1rm_kg"].notna().all())
    _, data = export.build_export_zip(conn, {})
    meta = json.loads(zipfile.ZipFile(io.BytesIO(data)).read("meta.json"))
    check("meta: BSS genoemd in de est_1rm-conventie",
          "Bulgarian split squat" in meta["conventions"]["est_1rm_kg"])
    check("meta: schema_version 3 en round-definitie",
          meta["schema_version"] == 3 and "round" in meta["conventions"]
          and "n_rounds_incomplete" in meta["conventions"])

    # Grafiek: de app kiest de hoofdmaat met exercise.track_1rm.
    def hoofdmaat(naam):
        ex = catalog.get_exercise(conn, _ex(conn, naam))
        werk = rules.working_sets(store.load_sets(conn, exercise_id=ex["id"]))
        heeft = bool(rules.set_load(werk).fillna(0).gt(0).any())
        return rules.progress_metrics(ex["load_type"], bool(ex["track_1rm"]), heeft)[0]
    check("grafiek BSS na aanzetten: e1rm", hoofdmaat("Bulgarian split squat") == "e1rm")
    catalog.update_exercise(conn, bss, track_1rm=0)
    check("grafiek BSS na uitzetten: zwaarste set op doelreps",
          hoofdmaat("Bulgarian split squat") == "best_load_kg")
    check("grafiek deadlift: e1rm", hoofdmaat("Deadlift") == "e1rm")
    check("grafiek pull-ups: totaal reps", hoofdmaat("Pull-ups") == "total_reps")
    check("grafiek kuitheffen zonder gewicht: totaal reps",
          hoofdmaat("Kuitheffen gestrekt been") == "total_reps")
    check("carry/plank: totale afstand/tijd",
          rules.progress_metrics("distance", False, True) == ["total_meters"]
          and rules.progress_metrics("time", False, False) == ["total_seconds"])

    reeks = rules.progression_series(store.load_sets(conn, exercise_id=bss),
                                     store.load_workouts(conn), "weight")
    check("BSS: zwaarste set op doelreps = 2 × (2 + 2,5) = 9 kg",
          reeks["best_load_kg"].dropna().tolist() == [9.0], f"{reeks['best_load_kg'].tolist()}")
    pr = rules.personal_records(reeks, "weight", ["best_load_kg", "volume_kg"])
    check("PR zonder e1rm voor BSS", "e1rm" not in pr and pr["best_load_kg"]["waarde"] == 9.0)


def test_afgebroken_sessie_rotatie() -> None:
    print("\n== Afgebroken sessie beïnvloedt de rotatie niet ==")
    conn = _conn()
    a, b = _tpl(conn, "A"), _tpl(conn, "B")
    w1 = store.start_workout(conn, a, 1)
    store.complete_workout(conn, w1)
    check("na voltooide A: B aan de beurt", store.next_template(conn)["id"] == b)
    w2 = store.start_workout(conn, b, 1)  # afgebroken, zoals workout 2
    store.soft_delete_workout(conn, w2)
    check("soft-deleted B: nog steeds B aan de beurt", store.next_template(conn)["id"] == b)
    check("geen open sessie meer", store.open_workout(conn) is None)
    w3 = store.start_workout(conn, b, 1)  # gestart maar (nog) niet afgerond
    check("open, niet-voltooide B telt niet: B blijft aan de beurt",
          store.next_template(conn)["id"] == b)
    store.soft_delete_workout(conn, w3)
    workouts = store.load_workouts(conn)
    check("afgebroken sessies niet in load_workouts (export/deload)",
          set(workouts["id"]) == {w1})
    check("deload-teller ziet alleen voltooide sessies",
          workouts["completed_at"].notna().sum() == 1)
    sets, sessies = export.strength_frames(conn)
    check("niet in de export", set(sessies["workout_id"]) == {w1})


# ----------------------------------------------- automatisch wisselen van kant --


def test_automatisch_wisselen() -> None:
    print("\n== Per kant: na de eerste kant de andere, volgorde gelijk in alle rondes ==")
    conn = _conn()
    wid = store.start_workout(conn, _tpl(conn, "A"), 1)
    ex = _ex(conn, "Bulgarian split squat")

    def beurt():
        werk = rules.working_sets(store.load_sets(conn, workout_id=wid, exercise_id=ex))
        return rules.next_side(werk)

    check("eerste set: geen voorstel, je kiest zelf", beurt() is None)
    gekozen, gelogd = "right", []
    kant = gekozen
    for _ in range(6):  # 3 rondes, steeds de kant loggen die de app voorstelt
        _log(conn, wid, ex, [kant])
        gelogd.append(kant)
        kant = beurt()
    check("R-L, R-L, R-L bij start rechts", gelogd == ["right", "left"] * 3, f"{gelogd}")

    conn2 = _conn()
    wid2 = store.start_workout(conn2, _tpl(conn2, "A"), 1)
    ex2 = _ex(conn2, "Bulgarian split squat")
    _log(conn2, wid2, ex2, ["left"])
    werk = rules.working_sets(store.load_sets(conn2, workout_id=wid2, exercise_id=ex2))
    check("start links: daarna rechts", rules.next_side(werk) == "right")
    _log(conn2, wid2, ex2, ["right"])
    werk = rules.working_sets(store.load_sets(conn2, workout_id=wid2, exercise_id=ex2))
    check("ronde 2 begint weer links", rules.next_side(werk) == "left")
    check("stand na ronde 1", rules.round_status_text(werk, 3)
          == "Ronde 1 van 3 compleet — ronde 2 begint links",
          rules.round_status_text(werk, 3))


def test_niet_door_na_eerste_kant_laatste_ronde() -> None:
    print("\n== Na de eerste kant van de laatste ronde gaat de app niet door ==")
    conn = _conn()
    wid = store.start_workout(conn, _tpl(conn, "A"), 1)
    ex = _ex(conn, "Bulgarian split squat")
    _log(conn, wid, ex, ["right", "left", "right", "left", "right"])
    sets = store.load_sets(conn, workout_id=wid, exercise_id=ex)
    check("ronde 3: rechts gelogd -> oefening NIET klaar",
          not rules.exercise_done(sets, 3))
    check("stand: 'Ronde 3 van 3: rechts ✓, links nog te doen'",
          rules.round_status_text(sets, 3) == "Ronde 3 van 3: rechts ✓, links nog te doen",
          rules.round_status_text(sets, 3))
    check("volgende kant = links", rules.next_side(rules.working_sets(sets)) == "left")
    _log(conn, wid, ex, ["left"])
    sets = store.load_sets(conn, workout_id=wid, exercise_id=ex)
    check("na links: klaar", rules.exercise_done(sets, 3))
    check("side = both: elke set is een ronde",
          rules.exercise_done(pd.DataFrame({"exercise_id": [1] * 3, "side": ["both"] * 3,
                                            "set_number": [1, 2, 3], "is_warmup": [0] * 3}), 3))


def test_bewust_afronden() -> None:
    print("\n== 'Oefening afronden met onvolledige ronde' ==")
    conn = _conn()
    wid = store.start_workout(conn, _tpl(conn, "A"), 1)
    ex = _ex(conn, "Bulgarian split squat")
    impl = _impl(conn, "Dumbbells (2 handvatten)")
    _log(conn, wid, ex, ["right", "left", "right", "left", "right"],
         implement_id=impl, plates_kg=2.5)
    check("nog niet afgerond", store.closed_exercises(conn, wid) == set())
    check("afronden lukt", store.close_exercise(conn, wid, ex))
    check("tweede keer: geen dubbel", not store.close_exercise(conn, wid, ex))
    sets = store.load_sets(conn, workout_id=wid, exercise_id=ex)
    check("na bewust afronden: klaar",
          rules.exercise_done(sets, 3, closed=ex in store.closed_exercises(conn, wid)))
    check("gelogde kant blijft staan (5 sets)", len(sets) == 5)
    store.complete_workout(conn, wid)
    sets_exp, sessies = export.strength_frames(conn)
    s = sessies.iloc[0]
    check("n_rounds_incomplete = 1", int(s["n_rounds_incomplete"]) == 1)
    check("n_sets_done telt de onvolledige ronde niet mee (2)", int(s["n_sets_done"]) == 2)
    check("volume telt alle 5 gelogde sets (5 × 10 × 9 kg)",
          float(s["total_volume_kg"]) == 450.0, f"{s['total_volume_kg']}")
    check("heropenen draait het terug", store.reopen_exercise(conn, wid, ex)
          and store.closed_exercises(conn, wid) == set())


def main() -> int:
    print("Rondes, track_1rm en afgebroken sessies — tests")
    for test in (test_workout_4, test_ongelijke_kanten, test_opwarmsets_en_rondes,
                 test_track_1rm, test_afgebroken_sessie_rotatie, test_automatisch_wisselen,
                 test_niet_door_na_eerste_kant_laatste_ronde, test_bewust_afronden):
        test()
    print(f"\n{'=' * 60}")
    print(f"{len(GESLAAGD)} geslaagd, {len(GEFAALD)} gefaald")
    for naam in GEFAALD:
        print(f"  ❌ {naam}")
    return 1 if GEFAALD else 0


if __name__ == "__main__":
    sys.exit(main())
