"""Testscript voor de uniforme coach-export (tricoach.export).

Gebruik:  python tests/test_export.py

Draait op een tijdelijke database; raakt de echte data niet aan.
"""

import sys
from pathlib import Path as _Path
sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))


import io
import json
import tempfile
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

from tricoach import body, coretraining, export, streak, weekcount
from tricoach.strength import catalog, store
from tricoach.storage import connect

GESLAAGD, GEFAALD = [], []
CONFIG = {"training": {"phase": 2}}


def check(naam: str, voorwaarde: bool, toelichting: str = "") -> None:
    if voorwaarde:
        GESLAAGD.append(naam)
        print(f"  ✅ {naam}" + (f" — {toelichting}" if toelichting else ""))
    else:
        GEFAALD.append(naam)
        print(f"  ❌ {naam}" + (f" — {toelichting}" if toelichting else ""))


def _gevulde_conn():
    """Twee krachtsessies (1 en 10 september), core-logs met een gat dat een
    freeze krijgt en een losse gemiste dag, en drie metingen."""
    conn = connect(Path(tempfile.mkdtemp(prefix="tricoach_export_test_")) / "test.db")
    tpl = catalog.load_templates(conn)
    tid = int(tpl[tpl["code"] == "A"].iloc[0]["id"])
    ex = catalog.load_exercises(conn)
    dl = int(ex[ex["name"] == "Deadlift"].iloc[0]["id"])
    impl = catalog.load_implements(conn)
    lang = int(impl[impl["name"] == "Lange halterstang"].iloc[0]["id"])
    for dag, platen in (("2026-09-01T18:00:00", 5), ("2026-09-10T18:00:00", 10)):
        wid = store.start_workout(conn, tid, 1)
        store.log_set(conn, wid, dl, 1, reps=10, implement_id=lang, plates_kg=0, is_warmup=True)
        store.log_set(conn, wid, dl, 2, reps=8, implement_id=lang, plates_kg=platen)
        store.complete_workout(conn, wid)
        conn.execute("UPDATE strength_workout SET started_at = ?, completed_at = ? WHERE id = ?",
                     (dag, dag.replace("18:00", "18:45"), wid))
    conn.commit()

    cx = int(coretraining.load_core_exercises(conn).iloc[0]["id"])
    # 1-3 compleet, 4 gemist (freeze: 3 en 5 compleet), 5-6 compleet, 7 en 8 gemist.
    for d in (1, 2, 3, 5, 6):
        coretraining.log_exercise(conn, cx, date(2026, 9, d))

    body.save_measurement(conn, date(2026, 9, 1), {"weight_kg": 80.0, "waist_cm": 85.0})
    body.save_measurement(conn, date(2026, 9, 9), {"weight_kg": 79.0}, notes="na vakantie")
    body.save_measurement(conn, date(2026, 9, 20), {"waist_cm": 98.5})
    return conn


def test_zip_inhoud() -> None:
    print("\n== ZIP-inhoud en meta.json ==")
    conn = _gevulde_conn()
    naam, data = export.build_export_zip(conn, CONFIG, now=datetime(2026, 9, 28, 12, 0, 0))
    z = zipfile.ZipFile(io.BytesIO(data))
    check("bestandsnaam", naam == "tricoach_export_20260928_120000.zip", naam)
    check("alle zes bestanden", sorted(z.namelist()) == sorted(export.FILES), f"{z.namelist()}")
    meta = json.loads(z.read("meta.json"))
    check("schema_version = 3", meta["schema_version"] == export.SCHEMA_VERSION == 3)
    conv = meta["conventions"]
    check("meta: conventies voor de nieuwe kolommen",
          all(k in conv for k in ("n_rounds_incomplete", "is_real_day", "is_partial_day",
                                  "iso_week", "real_days_in_week_to_date")))
    check("meta: oude core-kolommen gemarkeerd als verouderd sinds schema 3",
          set(conv["deprecated"]) == set(export.DEPRECATED_CORE_DAILY_COLS)
          and all("schema 3" in t for t in conv["deprecated"].values()))
    check("meta: n_sets_done telt alleen complete rondes", "links én" in conv["n_sets_done"])
    check("fase uit config", meta["phase"] == 2)
    check("implements met gewichten",
          {i["name"]: i["empty_weight_kg"] for i in meta["implements"]}["Dumbbells (2 handvatten)"] == 4.0)
    check("exported_at met offset", meta["exported_at"] == "2026-09-28T12:00:00+02:00",
          meta["exported_at"])
    for bestand, kolommen in (("strength_sets.csv", export.STRENGTH_SET_COLS),
                              ("strength_sessions.csv", export.STRENGTH_SESSION_COLS),
                              ("core_log.csv", export.CORE_LOG_COLS),
                              ("core_daily.csv", export.CORE_DAILY_COLS),
                              ("body_measurements.csv", export.BODY_COLS)):
        df = pd.read_csv(io.BytesIO(z.read(bestand)))
        check(f"{bestand}: kolommen", list(df.columns) == kolommen)
    dagelijks_cols = pd.read_csv(io.BytesIO(z.read("core_daily.csv"))).columns
    check("core_daily: nieuwe én oude kolommen aanwezig",
          {"is_real_day", "is_partial_day", "iso_week", "real_days_in_week_to_date",
           "is_day_complete", "is_full_day", "freeze_used", "streak_on_date"} <= set(dagelijks_cols))
    check("strength_sessions: n_rounds_incomplete aanwezig", "n_rounds_incomplete"
          in pd.read_csv(io.BytesIO(z.read("strength_sessions.csv"))).columns)

    sets = pd.read_csv(io.BytesIO(z.read("strength_sets.csv")))
    check("started_at ISO 8601 met offset", sets.iloc[0]["started_at"] == "2026-09-01T18:00:00+02:00",
          sets.iloc[0]["started_at"])
    werk = sets[sets["is_warmup"] == 0].iloc[0]
    check("total_load_kg en est_1rm_kg", werk["total_load_kg"] == 25.0
          and abs(werk["est_1rm_kg"] - round(25 * (1 + 8 / 30), 1)) < 1e-9)
    check("opwarmset zonder est_1rm_kg", pd.isna(sets[sets["is_warmup"] == 1].iloc[0]["est_1rm_kg"]))
    check("bodyweight_kg: 80 op 1-9 (zelfde dag), 79 op 10-9 (meting 1 dag oud)",
          list(sets.drop_duplicates("workout_id")["bodyweight_kg"]) == [80.0, 79.0])
    sessies = pd.read_csv(io.BytesIO(z.read("strength_sessions.csv")))
    check("sessie: volume exclusief opwarmset (8 × 25)", sessies.iloc[0]["total_volume_kg"] == 200.0)
    check("sessie: n_sets_done telt alleen werksets", sessies.iloc[0]["n_sets_done"] == 1)
    check("sessie: duur 45 min", sessies.iloc[0]["duration_min"] == 45.0)
    metingen = pd.read_csv(io.BytesIO(z.read("body_measurements.csv")))
    check("metingen met notitie", metingen.iloc[1]["notes"] == "na vakantie")


def test_core_daily() -> None:
    print("\n== core_daily: ook lege dagen, streak klopt met de streaklogica ==")
    conn = _gevulde_conn()
    vandaag = date(2026, 9, 8)
    _, dagelijks = export.core_frames(conn, date(2026, 9, 1), date(2026, 9, 8), today=vandaag)
    check("8 dagen, ook zonder activiteit", len(dagelijks) == 8
          and dagelijks.set_index("date").loc["2026-09-07", "n_exercises_done"] == 0)
    d = dagelijks.set_index("date")
    check("4 sept gered door freeze", d.loc["2026-09-04", "freeze_used"] == 1
          and d.loc["2026-09-04", "is_day_complete"] == 0)
    check("streak 3→3 over de freeze→4→5", list(d.loc["2026-09-03":"2026-09-06", "streak_on_date"])
          == [3, 3, 4, 5], f"{list(d['streak_on_date'])}")
    counts = coretraining.day_counts(conn)
    compleet = {k for k, n in counts.items() if n >= 1}
    bevroren = streak.compute_freezes(compleet, vandaag)
    verwacht = [streak.current_streak(compleet, bevroren, date(2026, 9, i)) for i in range(1, 9)]
    check("streak_on_date == streak.current_streak per dag",
          list(dagelijks["streak_on_date"]) == verwacht, f"{verwacht}")
    check("8 sept: gisteren gemist, geen freeze meer → 0", d.loc["2026-09-08", "streak_on_date"] == 0)


def test_datumfilter() -> None:
    print("\n== Datumfilter consistent voor alle tabellen ==")
    conn = _gevulde_conn()
    van, tot = date(2026, 9, 2), date(2026, 9, 9)
    sets, sessies = export.strength_frames(conn, van, tot)
    log, dagelijks = export.core_frames(conn, van, tot, today=date(2026, 9, 28))
    metingen = export.body_frame(conn, van, tot)
    check("kracht: geen sessies in 2-9 t/m 9-9", sets.empty and sessies.empty)
    check("core_log: alleen 2, 3, 5, 6", sorted(log["log_date"]) ==
          ["2026-09-02", "2026-09-03", "2026-09-05", "2026-09-06"])
    check("core_daily: precies 2 t/m 9", list(dagelijks["date"]) ==
          [(van + timedelta(days=i)).isoformat() for i in range(8)])
    check("metingen: alleen 9-9", list(metingen["measured_on"]) == ["2026-09-09"])
    sets2, _ = export.strength_frames(conn, date(2026, 9, 10), date(2026, 9, 10))
    check("grens inclusief (10-9)", sets2["workout_id"].nunique() == 1)
    _, data = export.build_export_zip(conn, CONFIG, van, tot)
    meta = json.loads(zipfile.ZipFile(io.BytesIO(data)).read("meta.json"))
    check("meta: date_from/date_to", (meta["date_from"], meta["date_to"]) == ("2026-09-02", "2026-09-09"))


def test_core_daily_weekteller() -> None:
    print("\n== core_daily: weekteller, en oude kolommen leeg na de omschakeling ==")
    conn = _gevulde_conn()
    ids = [int(i) for i in coretraining.load_core_exercises(conn)["id"]]
    # Week 41 (ma 5 okt): ma 5 oefeningen (echt), di 4 (deel), wo 6 (echt).
    for dag, n in ((5, 5), (6, 4), (7, 6)):
        for eid in ids[:n]:
            coretraining.log_exercise(conn, eid, date(2026, 10, dag))
    vandaag = date(2026, 10, 8)
    _, dagelijks = export.core_frames(conn, date(2026, 10, 3), vandaag, today=vandaag)
    d = dagelijks.set_index("date")
    check("4 oefeningen = deeldag", d.loc["2026-10-06", "is_partial_day"] == 1
          and d.loc["2026-10-06", "is_real_day"] == 0)
    check("5 oefeningen = echte dag", d.loc["2026-10-05", "is_real_day"] == 1
          and d.loc["2026-10-05", "is_partial_day"] == 0)
    check("real_days_in_week_to_date: 1,1,2,2 (reset op maandag)",
          list(d.loc["2026-10-05":"2026-10-08", "real_days_in_week_to_date"]) == [1, 1, 2, 2],
          f"{list(dagelijks['real_days_in_week_to_date'])}")
    check("zo 4 okt in W40, ma 5 okt in W41",
          d.loc["2026-10-04", "iso_week"] == "2026-W40" and d.loc["2026-10-05", "iso_week"] == "2026-W41")
    check("oude kolommen t/m 4 okt gevuld", d.loc[:"2026-10-04", "streak_on_date"].notna().all())
    check("oude kolommen vanaf 5 okt leeg",
          d.loc["2026-10-05":, export.DEPRECATED_CORE_DAILY_COLS].isna().all().all())

    # De weken in de export vallen samen met de grafiek (weekcount.weeks).
    _, alles = export.core_frames(conn, today=vandaag)
    per_week = alles.groupby("iso_week").agg(echt=("is_real_day", "sum"),
                                             deel=("is_partial_day", "sum"))
    grafiek = weekcount.weeks(coretraining.day_counts(conn), vandaag, n_weeks=8)
    check("export-weken == grafiekweken (echte en deeldagen per ISO-week)",
          all(per_week.loc[w["week"], "echt"] == w["real_days"]
              and per_week.loc[w["week"], "deel"] == w["partial_days"]
              for w in grafiek if w["week"] in per_week.index), f"{grafiek[-2:]}")
    laatste_per_week = alles.groupby("iso_week")["real_days_in_week_to_date"].last()
    check("laatste real_days_in_week_to_date per week == grafiek",
          all(laatste_per_week[w["week"]] == w["real_days"]
              for w in grafiek if w["week"] in laatste_per_week.index))
    _, drempel6 = export.core_frames(conn, date(2026, 10, 5), date(2026, 10, 5), today=vandaag,
                                     config={"core": {"real_day_threshold": 6}})
    check("drempel uit config: 5 oefeningen is bij drempel 6 een deeldag",
          drempel6.iloc[0]["is_partial_day"] == 1)


def main() -> int:
    print("Coach-export — tests")
    for test in (test_zip_inhoud, test_core_daily, test_core_daily_weekteller, test_datumfilter):
        test()
    print(f"\n{'=' * 60}")
    print(f"{len(GESLAAGD)} geslaagd, {len(GEFAALD)} gefaald")
    for naam in GEFAALD:
        print(f"  ❌ {naam}")
    return 1 if GEFAALD else 0


if __name__ == "__main__":
    sys.exit(main())
