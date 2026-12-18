"""Loggen van krachtsessies en sets, en de leesqueries die erop bouwen.

Twee tabellen: ``strength_workout`` (één sessie) en ``strength_set`` (één set
binnen die sessie). ``strength_workout.deleted_at`` is een toevoeging op de
oorspronkelijke opdracht-schema — soft delete voor een per ongeluk gestarte
sessie (verkeerd getikt op "start"), zodat die niet in de rotatie of de
historie blijft hangen. Precies :func:`tricoach.storage.soft_delete_activity`
se patroon: de rij blijft bestaan en is herstelbaar; :func:`load_workouts`
is het ene filterpunt, zoals ``load_activities()`` dat is voor sessies.

**Write-through.** :func:`log_set` commit direct per set — er wordt nergens
een groeiende lijst in ``session_state`` opgebouwd die pas bij het afsluiten
naar de database gaat. Dat is hoe "een sessie kan tussentijds opgeslagen en
later afgemaakt worden" hier waargemaakt wordt: een browserrefresh of een
container-herstart halverwege een sessie kost je geen gelogde sets.
"""

import json
import sqlite3
from datetime import datetime

import pandas as pd

from tricoach.strength import catalog
from tricoach.strength.rules import (
    assign_rounds, next_template_id, phase_target, total_load, working_sets,
)

WORKOUT_SCHEMA = """
CREATE TABLE IF NOT EXISTS strength_workout (
    id INTEGER PRIMARY KEY,
    template_id INTEGER REFERENCES strength_template(id),
    template_code_snapshot TEXT NOT NULL,
    phase INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    legs_feel INTEGER,
    session_rpe REAL,
    is_deload INTEGER DEFAULT 0,
    warmup_done INTEGER DEFAULT 0,
    notes TEXT,
    deleted_at TEXT,
    targets_snapshot TEXT
);
CREATE TABLE IF NOT EXISTS strength_set (
    id INTEGER PRIMARY KEY,
    workout_id INTEGER NOT NULL REFERENCES strength_workout(id),
    exercise_id INTEGER NOT NULL REFERENCES strength_exercise(id),
    exercise_name_snapshot TEXT NOT NULL,
    set_number INTEGER NOT NULL,
    reps INTEGER,
    weight_kg REAL,
    seconds INTEGER,
    meters REAL,
    side TEXT DEFAULT 'both',
    rpe REAL,
    is_warmup INTEGER DEFAULT 0,
    implement_id INTEGER REFERENCES strength_implement(id),
    implement_name_snapshot TEXT,
    implement_weight_snapshot_kg REAL,
    plates_kg REAL,
    total_load_kg REAL,
    target_sets_snapshot INTEGER,
    target_reps_snapshot TEXT,
    round INTEGER
);
CREATE TABLE IF NOT EXISTS strength_exercise_closed (
    id INTEGER PRIMARY KEY,
    workout_id INTEGER NOT NULL REFERENCES strength_workout(id),
    exercise_id INTEGER NOT NULL REFERENCES strength_exercise(id),
    closed_at TEXT NOT NULL,
    UNIQUE(workout_id, exercise_id)
);
CREATE INDEX IF NOT EXISTS idx_strength_set_workout ON strength_set(workout_id);
CREATE INDEX IF NOT EXISTS idx_strength_set_exercise ON strength_set(exercise_id);
"""

# Later toegevoegde kolommen (28-09-2026, implements + doel-snapshots):
# bestaande databases krijgen ze via ALTER TABLE.
#
# - ``strength_workout.targets_snapshot``: JSON {exercise_id: [sets, reps]}
#   met de doelen uit het sjabloon voor de fase, vastgelegd bij het starten.
#   Zo verandert het aanpassen van het sjabloon later de historie niet, en
#   telt ``n_sets_target`` ook oefeningen mee waar geen set van is gelogd.
# - ``strength_set.implement_*``/``plates_kg``/``total_load_kg``: welk
#   implement, het leeggewicht op dat moment (unit_weight × unit_count), het
#   ingevulde schijvengewicht per stuk, en de berekende totale belasting.
#   ``weight_kg`` blijft gelijk aan ``total_load_kg`` (leeg bij 0), zodat de
#   oude CSV-export dezelfde kolommen en betekenis houdt.
_ADDED_COLUMNS = {
    "strength_workout": {"targets_snapshot": "TEXT"},
    "strength_set": {
        "implement_id": "INTEGER REFERENCES strength_implement(id)",
        "implement_name_snapshot": "TEXT",
        "implement_weight_snapshot_kg": "REAL",
        "plates_kg": "REAL",
        "total_load_kg": "REAL",
        "target_sets_snapshot": "INTEGER",
        "target_reps_snapshot": "TEXT",
        # Rondenummer (28-09-2026): links en rechts van dezelfde ronde delen
        # het nummer, zodat per-kant-oefeningen niet dubbel tellen. Altijd
        # afgeleid via rules.assign_rounds, nooit handmatig; zie renumber_rounds.
        "round": "INTEGER",
        # Tijdstip van loggen (27-11-2026, kracht-app): voedt de rusttimer
        # ("hoe lang sinds de vorige set") ook na een herlaad of op een ander
        # apparaat. Leeg bij sets van daarvóór.
        "logged_at": "TEXT",
    },
}


def ensure_tables(conn: sqlite3.Connection) -> None:
    """Maak de workout-/settabellen aan (idempotent). Vereist ook de
    catalogustabellen (foreign-key-achtige verwijzingen, niet afgedwongen
    door SQLite maar wel inhoudelijk nodig)."""
    catalog.ensure_tables(conn)
    conn.executescript(WORKOUT_SCHEMA)
    for tabel, kolommen in _ADDED_COLUMNS.items():
        bestaand = {r[1] for r in conn.execute(f"PRAGMA table_info({tabel})")}
        for kolom, decl in kolommen.items():
            if kolom not in bestaand:
                conn.execute(f"ALTER TABLE {tabel} ADD COLUMN {kolom} {decl}")
    conn.commit()
    _backfill_rounds(conn)


def renumber_rounds(conn: sqlite3.Connection, workout_id: int, exercise_id: int) -> None:
    """Zet ``round`` van alle sets van één oefening in één workout gelijk aan
    :func:`~tricoach.strength.rules.assign_rounds`. Schrijft alleen rijen die
    echt veranderen (elke write telt voor de automatische backup)."""
    df = pd.read_sql_query(
        "SELECT id, workout_id, exercise_id, side, is_warmup, set_number, round "
        "FROM strength_set WHERE workout_id = ? AND exercise_id = ?",
        conn, params=(int(workout_id), int(exercise_id)))
    if df.empty:
        return
    df["nieuw"] = assign_rounds(df)
    for _, r in df[df["round"].isna() | (df["round"] != df["nieuw"])].iterrows():
        conn.execute("UPDATE strength_set SET round = ? WHERE id = ?",
                     (int(r["nieuw"]), int(r["id"])))
    conn.commit()


def _backfill_rounds(conn: sqlite3.Connection) -> None:
    """Vul ``round`` voor sets van vóór de kolom (idempotent, alleen waar leeg)."""
    for workout_id, exercise_id in conn.execute(
            "SELECT DISTINCT workout_id, exercise_id FROM strength_set WHERE round IS NULL"
    ).fetchall():
        renumber_rounds(conn, workout_id, exercise_id)


# ------------------------------------------------------------------ workouts --


def load_workouts(conn: sqlite3.Connection, include_deleted: bool = False) -> pd.DataFrame:
    """Alle workouts, nieuwste eerst — HET filterpunt voor de soft delete.

    ``COALESCE(t.code, w.template_code_snapshot)`` laat het sjablooncode
    altijd zien, ook als het sjabloon zelf later gedeactiveerd is (die join
    filtert niet op ``is_active``).
    """
    ensure_tables(conn)
    vraag = (
        "SELECT w.*, COALESCE(t.code, w.template_code_snapshot) AS template_code "
        "FROM strength_workout w LEFT JOIN strength_template t ON t.id = w.template_id"
    )
    if not include_deleted:
        vraag += " WHERE w.deleted_at IS NULL"
    vraag += " ORDER BY w.started_at DESC, w.id DESC"
    df = pd.read_sql_query(vraag, conn)
    if not df.empty:
        df["started_at"] = pd.to_datetime(df["started_at"])
    return df


def start_workout(conn: sqlite3.Connection, template_id: int | None, phase: int,
                  legs_feel: int | None = None, is_deload: bool = False) -> int:
    """Begin een nieuwe sessie. Geeft het nieuwe ``id`` terug."""
    ensure_tables(conn)
    template_id = None if template_id is None else int(template_id)
    code = "?"
    if template_id is not None:
        rij = conn.execute(
            "SELECT code FROM strength_template WHERE id = ?", (template_id,)).fetchone()
        if rij:
            code = rij[0]
    nu = datetime.now().isoformat(timespec="seconds")
    snapshot = json.dumps(template_targets(conn, template_id, int(phase)))
    cur = conn.execute(
        "INSERT INTO strength_workout (template_id, template_code_snapshot, phase, "
        "started_at, legs_feel, is_deload, targets_snapshot) VALUES (?,?,?,?,?,?,?)",
        (template_id, code, int(phase), nu, legs_feel, int(bool(is_deload)), snapshot))
    conn.commit()
    return int(cur.lastrowid)


def template_targets(conn: sqlite3.Connection, template_id: int | None,
                     phase: int) -> dict[str, list]:
    """De doelen van de actieve sjabloon-items voor deze fase:
    ``{str(exercise_id): [target_sets, target_reps]}`` (JSON-vriendelijk)."""
    if template_id is None:
        return {}
    items = catalog.load_template_items(conn, int(template_id), only_active=True)
    uit = {}
    for item in items.to_dict("records"):
        sets, reps = phase_target(item, phase)
        uit[str(int(item["exercise_id"]))] = [
            None if sets is None or pd.isna(sets) else int(sets), reps]
    return uit


def workout_targets(conn: sqlite3.Connection, workout_id: int) -> dict[int, tuple]:
    """De doel-snapshot van een workout: ``{exercise_id: (sets, reps)}``.

    Terugval voor een workout zonder snapshot: de huidige sjabloondoelen."""
    ensure_tables(conn)
    rij = conn.execute(
        "SELECT targets_snapshot, template_id, phase FROM strength_workout WHERE id = ?",
        (int(workout_id),)).fetchone()
    if rij is None:
        return {}
    ruw = json.loads(rij[0]) if rij[0] else template_targets(conn, rij[1], int(rij[2]))
    return {int(k): (v[0], v[1]) for k, v in ruw.items()}


def open_workout(conn: sqlite3.Connection) -> dict | None:
    """De meest recente onafgemaakte, niet-verwijderde sessie, of ``None``."""
    ensure_tables(conn)
    cur = conn.execute(
        "SELECT * FROM strength_workout WHERE completed_at IS NULL "
        "AND deleted_at IS NULL ORDER BY started_at DESC, id DESC LIMIT 1")
    row = cur.fetchone()
    if row is None:
        return None
    kolommen = [d[0] for d in cur.description]
    return dict(zip(kolommen, row))


def complete_workout(conn: sqlite3.Connection, workout_id: int,
                     session_rpe: float | None = None, notes: str = "") -> None:
    ensure_tables(conn)
    nu = datetime.now().isoformat(timespec="seconds")
    conn.execute(
        "UPDATE strength_workout SET completed_at = ?, session_rpe = ?, notes = ? "
        "WHERE id = ?", (nu, session_rpe, notes.strip(), int(workout_id)))
    conn.commit()


def update_workout(conn: sqlite3.Connection, workout_id: int, **fields) -> bool:
    ensure_tables(conn)
    toegestaan = {"legs_feel", "session_rpe", "is_deload", "warmup_done", "notes", "phase"}
    zetten = {k: v for k, v in fields.items() if k in toegestaan}
    if not zetten:
        return False
    kolommen = ", ".join(f"{k} = ?" for k in zetten)
    cur = conn.execute(
        f"UPDATE strength_workout SET {kolommen} WHERE id = ?",
        (*zetten.values(), int(workout_id)))
    conn.commit()
    return cur.rowcount > 0


def soft_delete_workout(conn: sqlite3.Connection, workout_id: int) -> bool:
    """Markeer een sessie als verwijderd; de rij en de sets blijven bestaan."""
    ensure_tables(conn)
    nu = datetime.now().isoformat(timespec="seconds")
    cur = conn.execute(
        "UPDATE strength_workout SET deleted_at = ? WHERE id = ? AND deleted_at IS NULL",
        (nu, int(workout_id)))
    conn.commit()
    return cur.rowcount > 0


def restore_workout(conn: sqlite3.Connection, workout_id: int) -> bool:
    ensure_tables(conn)
    cur = conn.execute(
        "UPDATE strength_workout SET deleted_at = NULL WHERE id = ? "
        "AND deleted_at IS NOT NULL", (int(workout_id),))
    conn.commit()
    return cur.rowcount > 0


# ---------------------------------------------------------------------- sets --


def log_set(conn: sqlite3.Connection, workout_id: int, exercise_id: int, set_number: int,
           reps: int | None = None, weight_kg: float | None = None,
           seconds: int | None = None, meters: float | None = None,
           side: str = "both", rpe: float | None = None, is_warmup: bool = False,
           implement_id: int | None = None, plates_kg: float | None = None) -> int:
    """Log één set en commit direct (write-through, zie moduledocstring).

    Met ``implement_id`` wordt de belasting berekend als
    ``unit_count × (unit_weight_kg + plates_kg)`` en worden naam en leeggewicht
    van het implement als snapshot bewaard. Zonder implement is ``weight_kg``
    (het oude, directe totaalgewicht) de belasting. De doelsets/-reps komen uit
    de snapshot van de workout (zie :func:`workout_targets`).
    """
    ensure_tables(conn)
    workout_id, exercise_id = int(workout_id), int(exercise_id)
    ex = catalog.get_exercise(conn, exercise_id)
    naam = ex["name"] if ex else "?"

    impl_naam = impl_leeg = totaal = None
    if implement_id is not None:
        impl = catalog.get_implement(conn, int(implement_id))
        if impl is None:
            raise ValueError(f"onbekend implement: {implement_id!r}")
        implement_id = int(implement_id)
        impl_naam = impl["name"]
        impl_leeg = float(impl["unit_weight_kg"]) * int(impl["unit_count"])
        plates_kg = float(plates_kg or 0)
        totaal = total_load(impl["unit_weight_kg"], impl["unit_count"], plates_kg)
        weight_kg = totaal or None
    elif weight_kg is not None:
        totaal = float(weight_kg)

    doel_sets, doel_reps = workout_targets(conn, workout_id).get(exercise_id, (None, None))
    cur = conn.execute(
        "INSERT INTO strength_set (workout_id, exercise_id, exercise_name_snapshot, "
        "set_number, reps, weight_kg, seconds, meters, side, rpe, is_warmup, "
        "implement_id, implement_name_snapshot, implement_weight_snapshot_kg, "
        "plates_kg, total_load_kg, target_sets_snapshot, target_reps_snapshot, logged_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (workout_id, exercise_id, naam, set_number, reps, weight_kg, seconds,
         meters, side, rpe, int(bool(is_warmup)), implement_id, impl_naam, impl_leeg,
         plates_kg if implement_id is not None else None, totaal, doel_sets, doel_reps,
         datetime.now().isoformat(timespec="seconds")))
    conn.commit()
    renumber_rounds(conn, workout_id, exercise_id)
    return int(cur.lastrowid)


def update_set(conn: sqlite3.Connection, set_id: int, **fields) -> bool:
    """Wijzig een gelogde set.

    ``implement_id``/``plates_kg`` herberekenen de belasting precies zoals
    :func:`log_set` dat doet (snapshot van naam en leeggewicht van nú), zodat
    een gecorrigeerd gewicht overal (volume, 1RM, export) klopt."""
    ensure_tables(conn)
    toegestaan = {"reps", "weight_kg", "seconds", "meters", "side", "rpe", "is_warmup"}
    zetten = {k: v for k, v in fields.items() if k in toegestaan}
    if "implement_id" in fields or "plates_kg" in fields:
        rij = conn.execute("SELECT implement_id, plates_kg FROM strength_set WHERE id = ?",
                           (int(set_id),)).fetchone()
        if rij is None:
            return False
        impl_id = fields.get("implement_id", rij[0])
        platen = float(fields.get("plates_kg", rij[1]) or 0)
        impl = catalog.get_implement(conn, int(impl_id)) if impl_id is not None else None
        if impl is None:
            raise ValueError(f"onbekend implement: {impl_id!r}")
        totaal = total_load(impl["unit_weight_kg"], impl["unit_count"], platen)
        zetten |= {"implement_id": int(impl_id), "implement_name_snapshot": impl["name"],
                   "implement_weight_snapshot_kg":
                       float(impl["unit_weight_kg"]) * int(impl["unit_count"]),
                   "plates_kg": platen, "total_load_kg": totaal,
                   "weight_kg": totaal or None}
    if not zetten:
        return False
    kolommen = ", ".join(f"{k} = ?" for k in zetten)
    cur = conn.execute(
        f"UPDATE strength_set SET {kolommen} WHERE id = ?",
        (*zetten.values(), int(set_id)))
    conn.commit()
    if cur.rowcount > 0 and {"side", "is_warmup"} & set(zetten):
        rij = conn.execute("SELECT workout_id, exercise_id FROM strength_set WHERE id = ?",
                           (int(set_id),)).fetchone()
        renumber_rounds(conn, *rij)
    return cur.rowcount > 0


def delete_set(conn: sqlite3.Connection, set_id: int) -> bool:
    """Verwijder één set — de correctie van een verkeerde tik binnen een
    lopende sessie, geen historie wissen."""
    ensure_tables(conn)
    rij = conn.execute("SELECT workout_id, exercise_id FROM strength_set WHERE id = ?",
                       (int(set_id),)).fetchone()
    cur = conn.execute("DELETE FROM strength_set WHERE id = ?", (int(set_id),))
    conn.commit()
    if rij:
        renumber_rounds(conn, *rij)
    return cur.rowcount > 0


def load_sets(conn: sqlite3.Connection, workout_id: int | None = None,
             exercise_id: int | None = None) -> pd.DataFrame:
    """Sets met de live oefeningnaam (val terug op de snapshot), van
    niet-verwijderde workouts."""
    ensure_tables(conn)
    vraag = (
        "SELECT s.*, COALESCE(e.name, s.exercise_name_snapshot) AS exercise_name, "
        "COALESCE(e.track_1rm, 0) AS track_1rm "
        "FROM strength_set s "
        "JOIN strength_workout w ON w.id = s.workout_id AND w.deleted_at IS NULL "
        "LEFT JOIN strength_exercise e ON e.id = s.exercise_id"
    )
    waar, params = [], []
    if workout_id is not None:
        waar.append("s.workout_id = ?")
        params.append(int(workout_id))
    if exercise_id is not None:
        waar.append("s.exercise_id = ?")
        params.append(int(exercise_id))
    if waar:
        vraag += " WHERE " + " AND ".join(waar)
    vraag += " ORDER BY s.set_number"
    df = pd.read_sql_query(vraag, conn, params=params)
    df["round"] = df["round"].astype("Int64")
    return df


# ------------------------------------------------- bewust afgeronde oefeningen --
#
# ``strength_exercise_closed`` (05-10-2026): een oefening die je bewust afrondt
# terwijl er nog een kant open staat (bijv. bij pijn). De gelogde kant blijft
# staan en de ronde telt als onvolledig (rules.rounds_incomplete); deze rij
# zegt alleen "klaar, niet meer op wachten". Zonder rij is een oefening pas
# klaar als alle rondes compleet zijn.


def close_exercise(conn: sqlite3.Connection, workout_id: int, exercise_id: int) -> bool:
    ensure_tables(conn)
    nu = datetime.now().isoformat(timespec="seconds")
    cur = conn.execute(
        "INSERT OR IGNORE INTO strength_exercise_closed (workout_id, exercise_id, closed_at) "
        "VALUES (?,?,?)", (int(workout_id), int(exercise_id), nu))
    conn.commit()
    return cur.rowcount > 0


def reopen_exercise(conn: sqlite3.Connection, workout_id: int, exercise_id: int) -> bool:
    """Draai een bewuste afronding terug (correctie van een mistik)."""
    ensure_tables(conn)
    cur = conn.execute(
        "DELETE FROM strength_exercise_closed WHERE workout_id = ? AND exercise_id = ?",
        (int(workout_id), int(exercise_id)))
    conn.commit()
    return cur.rowcount > 0


def closed_exercises(conn: sqlite3.Connection, workout_id: int) -> set[int]:
    ensure_tables(conn)
    return {int(r[0]) for r in conn.execute(
        "SELECT exercise_id FROM strength_exercise_closed WHERE workout_id = ?",
        (int(workout_id),)).fetchall()}


# --------------------------------------------------------------------- rotatie --


def next_template(conn: sqlite3.Connection) -> dict | None:
    """Het sjabloon dat nu aan de beurt is (zie
    :func:`tricoach.strength.rules.next_template_id`)."""
    ensure_tables(conn)
    actief = catalog.load_templates(conn, only_active=True)
    if actief.empty:
        return None
    rij = conn.execute(
        "SELECT template_id FROM strength_workout "
        "WHERE completed_at IS NOT NULL AND deleted_at IS NULL "
        "ORDER BY started_at DESC, id DESC LIMIT 1").fetchone()
    laatste_id = rij[0] if rij else None
    volgende_id = next_template_id(actief.to_dict("records"), laatste_id)
    if volgende_id is None:
        return None
    return actief[actief["id"] == volgende_id].iloc[0].to_dict()


# ---------------------------------------------------------- gewichtsuggestie --


def last_values_for_exercise(conn: sqlite3.Connection, exercise_id: int,
                             exclude_workout_id: int | None = None) -> pd.DataFrame:
    """Werksets van de meest recente voltooide workout waarin deze oefening
    voorkomt (ongeacht sjabloon). Leeg = nooit eerder gedaan."""
    ensure_tables(conn)
    exercise_id = int(exercise_id)
    vraag = (
        "SELECT s.workout_id, w.started_at FROM strength_set s "
        "JOIN strength_workout w ON w.id = s.workout_id "
        "WHERE s.exercise_id = ? AND w.completed_at IS NOT NULL "
        "AND w.deleted_at IS NULL AND s.is_warmup = 0"
    )
    params: list = [exercise_id]
    if exclude_workout_id is not None:
        vraag += " AND s.workout_id != ?"
        params.append(int(exclude_workout_id))
    vraag += " ORDER BY w.started_at DESC, w.id DESC LIMIT 1"
    rij = conn.execute(vraag, params).fetchone()
    if rij is None:
        return pd.DataFrame()
    workout_id = rij[0]
    sets = load_sets(conn, workout_id=workout_id, exercise_id=exercise_id)
    return working_sets(sets).sort_values("set_number").reset_index(drop=True)


# --------------------------------------------------------------- weekvolume --


def weekly_strength_volume(conn: sqlite3.Connection) -> pd.DataFrame:
    """Wekelijks totaal krachtvolume (kg): voltooide, niet-verwijderde
    workouts x werksets met een gewicht. Kolommen: ``week``, ``volume_kg``."""
    ensure_tables(conn)
    from tricoach.strength.rules import iso_week_label

    vraag = (
        "SELECT w.started_at, s.reps, COALESCE(s.total_load_kg, s.weight_kg) AS load_kg "
        "FROM strength_set s JOIN strength_workout w ON w.id = s.workout_id "
        "WHERE w.completed_at IS NOT NULL AND w.deleted_at IS NULL "
        "AND s.is_warmup = 0 AND COALESCE(s.total_load_kg, s.weight_kg) IS NOT NULL"
    )
    df = pd.read_sql_query(vraag, conn)
    if df.empty:
        return pd.DataFrame(columns=["week", "volume_kg"])
    df["week"] = iso_week_label(df["started_at"])
    df["volume"] = df["reps"].fillna(0) * df["load_kg"].fillna(0)
    out = df.groupby("week", as_index=False)["volume"].sum().rename(
        columns={"volume": "volume_kg"})
    return out.sort_values("week").reset_index(drop=True)


# ---------------------------------------------------------------- weekuren --


def weekly_strength_hours(conn: sqlite3.Connection) -> pd.DataFrame:
    """Krachttijd per ISO-week (kolommen ``week``, ``sport`` = "strength",
    ``uren``), voor de weekvolumegrafiek naast lopen/fietsen/zwemmen.

    Duur = ``completed_at - started_at`` van voltooide, niet-verwijderde
    workouts; een sessie die nooit is afgerond telt niet mee (geen eindtijd)."""
    ensure_tables(conn)
    from tricoach.strength.rules import iso_week_label

    df = pd.read_sql_query(
        "SELECT started_at, completed_at FROM strength_workout "
        "WHERE completed_at IS NOT NULL AND deleted_at IS NULL", conn)
    if df.empty:
        return pd.DataFrame(columns=["week", "sport", "uren"])
    duur = (pd.to_datetime(df["completed_at"]) - pd.to_datetime(df["started_at"]))
    df["uren"] = duur.dt.total_seconds().clip(lower=0) / 3600
    df["week"] = iso_week_label(df["started_at"])
    out = df.groupby("week", as_index=False)["uren"].sum()
    out["sport"] = "strength"
    return out[["week", "sport", "uren"]].sort_values("week").reset_index(drop=True)
