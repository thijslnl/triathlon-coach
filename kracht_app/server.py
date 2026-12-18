"""Kracht-app: snelle mobiele logger voor krachttraining en core (27-11-2026).

Waarom een eigen app: in de Streamlit-dashboard herlaadde elke tik (een reps-
veld, een vinkje, "set toevoegen") het hele script met alle vijftien tabs,
gemeten ~3,3 s per tik. Deze app is een dunne JSON-API rond **dezelfde**
modules (:mod:`tricoach.strength`, :mod:`tricoach.coretraining`) op
**dezelfde** SQLite-database, met een statische pagina ervoor. Gevolgen:

- de MCP-server (``get_strength_sessions``) en de coach-export lezen gewoon
  door — er verandert niets aan tabellen of betekenis;
- de automatische backup vóór een schrijfactie (:mod:`tricoach.backup`) blijft
  gelden, omdat de verbinding een ``GuardedConnection`` is;
- alle businessregels (rotatie, rondes per kant, implements, doel-snapshots)
  blijven op één plek.

Eén langlevende verbinding, geserialiseerd met een lock: één gebruiker, en zo
kunnen twee snelle tikken nooit hetzelfde setnummer krijgen.
"""

from __future__ import annotations

import math
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from tricoach import backup as db_backup
from tricoach import coretraining, storage, weekcount
from tricoach.config import PROJECT_ROOT, load_config, resolve_path
from tricoach.settings import save_config
from tricoach.strength import catalog, rules, store

STATIC = Path(__file__).resolve().parent / "static"
KANT_NL = {"left": "links", "right": "rechts"}

app = FastAPI(title="Kracht", docs_url=None, redoc_url=None, openapi_url=None)

# ------------------------------------------------------------------ database --

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None


def _config() -> dict:
    return load_config()


def _open() -> sqlite3.Connection:
    cfg = _config()
    pad = resolve_path(cfg, "database")
    instellingen = db_backup.settings_from_config(cfg, PROJECT_ROOT)
    conn = sqlite3.connect(pad, factory=db_backup.GuardedConnection, cached_statements=0,
                           check_same_thread=False, timeout=30)
    db_backup.install(conn, pad, instellingen)
    conn.executescript(storage.SCHEMA)
    storage._migrate(conn)
    store.ensure_tables(conn)
    coretraining.ensure_tables(conn)
    # Idempotentie voor de offline-wachtrij van de telefoon: een set die
    # opnieuw verstuurd wordt (antwoord kwam niet aan) wordt niet dubbel gelogd.
    conn.execute("CREATE TABLE IF NOT EXISTS kracht_client_op ("
                 "client_id TEXT PRIMARY KEY, set_id INTEGER, created_at TEXT NOT NULL)")
    conn.commit()
    return conn


@contextmanager
def db():
    global _conn
    with _lock:
        if _conn is None:
            _conn = _open()
        try:
            yield _conn
        except db_backup.BackupError as e:
            _conn.rollback()
            raise HTTPException(503, f"Backup mislukt, niets opgeslagen: {e}") from e
        except Exception:
            _conn.rollback()
            raise


# ------------------------------------------------------------------- helpers --


def _num(v):
    """JSON-vriendelijk getal: NaN/None -> None, numpy -> python."""
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(v, (int, float)):
        f = float(v)
        return int(f) if f.is_integer() else round(f, 2)
    try:
        f = float(v)
        return int(f) if f.is_integer() else round(f, 2)
    except (TypeError, ValueError):
        return v


def _txt(v):
    return None if v is None or (isinstance(v, float) and math.isnan(v)) else str(v)


def _fmt_kg(v) -> str:
    v = _num(v) or 0
    return f"{v:g}".replace(".", ",")


def set_label(row: dict, load_type: str, met_kant: bool = True) -> str:
    """Korte notatie van een set, zoals de oude Kracht-tab: ``8 × 29 kg``."""
    kant = (f" ({KANT_NL.get(row.get('side'), row.get('side'))})"
            if met_kant and row.get("side") not in (None, "", "both") else "")
    last = _num(row.get("total_load_kg"))
    if last is None:
        last = _num(row.get("weight_kg")) or 0
    reps = _num(row.get("reps"))
    if load_type == "weight":
        return f"{reps or 0} × {_fmt_kg(last)} kg{kant}"
    if load_type == "bodyweight":
        return f"{reps or 0}×" + (f" +{_fmt_kg(last)} kg" if last else "") + kant
    if load_type == "time":
        return f"{_num(row.get('seconds')) or 0} s" + (f" · {_fmt_kg(last)} kg" if last else "") + kant
    if load_type == "distance":
        return f"{_fmt_kg(row.get('meters'))} m" + (f" · {_fmt_kg(last)} kg" if last else "") + kant
    return ""


def _sets_records(df: pd.DataFrame) -> list[dict]:
    return [] if df is None or df.empty else df.to_dict("records")


def _implements(conn) -> tuple[list[dict], int | None]:
    df = catalog.load_implements(conn)
    uit = [{"id": int(r["id"]), "name": r["name"], "unit_weight_kg": _num(r["unit_weight_kg"]),
            "unit_count": int(r["unit_count"]), "empty_kg": _num(r["empty_kg"]),
            "is_active": bool(r["is_active"]), "sort_order": int(r["sort_order"])}
           for r in df.to_dict("records")]
    geen = next((i["id"] for i in uit if i["name"] == catalog.GEEN_IMPLEMENT), None)
    return uit, geen


def _workout_row(conn, wid: int) -> dict:
    cur = conn.execute(
        "SELECT w.*, COALESCE(t.code, w.template_code_snapshot) AS template_code, "
        "t.name AS template_name FROM strength_workout w "
        "LEFT JOIN strength_template t ON t.id = w.template_id WHERE w.id = ?", (int(wid),))
    rij = cur.fetchone()
    if rij is None:
        raise HTTPException(404, "Sessie niet gevonden")
    return dict(zip([d[0] for d in cur.description], rij))


# --------------------------------------------------------- sessie-toestand --


def _suggestie(kind_sets: pd.DataFrame, vorige: pd.DataFrame, item: dict, target_reps_text,
               geen_impl: int | None, is_warmup: bool, ronde: int) -> dict:
    """Wat er vooraf ingevuld staat voor de volgende set van deze soort.

    1. eerder vandaag: de laatst gelogde set (bij een open ronde per kant dus
       precies de waarden van de eerste kant);
    2. anders (werksets): dezelfde ronde van de vorige keer, of de laatste set;
    3. anders: het doel uit het sjabloon, implement van de oefening, 0 schijven.
    """
    std_impl = item.get("default_implement_id")
    std_impl = int(std_impl) if _num(std_impl) is not None else geen_impl
    basis = {"reps": None, "seconds": None, "meters": None, "rpe": None,
             "implement_id": std_impl, "plates_kg": 0, "bron": "doel"}
    bron = None
    if not kind_sets.empty:
        bron, basis["bron"] = kind_sets.sort_values(["set_number", "id"]).iloc[-1].to_dict(), "vandaag"
    elif not is_warmup and not vorige.empty:
        r = vorige[vorige["round"] == ronde] if "round" in vorige else vorige.iloc[0:0]
        bron = (r.iloc[0] if not r.empty else vorige.iloc[-1]).to_dict()
        basis["bron"] = "vorige"
    if bron is not None:
        for k in ("reps", "seconds", "meters", "rpe"):
            basis[k] = _num(bron.get(k))
        if _num(bron.get("implement_id")) is not None:
            basis["implement_id"] = int(bron["implement_id"])
            basis["plates_kg"] = _num(bron.get("plates_kg")) or 0
        elif _num(bron.get("weight_kg")):
            basis["plates_kg"] = _num(bron.get("weight_kg"))
        return basis
    doel = rules.parse_target_reps(target_reps_text)
    lt = item["load_type"]
    if lt in ("weight", "bodyweight"):
        basis["reps"] = doel
    elif lt == "time":
        basis["seconds"] = doel
    elif lt == "distance":
        basis["meters"] = doel
    return basis


def _vorige(conn, exercise_id: int, wid: int) -> tuple[pd.DataFrame, str | None]:
    vorige = store.last_values_for_exercise(conn, exercise_id, exclude_workout_id=wid)
    datum = None
    if not vorige.empty:
        rij = conn.execute("SELECT started_at FROM strength_workout WHERE id = ?",
                           (int(vorige.iloc[0]["workout_id"]),)).fetchone()
        datum = rij[0] if rij else None
    return vorige, datum


def _exercise_state(conn, wid: int, item: dict, alle_sets: pd.DataFrame, doelen: dict,
                    afgerond: set, fase: int, geen_impl) -> dict:
    ex_id = int(item["exercise_id"])
    target_sets, target_reps = doelen.get(ex_id) or rules.phase_target(item, fase)
    target_sets = _num(target_sets)
    eigen = (alle_sets[alle_sets["exercise_id"] == ex_id] if not alle_sets.empty else alle_sets)
    werk = eigen[eigen["is_warmup"] == 0] if not eigen.empty else eigen
    opwarm = eigen[eigen["is_warmup"] == 1] if not eigen.empty else eigen
    gesloten = ex_id in afgerond
    rondes = rules.rounds_done(eigen)
    open_r = rules.rounds_incomplete(eigen)
    per_side = bool(item["per_side"])
    vorige, vorige_datum = _vorige(conn, ex_id, wid)

    def kant(df):
        if not per_side:
            return "both"
        return rules.next_side(df) or "left"

    def volgende_ronde(df):
        if df.empty:
            return 1
        tabel = rules.round_table(df)
        if not tabel.empty and not bool(tabel["complete"].iloc[-1]):
            return int(tabel["round"].iloc[-1])
        return int(tabel["round"].max()) + 1 if not tabel.empty else 1

    sets_uit = []
    for s in _sets_records(eigen.sort_values(["is_warmup", "set_number"], ascending=[False, True])
                           if not eigen.empty else eigen):
        sets_uit.append({
            "id": int(s["id"]), "set_number": int(s["set_number"]),
            "round": _num(s.get("round")), "side": s.get("side") or "both",
            "is_warmup": bool(s["is_warmup"]), "reps": _num(s.get("reps")),
            "seconds": _num(s.get("seconds")), "meters": _num(s.get("meters")),
            "rpe": _num(s.get("rpe")), "implement_id": _num(s.get("implement_id")),
            "implement_name": _txt(s.get("implement_name_snapshot")),
            "plates_kg": _num(s.get("plates_kg")),
            "total_kg": _num(rules.set_load(pd.DataFrame([s])).iloc[0]),
            "logged_at": _txt(s.get("logged_at")),
            "label": set_label(s, item["load_type"], met_kant=False),
        })

    return {
        "exercise_id": ex_id, "name": item["exercise_name"], "load_type": item["load_type"],
        "per_side": per_side, "cue": _txt(item.get("cue")) or "",
        "search_term": _txt(item.get("search_term")) or "",
        "default_implement_id": _num(item.get("default_implement_id")) or geen_impl,
        "target_sets": target_sets, "target_reps": target_reps,
        "rounds_done": rondes, "rounds_incomplete": open_r,
        "warmup_rounds": int(opwarm["round"].max()) if not opwarm.empty and opwarm["round"].notna().any() else len(opwarm),
        "closed": gesloten,
        "done": rules.exercise_done(eigen, target_sets, closed=gesloten),
        "status_text": rules.round_status_text(eigen, target_sets) if per_side else None,
        "next_side": {"work": kant(werk), "warmup": kant(opwarm)},
        "suggest": {
            "work": _suggestie(werk, vorige, item, target_reps, geen_impl, False, volgende_ronde(werk)),
            "warmup": _suggestie(opwarm, vorige, item, target_reps, geen_impl, True, volgende_ronde(opwarm)),
        },
        "previous": {
            "date": vorige_datum,
            "sets": [set_label(r, item["load_type"]) for r in _sets_records(vorige)],
        },
        "sets": sets_uit,
    }


def session_state(conn, wid: int) -> dict:
    w = _workout_row(conn, wid)
    fase = int(w["phase"])
    items = (catalog.load_template_items(conn, w["template_id"], only_active=True)
             if w["template_id"] else pd.DataFrame())
    alle_sets = store.load_sets(conn, workout_id=wid)
    doelen = store.workout_targets(conn, wid)
    afgerond = store.closed_exercises(conn, wid)
    _, geen = _implements(conn)
    item_rijen = _sets_records(items)
    # Oefeningen met sets die (inmiddels) niet meer in het sjabloon staan,
    # blijven zichtbaar — anders zou je ze niet kunnen corrigeren.
    bekend = {int(i["exercise_id"]) for i in item_rijen}
    if not alle_sets.empty:
        for ex_id in alle_sets["exercise_id"].unique():
            if int(ex_id) in bekend:
                continue
            ex = catalog.get_exercise(conn, int(ex_id)) or {}
            item_rijen.append({"exercise_id": int(ex_id), "exercise_name": ex.get("name", "?"),
                               "load_type": ex.get("load_type", "weight"),
                               "per_side": ex.get("per_side", 0), "cue": ex.get("cue"),
                               "search_term": ex.get("search_term"),
                               "default_implement_id": ex.get("default_implement_id")})
    oefeningen = [_exercise_state(conn, wid, it, alle_sets, doelen, afgerond, fase, geen)
                  for it in item_rijen]
    laatst = None
    if not alle_sets.empty and "logged_at" in alle_sets:
        tijden = alle_sets["logged_at"].dropna()
        laatst = max(tijden) if not tijden.empty else None
    return {
        "id": int(w["id"]), "template_id": _num(w["template_id"]),
        "template_code": w["template_code"], "template_name": _txt(w.get("template_name")),
        "phase": fase, "started_at": w["started_at"], "completed_at": w["completed_at"],
        "deleted_at": w["deleted_at"], "legs_feel": _num(w["legs_feel"]),
        "session_rpe": _num(w["session_rpe"]), "is_deload": bool(w["is_deload"]),
        "notes": w["notes"] or "", "last_set_at": laatst,
        "exercises": oefeningen,
        "open_sides": [e["name"] for e in oefeningen if e["rounds_incomplete"] and not e["closed"]],
        "volume_kg": round(rules.workout_volume(alle_sets), 1),
        "n_sets": int(len(rules.working_sets(alle_sets))) if not alle_sets.empty else 0,
    }


# ------------------------------------------------------- startscherm-data --

_conflict_cache: dict = {"t": 0.0, "dag": None, "data": []}


def _conflicten(conn) -> list[str]:
    """Kwaliteitssessies gisteren/vandaag/morgen (5 min gecachet: de
    activiteitentabel is groot en dit hoeft niet per tik)."""
    vandaag = date.today()
    c = _conflict_cache
    if c["dag"] == vandaag and time.monotonic() - c["t"] < 300:
        return c["data"]
    try:
        acts = storage.load_activities(conn)
        if not acts.empty:
            acts = storage.training_activities(acts)
        athlete = _config()["athlete"]
        treffers = rules.check_session_conflict(acts, vandaag, athlete)
        sport = {"running": "hardlopen", "cycling": "fietsen", "swimming": "zwemmen"}
        data = [f"{sport.get(t['sport'], t['sport'])} {t['when']}" for t in treffers]
    except Exception:  # noqa: BLE001 — een signaal, nooit een blokkade
        data = []
    c.update(t=time.monotonic(), dag=vandaag, data=data)
    return data


def start_info(conn) -> dict:
    tpl = catalog.load_templates(conn, only_active=True)
    voorstel = store.next_template(conn)
    templates = []
    for t in _sets_records(tpl):
        items = catalog.load_template_items(conn, int(t["id"]), only_active=True)
        templates.append({"id": int(t["id"]), "code": t["code"], "name": t["name"],
                          "exercises": [r["exercise_name"] for r in _sets_records(items)]})
    workouts = store.load_workouts(conn)
    voltooid = workouts[workouts["completed_at"].notna()] if not workouts.empty else workouts
    laatste = None
    if not voltooid.empty:
        r = voltooid.iloc[0]
        laatste = {"date": r["started_at"].isoformat(), "code": r["template_code"]}
    return {
        "templates": templates,
        "suggested_id": int(voorstel["id"]) if voorstel else None,
        "conflicts": _conflicten(conn),
        "deload_hint": rules.DELOAD_MELDING if rules.suggest_deload(workouts) else None,
        "last": laatste,
        "phase": rules.current_phase(_config()),
    }


# -------------------------------------------------------------------- core --


def core_state(conn, dag: date) -> dict:
    cfg = _config()
    ex = coretraining.load_core_exercises(conn, only_active=True)
    gelogd = coretraining.logs_for_period(conn, dag, dag)
    ids = set(int(i) for i in gelogd["exercise_id"]) if not gelogd.empty else set()
    sinds = coretraining.dagen_sinds_laatste(conn, today=date.today())
    stats = coretraining.week_stats(conn, cfg)
    weken = []
    for w in stats["weeks"]:
        weken.append({k: (v.isoformat() if isinstance(v, date) else _num(v) if isinstance(v, (int, float)) else v)
                      for k, v in w.items()})
    # Historie (vervangt de Historie/Statistiek-subtabs van de oude Core-tab):
    # een rooster van de laatste 14 dagen per oefening, en een kalender met per
    # dag het niveau (0 leeg, 1 deeldag, 2 echte dag) over ~26 weken.
    vandaag = date.today()
    dagen = [vandaag - timedelta(days=13 - i) for i in range(14)]
    periode = coretraining.logs_for_period(conn, dagen[0], vandaag)
    gedaan = set(zip(periode["exercise_id"].astype(int), periode["log_date"])) if not periode.empty else set()
    alle = coretraining.load_core_exercises(conn)
    in_periode = set(periode["exercise_id"].astype(int)) if not periode.empty else set()
    rooster = [{"id": int(r["id"]), "name": r["name"], "active": bool(r["is_active"]),
                "done": [(int(r["id"]), d.isoformat()) in gedaan for d in dagen]}
               for r in _sets_records(alle) if r["is_active"] or int(r["id"]) in in_periode]
    begin = vandaag - timedelta(days=vandaag.weekday()) - timedelta(weeks=25)
    kalender = [weekcount.day_level(stats["counts"].get(begin + timedelta(days=i), 0), stats["threshold"])
                for i in range((vandaag - begin).days + 1)]
    return {
        "date": dag.isoformat(),
        "grid": {"days": [d.isoformat() for d in dagen], "rows": rooster},
        "calendar": {"start": begin.isoformat(), "levels": kalender},
        "min_date": (date.today() - timedelta(days=coretraining.MAX_BACKFILL_DAYS)).isoformat(),
        "exercises": [{"id": int(r["id"]), "name": r["name"], "category": r["category"],
                       "dosage": _txt(r.get("dosage")) or "", "search_term": _txt(r.get("search_term")) or "",
                       "quick": bool(r["is_quick_day"]), "done": int(r["id"]) in ids,
                       "days_since": sinds.get(int(r["id"]))}
                      for r in _sets_records(ex)],
        "threshold": stats["threshold"], "goal": stats["goal"],
        "this_week_real": stats["this_week_real"], "weeks": weken,
    }


# ---------------------------------------------------------------- modellen --


class StartIn(BaseModel):
    template_id: int
    legs_feel: int | None = None
    is_deload: bool = False


class SetIn(BaseModel):
    client_id: str | None = None
    exercise_id: int
    reps: int | None = None
    seconds: int | None = None
    meters: float | None = None
    side: str = "both"
    rpe: float | None = None
    is_warmup: bool = False
    implement_id: int | None = None
    plates_kg: float | None = None


class SetPatch(BaseModel):
    reps: int | None = None
    seconds: int | None = None
    meters: float | None = None
    side: str | None = None
    rpe: float | None = None
    is_warmup: bool | None = None
    implement_id: int | None = None
    plates_kg: float | None = None
    clear_rpe: bool = False


class WorkoutPatch(BaseModel):
    legs_feel: int | None = None
    session_rpe: float | None = None
    is_deload: bool | None = None
    notes: str | None = None


class CompleteIn(BaseModel):
    session_rpe: float | None = None
    notes: str = ""


class CoreIn(BaseModel):
    date: str
    done: bool


class DateIn(BaseModel):
    date: str


# ------------------------------------------------------------------- routes --


@app.get("/api/today")
def today():
    with db() as conn:
        open_wo = store.open_workout(conn)
        return {
            "now": datetime.now().isoformat(timespec="seconds"),
            "session": session_state(conn, int(open_wo["id"])) if open_wo else None,
            "start": None if open_wo else start_info(conn),
            "implements": _implements(conn)[0],
            "core": core_state(conn, date.today()),
        }


@app.post("/api/workouts")
def start(body: StartIn):
    with db() as conn:
        if (open_wo := store.open_workout(conn)) is not None:
            return session_state(conn, int(open_wo["id"]))
        fase = rules.current_phase(_config())
        wid = store.start_workout(conn, body.template_id, fase, legs_feel=body.legs_feel,
                                  is_deload=body.is_deload)
        return session_state(conn, wid)


@app.get("/api/workouts/{wid}")
def get_workout(wid: int):
    with db() as conn:
        return session_state(conn, wid)


@app.patch("/api/workouts/{wid}")
def patch_workout(wid: int, body: WorkoutPatch):
    with db() as conn:
        velden = body.model_dump(exclude_unset=True)
        if "is_deload" in velden:
            velden["is_deload"] = int(bool(velden["is_deload"]))
        store.update_workout(conn, wid, **velden)
        return session_state(conn, wid)


@app.post("/api/workouts/{wid}/complete")
def complete(wid: int, body: CompleteIn):
    with db() as conn:
        w = _workout_row(conn, wid)
        if w["completed_at"]:
            store.update_workout(conn, wid, session_rpe=body.session_rpe, notes=body.notes.strip())
        else:
            store.complete_workout(conn, wid, body.session_rpe, body.notes)
        return session_state(conn, wid)


@app.post("/api/workouts/{wid}/resume")
def resume(wid: int):
    """Een per ongeluk afgeronde sessie weer openen (alleen als er geen
    andere open sessie is)."""
    with db() as conn:
        open_wo = store.open_workout(conn)
        if open_wo and int(open_wo["id"]) != wid:
            raise HTTPException(409, "Er loopt al een andere sessie")
        conn.execute("UPDATE strength_workout SET completed_at = NULL WHERE id = ?", (wid,))
        conn.commit()
        return session_state(conn, wid)


@app.delete("/api/workouts/{wid}")
def delete_workout(wid: int):
    with db() as conn:
        store.soft_delete_workout(conn, wid)
        return {"ok": True}


@app.post("/api/workouts/{wid}/restore")
def restore_workout(wid: int):
    with db() as conn:
        store.restore_workout(conn, wid)
        return session_state(conn, wid)


@app.post("/api/workouts/{wid}/sets")
def add_set(wid: int, body: SetIn):
    with db() as conn:
        if body.client_id:
            rij = conn.execute("SELECT set_id FROM kracht_client_op WHERE client_id = ?",
                               (body.client_id,)).fetchone()
            if rij:
                return {**session_state(conn, wid), "created_set_id": rij[0]}
        _workout_row(conn, wid)
        volgend = conn.execute(
            "SELECT COALESCE(MAX(set_number), 0) + 1 FROM strength_set "
            "WHERE workout_id = ? AND exercise_id = ?", (wid, body.exercise_id)).fetchone()[0]
        ex = catalog.get_exercise(conn, body.exercise_id)
        if ex is None:
            raise HTTPException(404, "Oefening niet gevonden")
        side = body.side if ex["per_side"] and body.side in ("left", "right") else "both"
        set_id = store.log_set(
            conn, wid, body.exercise_id, int(volgend),
            reps=body.reps, seconds=body.seconds, meters=body.meters, side=side,
            rpe=body.rpe, is_warmup=body.is_warmup,
            implement_id=body.implement_id, plates_kg=body.plates_kg or 0)
        if body.client_id:
            conn.execute("INSERT OR IGNORE INTO kracht_client_op VALUES (?,?,?)",
                         (body.client_id, set_id, datetime.now().isoformat(timespec="seconds")))
            conn.commit()
        return {**session_state(conn, wid), "created_set_id": set_id}


def _wid_of_set(conn, set_id: int) -> int:
    rij = conn.execute("SELECT workout_id FROM strength_set WHERE id = ?", (set_id,)).fetchone()
    if rij is None:
        raise HTTPException(404, "Set niet gevonden")
    return int(rij[0])


@app.patch("/api/sets/{set_id}")
def patch_set(set_id: int, body: SetPatch):
    with db() as conn:
        wid = _wid_of_set(conn, set_id)
        velden = body.model_dump(exclude_unset=True)
        if velden.pop("clear_rpe", False):
            velden["rpe"] = None
        if "is_warmup" in velden:
            velden["is_warmup"] = int(bool(velden["is_warmup"]))
        store.update_set(conn, set_id, **velden)
        return session_state(conn, wid)


@app.delete("/api/sets/{set_id}")
def delete_set(set_id: int):
    with db() as conn:
        wid = _wid_of_set(conn, set_id)
        store.delete_set(conn, set_id)
        return session_state(conn, wid)


@app.post("/api/workouts/{wid}/exercises/{ex_id}/close")
def close_ex(wid: int, ex_id: int):
    with db() as conn:
        store.close_exercise(conn, wid, ex_id)
        return session_state(conn, wid)


@app.post("/api/workouts/{wid}/exercises/{ex_id}/reopen")
def reopen_ex(wid: int, ex_id: int):
    with db() as conn:
        store.reopen_exercise(conn, wid, ex_id)
        return session_state(conn, wid)


# ---------------------------------------------------------------- historie --


@app.get("/api/history")
def history(limit: int = 30, offset: int = 0):
    with db() as conn:
        workouts = store.load_workouts(conn)
        voltooid = workouts[workouts["completed_at"].notna()] if not workouts.empty else workouts
        pagina = voltooid.iloc[offset:offset + limit]
        sets = store.load_sets(conn)
        ex = catalog.load_exercises(conn)
        lt = dict(zip(ex["id"], ex["load_type"])) if not ex.empty else {}
        uit = []
        for w in _sets_records(pagina):
            eigen = sets[sets["workout_id"] == w["id"]] if not sets.empty else sets
            werk = rules.working_sets(eigen)
            per_oef = []
            for naam, groep in (werk.groupby("exercise_name", sort=False) if not werk.empty else []):
                soort = lt.get(int(groep.iloc[0]["exercise_id"]), "weight")
                per_oef.append({"name": naam,
                                "sets": [set_label(r, soort) for r in groep.to_dict("records")]})
            duur = None
            if w["completed_at"]:
                duur = round((pd.Timestamp(w["completed_at"]) - w["started_at"]).total_seconds() / 60)
            uit.append({
                "id": int(w["id"]), "started_at": w["started_at"].isoformat(),
                "code": w["template_code"], "phase": int(w["phase"]),
                "duration_min": duur, "session_rpe": _num(w["session_rpe"]),
                "legs_feel": _num(w["legs_feel"]), "is_deload": bool(w["is_deload"]),
                "notes": w["notes"] or "", "volume_kg": round(rules.workout_volume(eigen)),
                "rounds": rules.rounds_done(eigen), "exercises": per_oef,
            })
        return {"items": uit, "total": int(len(voltooid))}


# --------------------------------------------------------------- voortgang --


def _reeks(conn, ex_row: dict, workouts: pd.DataFrame):
    sets = store.load_sets(conn, exercise_id=int(ex_row["id"]))
    lt = ex_row["load_type"]
    reeks = rules.progression_series(sets, workouts, lt)
    if not reeks.empty:
        gedaan = set(sets["workout_id"]) if not sets.empty else set()
        reeks = reeks[reeks["workout_id"].isin(gedaan)].reset_index(drop=True)
    werk = rules.working_sets(sets)
    heeft_last = bool(not werk.empty and rules.set_load(werk).fillna(0).gt(0).any())
    metrieken = rules.progress_metrics(lt, bool(ex_row.get("track_1rm") or 0), heeft_last)
    return reeks, metrieken


@app.get("/api/progress")
def progress():
    with db() as conn:
        workouts = store.load_workouts(conn)
        workouts = workouts[workouts["completed_at"].notna()] if not workouts.empty else workouts
        uit = []
        for ex in _sets_records(catalog.load_exercises(conn)):
            reeks, metrieken = _reeks(conn, ex, workouts)
            hoofd = metrieken[0]
            if reeks.empty or hoofd not in reeks:
                continue
            records = rules.personal_records(reeks, ex["load_type"], [hoofd])
            punten = [_num(v) for v in reeks[hoofd].tolist()]
            uit.append({
                "id": int(ex["id"]), "name": ex["name"], "active": bool(ex["is_active"]),
                "metric": hoofd, "metric_label": rules.METRIC_LABELS[hoofd],
                "last": punten[-1] if punten else None,
                "pr": _num(records[hoofd]["waarde"]) if hoofd in records else None,
                "n": len(punten), "points": punten[-12:],
                "last_date": reeks["started_at"].iloc[-1].isoformat(),
            })
        uit.sort(key=lambda e: e["last_date"], reverse=True)
        return {"items": uit}


@app.get("/api/progress/{ex_id}")
def progress_detail(ex_id: int):
    with db() as conn:
        ex = catalog.get_exercise(conn, ex_id)
        if ex is None:
            raise HTTPException(404, "Oefening niet gevonden")
        workouts = store.load_workouts(conn)
        workouts = workouts[workouts["completed_at"].notna()] if not workouts.empty else workouts
        reeks, metrieken = _reeks(conn, ex, workouts)
        records = rules.personal_records(reeks, ex["load_type"], metrieken)
        sets = store.load_sets(conn, exercise_id=ex_id)
        sessies = []
        for r in _sets_records(reeks):
            eigen = rules.working_sets(sets[sets["workout_id"] == r["workout_id"]])
            sessies.append({
                "workout_id": int(r["workout_id"]), "date": r["started_at"].isoformat(),
                "is_deload": bool(r["is_deload"]),
                "values": {m: _num(r.get(m)) for m in metrieken},
                "sets": [set_label(s, ex["load_type"]) for s in _sets_records(eigen)],
            })
        return {
            "id": ex_id, "name": ex["name"], "load_type": ex["load_type"],
            "metrics": [{"key": m, "label": rules.METRIC_LABELS[m]} for m in metrieken],
            "records": {m: {"value": _num(v["waarde"]), "date": pd.Timestamp(v["datum"]).isoformat()}
                        for m, v in records.items()},
            "sessions": sessies,
        }


# -------------------------------------------------------------------- core --


def _dag(tekst: str) -> date:
    try:
        d = date.fromisoformat(tekst)
    except ValueError as e:
        raise HTTPException(400, "Ongeldige datum") from e
    if d > date.today() or d < date.today() - timedelta(days=coretraining.MAX_BACKFILL_DAYS):
        raise HTTPException(400, f"Alleen de laatste {coretraining.MAX_BACKFILL_DAYS} dagen")
    return d


@app.get("/api/core")
def core_get(d: str | None = None):
    with db() as conn:
        return core_state(conn, _dag(d) if d else date.today())


@app.post("/api/core/{ex_id}")
def core_toggle(ex_id: int, body: CoreIn):
    with db() as conn:
        dag = _dag(body.date)
        if body.done:
            coretraining.log_exercise(conn, ex_id, dag)
        else:
            coretraining.unlog_exercise(conn, ex_id, dag)
        return core_state(conn, dag)


@app.post("/api/core-quick")
def core_quick(body: DateIn):
    with db() as conn:
        dag = _dag(body.date)
        coretraining.log_korte_dag(conn, dag)
        return core_state(conn, dag)


# ------------------------------------------------------------------ beheer --


def admin_state(conn) -> dict:
    impl, _ = _implements(conn)
    ex = catalog.load_exercises(conn)
    templates = []
    for t in _sets_records(catalog.load_templates(conn)):
        items = catalog.load_template_items(conn, int(t["id"]), only_active=False)
        templates.append({
            "id": int(t["id"]), "code": t["code"], "name": t["name"],
            "sort_order": int(t["sort_order"]), "is_active": bool(t["is_active"]),
            "items": [{
                "id": int(i["id"]), "exercise_id": int(i["exercise_id"]),
                "exercise_name": i["exercise_name"], "sort_order": int(i["sort_order"]),
                "is_active": bool(i["is_active"]),
                **{f"target_sets_p{p}": _num(i.get(f"target_sets_p{p}")) for p in (1, 2, 3)},
                **{f"target_reps_p{p}": _txt(i.get(f"target_reps_p{p}")) for p in (1, 2, 3)},
            } for i in _sets_records(items)],
        })
    return {
        "phase": rules.current_phase(_config()),
        "load_types": list(catalog.LOAD_TYPES),
        "implements": impl,
        "exercises": [{
            "id": int(e["id"]), "name": e["name"], "load_type": e["load_type"],
            "per_side": bool(e["per_side"]), "search_term": _txt(e.get("search_term")) or "",
            "cue": _txt(e.get("cue")) or "", "is_active": bool(e["is_active"]),
            "default_implement_id": _num(e.get("default_implement_id")),
            "track_1rm": bool(_num(e.get("track_1rm")) or 0),
        } for e in _sets_records(ex)],
        "templates": templates,
        "core_categories": list(coretraining.CATEGORIES),
        "core_settings": dict(zip(("threshold", "goal"), weekcount.settings(_config()))),
        "core": [{
            "id": int(r["id"]), "name": r["name"], "category": r["category"],
            "dosage": _txt(r.get("dosage")) or "", "search_term": _txt(r.get("search_term")) or "",
            "quick": bool(r["is_quick_day"]), "is_active": bool(r["is_active"]),
            "sort_order": int(r["sort_order"]),
        } for r in _sets_records(coretraining.load_core_exercises(conn))],
    }


@app.get("/api/admin")
def admin():
    with db() as conn:
        return admin_state(conn)


class PhaseIn(BaseModel):
    phase: int


@app.put("/api/admin/phase")
def set_phase(body: PhaseIn):
    if body.phase not in (1, 2, 3):
        raise HTTPException(400, "Fase is 1, 2 of 3")
    with _lock:
        cfg = load_config()
        cfg.setdefault("training", {})["phase"] = int(body.phase)
        save_config(cfg)
    with db() as conn:
        return admin_state(conn)


class ExerciseIn(BaseModel):
    name: str | None = None
    load_type: str | None = None
    per_side: bool | None = None
    search_term: str | None = None
    cue: str | None = None
    default_implement_id: int | None = None
    track_1rm: bool | None = None
    is_active: bool | None = None


@app.post("/api/admin/exercises")
def add_exercise(body: ExerciseIn):
    if not (body.name or "").strip() or body.load_type not in catalog.LOAD_TYPES:
        raise HTTPException(400, "Naam en type zijn verplicht")
    with db() as conn:
        eid = catalog.add_exercise(conn, body.name, body.load_type, int(bool(body.per_side)),
                                   body.search_term or "", body.cue or "",
                                   body.default_implement_id)
        if body.track_1rm:
            catalog.update_exercise(conn, eid, track_1rm=1)
        return admin_state(conn)


@app.patch("/api/admin/exercises/{ex_id}")
def patch_exercise(ex_id: int, body: ExerciseIn):
    velden = body.model_dump(exclude_unset=True)
    actief = velden.pop("is_active", None)
    if "load_type" in velden and velden["load_type"] not in catalog.LOAD_TYPES:
        raise HTTPException(400, "Onbekend type")
    for k in ("per_side", "track_1rm"):
        if k in velden:
            velden[k] = int(bool(velden[k]))
    with db() as conn:
        if velden:
            catalog.update_exercise(conn, ex_id, **velden)
        if actief is not None:
            catalog.set_exercise_active(conn, ex_id, actief)
        return admin_state(conn)


class TemplateIn(BaseModel):
    code: str | None = None
    name: str | None = None
    is_active: bool | None = None


@app.post("/api/admin/templates")
def add_template(body: TemplateIn):
    if not (body.code or "").strip() or not (body.name or "").strip():
        raise HTTPException(400, "Code en naam zijn verplicht")
    with db() as conn:
        catalog.add_template(conn, body.code, body.name)
        return admin_state(conn)


@app.patch("/api/admin/templates/{tid}")
def patch_template(tid: int, body: TemplateIn):
    velden = body.model_dump(exclude_unset=True)
    actief = velden.pop("is_active", None)
    with db() as conn:
        if velden:
            catalog.update_template(conn, tid, **velden)
        if actief is not None:
            catalog.set_template_active(conn, tid, actief)
        return admin_state(conn)


class OrderIn(BaseModel):
    ids: list[int]


@app.put("/api/admin/templates-order")
def order_templates(body: OrderIn):
    with db() as conn:
        catalog.reorder(conn, "strength_template", body.ids)
        return admin_state(conn)


@app.put("/api/admin/templates/{tid}/order")
def order_items(tid: int, body: OrderIn):
    with db() as conn:
        catalog.reorder(conn, "strength_template_item", body.ids)
        return admin_state(conn)


class ItemIn(BaseModel):
    exercise_id: int | None = None
    is_active: bool | None = None
    target_sets_p1: int | None = None
    target_reps_p1: str | None = None
    target_sets_p2: int | None = None
    target_reps_p2: str | None = None
    target_sets_p3: int | None = None
    target_reps_p3: str | None = None


@app.post("/api/admin/templates/{tid}/items")
def add_item(tid: int, body: ItemIn):
    if body.exercise_id is None:
        raise HTTPException(400, "Kies een oefening")
    velden = body.model_dump(exclude_unset=True, exclude={"exercise_id", "is_active"})
    with db() as conn:
        catalog.add_template_item(conn, tid, body.exercise_id, velden)
        return admin_state(conn)


@app.patch("/api/admin/items/{item_id}")
def patch_item(item_id: int, body: ItemIn):
    velden = body.model_dump(exclude_unset=True, exclude={"exercise_id"})
    actief = velden.pop("is_active", None)
    for k in list(velden):
        if k.startswith("target_reps") and velden[k] is not None:
            velden[k] = velden[k].strip() or None
    with db() as conn:
        if velden:
            catalog.update_template_item(conn, item_id, **velden)
        if actief is not None:
            catalog.set_template_item_active(conn, item_id, actief)
        return admin_state(conn)


class ImplementIn(BaseModel):
    name: str | None = None
    unit_weight_kg: float | None = None
    unit_count: int | None = None
    is_active: bool | None = None


@app.post("/api/admin/implements")
def add_implement(body: ImplementIn):
    if not (body.name or "").strip() or body.unit_weight_kg is None:
        raise HTTPException(400, "Naam en gewicht zijn verplicht")
    with db() as conn:
        catalog.add_implement(conn, body.name, body.unit_weight_kg, body.unit_count or 1)
        return admin_state(conn)


@app.patch("/api/admin/implements/{iid}")
def patch_implement(iid: int, body: ImplementIn):
    velden = body.model_dump(exclude_unset=True)
    actief = velden.pop("is_active", None)
    with db() as conn:
        if velden:
            catalog.update_implement(conn, iid, **velden)
        if actief is not None:
            catalog.set_implement_active(conn, iid, actief)
        return admin_state(conn)


class CoreSettingsIn(BaseModel):
    threshold: int
    goal: int


@app.put("/api/admin/core-settings")
def core_settings(body: CoreSettingsIn):
    if not (1 <= body.threshold <= 20 and 1 <= body.goal <= 7):
        raise HTTPException(400, "Drempel 1–20, weekdoel 1–7")
    with _lock:
        cfg = load_config()
        cfg.setdefault("core", {}).update(real_day_threshold=body.threshold, week_goal=body.goal)
        save_config(cfg)
    with db() as conn:
        return admin_state(conn)


class CoreExIn(BaseModel):
    name: str | None = None
    category: str | None = None
    dosage: str | None = None
    search_term: str | None = None
    quick: bool | None = None
    is_active: bool | None = None


@app.post("/api/admin/core")
def add_core(body: CoreExIn):
    if not (body.name or "").strip() or body.category not in coretraining.CATEGORIES:
        raise HTTPException(400, "Naam en categorie zijn verplicht")
    with db() as conn:
        coretraining.add_core_exercise(conn, body.name, body.category, body.dosage or "",
                                       body.search_term or "", is_quick_day=bool(body.quick))
        return admin_state(conn)


@app.patch("/api/admin/core/{ex_id}")
def patch_core(ex_id: int, body: CoreExIn):
    velden = body.model_dump(exclude_unset=True)
    actief = velden.pop("is_active", None)
    if "quick" in velden:
        velden["is_quick_day"] = velden.pop("quick")
    if "category" in velden and velden["category"] not in coretraining.CATEGORIES:
        raise HTTPException(400, "Onbekende categorie")
    with db() as conn:
        if velden:
            coretraining.update_core_exercise(conn, ex_id, **velden)
        if actief is not None:
            coretraining.set_core_exercise_active(conn, ex_id, actief)
        return admin_state(conn)


@app.put("/api/admin/core-order")
def order_core(body: OrderIn):
    with db() as conn:
        coretraining.reorder_core(conn, body.ids)
        return admin_state(conn)


@app.get("/api/export.zip")
def export_zip(van: str | None = None, tot: str | None = None):
    from tricoach import export as coach_export  # trekt anthropic mee; alleen hier nodig

    with db() as conn:
        naam, data = coach_export.build_export_zip(
            conn, _config(), date.fromisoformat(van) if van else None,
            date.fromisoformat(tot) if tot else None)
    return Response(data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{naam}"'})


@app.get("/healthz")
def healthz():
    with db() as conn:
        conn.execute("SELECT 1").fetchone()
    return {"ok": True}


# ---------------------------------------------------------------- frontend --


@app.api_route("/", methods=["GET", "HEAD"])
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.api_route("/sw.js", methods=["GET", "HEAD"])
def service_worker():
    return FileResponse(STATIC / "sw.js", media_type="text/javascript",
                        headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=STATIC), name="static")
