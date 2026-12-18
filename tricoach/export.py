"""Eén uniforme export voor de coach: kracht, core en metingen in één ZIP.

::

    tricoach_export_YYYYMMDD_HHMMSS.zip
    ├── meta.json
    ├── strength_sets.csv
    ├── strength_sessions.csv
    ├── core_log.csv
    ├── core_daily.csv
    └── body_measurements.csv

Alleen lezen: deze module schrijft niets naar de database. ``core_daily``
wordt bij elke export opnieuw uit ``core_log`` berekend (weekteller via
:mod:`tricoach.weekcount`; de verouderde streakkolommen via
:mod:`tricoach.streak`, alleen nog voor de historie).

**Datumfilter** (optioneel, inclusief beide grenzen), consistent per tabel op
de lokale kalenderdatum: kracht op de startdatum van de sessie, core op
``log_date``, metingen op ``measured_on``, en ``core_daily`` bevat precies de
dagen van de periode.

**Tijdstempels** staan in de database als naïeve lokale tijd (de container
draait op ``TZ=Europe/Amsterdam``) en gaan de export in als ISO 8601 met offset.
"""

from __future__ import annotations

import io
import json
import sqlite3
import zipfile
from datetime import date, datetime

import pandas as pd

from tricoach import __version__, body, coretraining, streak, weekcount
from tricoach.strength import catalog, rules, store

# Verhoog dit bij ELKE wijziging in logconventie of schema van de export, en
# noteer hieronder wat er veranderde — zo blijven oude exports herleidbaar.
#   1 (28-09-2026): eerste ZIP-export; belasting = total_load_kg =
#     unit_count × (unit_weight_kg + plates_kg), plates_kg per stuk.
#   2 (28-09-2026): kolom ``round`` in strength_sets; n_sets_done telt rondes
#     (per-kant-oefeningen telden eerst links en rechts dubbel: workout 4 gaf
#     27 i.p.v. 18); est_1rm_kg alleen voor oefeningen met track_1rm.
#   3 (05-10-2026): n_sets_done telt alleen complete rondes (per kant: links
#     én rechts); nieuw n_rounds_incomplete. core_daily: weekteller i.p.v.
#     streak (is_real_day, is_partial_day, iso_week,
#     real_days_in_week_to_date); is_day_complete, is_full_day, freeze_used en
#     streak_on_date verouderd: alleen nog gevuld t/m LEGACY_STREAK_UNTIL.
SCHEMA_VERSION = 3

# Laatste dag waarvoor de verouderde streakkolommen nog gevuld worden. De
# freezes worden berekend met kennis t/m deze dag, zodat de historie niet
# meer verschuift door wat er daarna gelogd wordt.
LEGACY_STREAK_UNTIL = date(2026, 10, 4)

TZ = "Europe/Amsterdam"
FILES = ("meta.json", "strength_sets.csv", "strength_sessions.csv",
         "core_log.csv", "core_daily.csv", "body_measurements.csv")

STRENGTH_SET_COLS = [
    "workout_id", "started_at", "template_code", "phase",
    "exercise_id", "exercise_name_snapshot",
    "set_number", "round", "is_warmup", "side",
    "reps", "seconds", "meters", "rpe",
    "implement_name", "implement_weight_kg", "plates_kg", "total_load_kg",
    "target_sets", "target_reps",
    "bodyweight_kg", "est_1rm_kg",
]
STRENGTH_SESSION_COLS = [
    "workout_id", "template_code", "phase", "started_at", "completed_at", "duration_min",
    "legs_feel", "session_rpe", "is_deload", "warmup_done", "notes",
    "bodyweight_kg", "n_sets_done", "n_rounds_incomplete", "n_sets_target",
    "total_volume_kg",
]
CORE_LOG_COLS = ["log_date", "logged_at", "exercise_id", "exercise_name_snapshot", "category"]
CORE_DAILY_COLS = ["date", "n_exercises_done", "is_real_day", "is_partial_day",
                   "iso_week", "real_days_in_week_to_date",
                   # verouderd sinds schema 3 (zie LEGACY_STREAK_UNTIL)
                   "is_day_complete", "is_full_day", "freeze_used", "streak_on_date"]
DEPRECATED_CORE_DAILY_COLS = ["is_day_complete", "is_full_day", "freeze_used",
                              "streak_on_date"]
BODY_COLS = ["measured_on", "weight_kg", "waist_cm", "notes"]


def iso_local(value) -> str | None:
    """Naïeve lokale tijd (string/Timestamp) -> ISO 8601 met Amsterdam-offset."""
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return None
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        ts = ts.tz_localize(TZ, ambiguous=False, nonexistent="shift_forward")
    else:
        ts = ts.tz_convert(TZ)
    return ts.isoformat()


def _in_range(dagen: pd.Series, date_from: date | None, date_to: date | None) -> pd.Series:
    mask = pd.Series(True, index=dagen.index)
    if date_from is not None:
        mask &= dagen >= date_from
    if date_to is not None:
        mask &= dagen <= date_to
    return mask


# -------------------------------------------------------------------- kracht --


def strength_frames(conn: sqlite3.Connection, date_from: date | None = None,
                    date_to: date | None = None) -> tuple[pd.DataFrame, pd.DataFrame]:
    """``(strength_sets, strength_sessions)`` voor de export."""
    workouts = store.load_workouts(conn)
    if not workouts.empty:
        workouts = workouts[_in_range(workouts["started_at"].dt.date, date_from, date_to)]
    if workouts.empty:
        return (pd.DataFrame(columns=STRENGTH_SET_COLS),
                pd.DataFrame(columns=STRENGTH_SESSION_COLS))

    metingen = body.load_measurements(conn)
    gewicht = {int(w["id"]): body.bodyweight_on(metingen, w["started_at"].date())
               for _, w in workouts.iterrows()}

    sets = store.load_sets(conn)
    sets = sets[sets["workout_id"].isin(workouts["id"])].copy()
    wk = workouts.set_index("id")
    sets["started_at"] = sets["workout_id"].map(wk["started_at"])
    sets["template_code"] = sets["workout_id"].map(wk["template_code"])
    sets["phase"] = sets["workout_id"].map(wk["phase"])
    sets["total_load_kg"] = rules.set_load(sets)
    sets["implement_name"] = sets["implement_name_snapshot"]
    sets["implement_weight_kg"] = sets["implement_weight_snapshot_kg"]
    sets["target_sets"] = sets["target_sets_snapshot"]
    sets["target_reps"] = sets["target_reps_snapshot"]
    sets["bodyweight_kg"] = sets["workout_id"].map(gewicht)
    sets["est_1rm_kg"] = [
        rules.epley_1rm(r["total_load_kg"], r["reps"])
        if r["track_1rm"] and not r["is_warmup"] else None
        for _, r in sets.iterrows()]
    sets["est_1rm_kg"] = pd.to_numeric(sets["est_1rm_kg"]).round(1)
    sets = sets.sort_values(["started_at", "workout_id", "id"])
    sets["started_at"] = sets["started_at"].map(iso_local)
    sets_out = sets[STRENGTH_SET_COLS].reset_index(drop=True)

    sessies = []
    for _, w in workouts.sort_values("started_at").iterrows():
        wid = int(w["id"])
        eigen = sets[sets["workout_id"] == wid]
        werk = rules.working_sets(eigen)
        doelen = store.workout_targets(conn, wid)
        duur = None
        if pd.notna(w.get("completed_at")):
            duur = round((pd.Timestamp(w["completed_at"]) - w["started_at"]).total_seconds() / 60, 1)
        sessies.append({
            "workout_id": wid, "template_code": w["template_code"], "phase": w["phase"],
            "started_at": iso_local(w["started_at"]), "completed_at": iso_local(w["completed_at"]),
            "duration_min": duur, "legs_feel": w["legs_feel"], "session_rpe": w["session_rpe"],
            "is_deload": w["is_deload"], "warmup_done": w["warmup_done"], "notes": w["notes"],
            "bodyweight_kg": gewicht[wid],
            "n_sets_done": rules.rounds_done(eigen),
            "n_rounds_incomplete": rules.rounds_incomplete(eigen),
            "n_sets_target": sum(int(s) for s, _ in doelen.values() if s is not None),
            "total_volume_kg": round(rules.workout_volume(eigen), 1),
        })
    return sets_out, pd.DataFrame(sessies, columns=STRENGTH_SESSION_COLS)


# ---------------------------------------------------------------------- core --


def core_frames(conn: sqlite3.Connection, date_from: date | None = None,
                date_to: date | None = None, today: date | None = None,
                config: dict | None = None) -> tuple[pd.DataFrame, pd.DataFrame]:
    """``(core_log, core_daily)`` voor de export.

    De weekteller-kolommen volgen :mod:`tricoach.weekcount` met de drempel uit
    ``config`` — dezelfde logica als de app. De verouderde streakkolommen
    worden alleen gevuld t/m :data:`LEGACY_STREAK_UNTIL` (zoals de app ze toen
    toonde, freezes bepaald met kennis t/m die dag); daarna leeg.
    """
    coretraining.ensure_tables(conn)
    vandaag = today or date.today()
    log = pd.read_sql_query(
        "SELECT l.log_date, l.logged_at, l.exercise_id, l.exercise_name_snapshot, e.category "
        "FROM core_log l LEFT JOIN core_exercise e ON e.id = l.exercise_id "
        "ORDER BY l.log_date, l.logged_at", conn)
    dagen_log = pd.to_datetime(log["log_date"]).dt.date
    log_out = log[_in_range(dagen_log, date_from, date_to)].copy()
    log_out["logged_at"] = log_out["logged_at"].map(iso_local)

    counts = coretraining.day_counts(conn)
    drempel, _ = weekcount.settings(config)
    oud = {d: n for d, n in counts.items() if d <= LEGACY_STREAK_UNTIL}
    compleet = {d for d in oud if streak.is_dag_compleet(oud, d)}
    bevroren = streak.compute_freezes(compleet, LEGACY_STREAK_UNTIL)

    start = date_from or (min(counts) if counts else None)
    eind = date_to or vandaag
    rijen = []
    if start is not None and start <= eind:
        for d in pd.date_range(start, eind, freq="D").date:
            n = counts.get(d, 0)
            rij = {
                "date": d.isoformat(),
                "n_exercises_done": n,
                "is_real_day": int(weekcount.is_real_day(n, drempel)),
                "is_partial_day": int(weekcount.is_partial_day(n, drempel)),
                "iso_week": weekcount.iso_week(d),
                "real_days_in_week_to_date":
                    weekcount.real_days_in_week_to_date(counts, d, drempel),
            }
            if d <= LEGACY_STREAK_UNTIL:
                rij.update({
                    "is_day_complete": int(d in compleet),
                    "is_full_day": int(streak.is_volledige_dag(oud, d)),
                    "freeze_used": int(d in bevroren),
                    "streak_on_date": streak.current_streak(compleet, bevroren, d),
                })
            rijen.append(rij)
    dagelijks = pd.DataFrame(rijen, columns=CORE_DAILY_COLS)
    for kolom in DEPRECATED_CORE_DAILY_COLS:
        dagelijks[kolom] = dagelijks[kolom].astype("Int64")
    return log_out[CORE_LOG_COLS].reset_index(drop=True), dagelijks


# ------------------------------------------------------------------ metingen --


def body_frame(conn: sqlite3.Connection, date_from: date | None = None,
               date_to: date | None = None) -> pd.DataFrame:
    df = body.load_measurements(conn)
    if df.empty:
        return pd.DataFrame(columns=BODY_COLS)
    df = df[_in_range(df["measured_on"].dt.date, date_from, date_to)].copy()
    df["measured_on"] = df["measured_on"].dt.strftime("%Y-%m-%d")
    return df[BODY_COLS].reset_index(drop=True)


# ----------------------------------------------------------------------- ZIP --


def build_meta(conn: sqlite3.Connection, config: dict, date_from: date | None,
               date_to: date | None, exported_at: datetime) -> dict:
    impl = catalog.load_implements(conn)
    oefeningen = catalog.load_exercises(conn)
    tracked = oefeningen.loc[oefeningen["track_1rm"] == 1, "name"].tolist()
    drempel, weekdoel = weekcount.settings(config)
    return {
        "schema_version": SCHEMA_VERSION,
        "app_version": __version__,
        "exported_at": iso_local(exported_at),
        "timezone": TZ,
        "date_from": date_from.isoformat() if date_from else None,
        "date_to": date_to.isoformat() if date_to else None,
        "phase": rules.current_phase(config),
        "implements": [
            {"id": int(r["id"]), "name": r["name"], "unit_weight_kg": float(r["unit_weight_kg"]),
             "unit_count": int(r["unit_count"]), "empty_weight_kg": float(r["empty_kg"]),
             "is_active": bool(r["is_active"])}
            for _, r in impl.iterrows()],
        "conventions": {
            "total_load_kg": "unit_count × (unit_weight_kg + plates_kg); plates_kg is het "
                             "schijvengewicht per stuk (stang: alle schijven samen, dumbbell: "
                             "schijven op één dumbbell). Lichaamsgewichtoefeningen: 0.",
            "bodyweight_kg": f"meest recente gewichtsmeting op of vóór de sessiedatum, "
                             f"maximaal {body.BODYWEIGHT_MAX_AGE_DAYS} dagen oud; anders leeg",
            "est_1rm_kg": "Epley (belasting × (1 + reps/30)) op total_load_kg, alleen voor "
                          "oefeningen met track_1rm (waar extern gewicht de belasting "
                          "domineert: " + ", ".join(sorted(tracked)) + "); leeg bij "
                          "opwarmsets, sets zonder gewicht en alle andere oefeningen",
            "progress_metric": "track_1rm → geschat 1RM; anders met extern gewicht → "
                               "hoogste total_load_kg bij het doelaantal herhalingen; "
                               "zonder gewicht → totaal reps per sessie; tijd/afstand → "
                               "totale tijd/afstand per sessie",
            "round": "rondenummer = volgnummer van de set binnen (workout, oefening, kant, "
                     "is_warmup) op volgorde van set_number; links en rechts van dezelfde "
                     "ronde delen het nummer, opwarmsets hebben een eigen nummering",
            "n_sets_done": "aantal complete werkrondes, over alle oefeningen opgeteld; "
                           "een ronde is compleet bij side = both, of als links én "
                           "rechts gelogd zijn (sinds schema 3; daarvoor telde een "
                           "ronde met één kant ook mee)",
            "n_rounds_incomplete": "aantal werkrondes met maar één kant gelogd (bewust "
                                   "afgerond, bijv. bij pijn); die sets tellen wel mee "
                                   "in total_volume_kg, est_1rm_kg en records",
            "warmups": "is_warmup = 1 telt niet mee in n_sets_done, total_volume_kg en est_1rm_kg",
            "target_sets/target_reps": "snapshot van het sjabloondoel bij het starten van de sessie",
            "is_real_day": f"minstens {drempel} oefeningen uit de coreroutine op die "
                           f"kalenderdag (Europe/Amsterdam); drempel instelbaar",
            "is_partial_day": f"1 t/m {drempel - 1} oefeningen; zichtbaar, telt niet "
                              f"mee voor het weekdoel",
            "iso_week": "ISO-week (maandag t/m zondag), formaat JJJJ-Www",
            "real_days_in_week_to_date": f"echte dagen van maandag t/m deze dag; weekdoel "
                                         f"{weekdoel} echte dagen per week. Een gemiste "
                                         f"dag reset niets",
            "deprecated": {
                kolom: f"verouderd sinds schema 3 (streak vervangen door weekteller); "
                       f"alleen gevuld t/m {LEGACY_STREAK_UNTIL.isoformat()}, daarna leeg"
                for kolom in DEPRECATED_CORE_DAILY_COLS},
            "streak_on_date": "(verouderd) streak zoals de app die op die dag toonde "
                              "(freezes overbruggen, tellen zelf niet mee; een nog niet "
                              "complete dag telt vanaf gisteren)",
            "files": list(FILES),
        },
    }


def build_export_zip(conn: sqlite3.Connection, config: dict, date_from: date | None = None,
                     date_to: date | None = None, now: datetime | None = None
                     ) -> tuple[str, bytes]:
    """Bouw de export. Geeft ``(bestandsnaam, zip-bytes)``."""
    nu = now or datetime.now()
    sets, sessies = strength_frames(conn, date_from, date_to)
    core_log, core_daily = core_frames(conn, date_from, date_to, config=config)
    metingen = body_frame(conn, date_from, date_to)
    meta = build_meta(conn, config, date_from, date_to, nu)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("meta.json", json.dumps(meta, ensure_ascii=False, indent=2))
        for naam, df in (("strength_sets.csv", sets), ("strength_sessions.csv", sessies),
                         ("core_log.csv", core_log), ("core_daily.csv", core_daily),
                         ("body_measurements.csv", metingen)):
            z.writestr(naam, df.to_csv(index=False))
    return f"tricoach_export_{nu:%Y%m%d_%H%M%S}.zip", buf.getvalue()
