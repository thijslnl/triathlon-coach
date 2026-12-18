"""Query- en formatteerfuncties achter de MCP-tools.

Alles is read-only en levert compacte tekst (één regel per activiteit/dag,
CSV-achtige tabellen) — zuinig met tokens, maar volledig genoeg om mee te
coachen. Elke functie valideert haar invoer en begrenst datumbereik en
aantal rijen; een fout wordt een :class:`ToolInputError` met een korte uitleg.

Rekenwerk wordt waar het kan hergebruikt uit ``tricoach`` (zones,
normalized power, decoupling, zone-overzicht), zodat de getallen gelijk zijn
aan die in de app. Wat daar alleen via ``tricoach.storage.connect`` bereikbaar
is (die schrijft schema/migraties), wordt hier op de read-only verbinding
nagebouwd met dezelfde constanten.
"""

from __future__ import annotations

import json
import math
import re
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

from mcp_server import db, settings
from tricoach.config import load_config
from tricoach.formatting import local_time, run_cadence_spm
from tricoach.power import normalized_power, power_decoupling
from tricoach.progress import (
    ATL_TAU, CTL_TAU, SWIM_REST_HR_FALLBACK, SWIM_TRIMP_MIDWEIGHT, TRIMP_WEIGHTS,
    _banister_per_min,
)
from tricoach.sportzones import (
    bike_lthr, bike_lthr_is_estimated, ftp as athlete_ftp, hr_zone_bounds, run_lthr,
    run_lthr_source, zone_overview_text, zone_pcts,
)
from tricoach.zones import bounds_from_lthr

MAX_RANGE_DAYS = 366
MAX_LIST_ROWS = 300
MAX_SAMPLE_ROWS = 1200
DEFAULT_SAMPLE_ROWS = 240
MAX_SPLITS = 60

WELLNESS_METRICS = [
    "resting_hr", "hrv_last_night", "hrv_weekly_avg", "hrv_status",
    "hrv_baseline_low", "hrv_baseline_high", "sleep_s", "deep_s", "light_s",
    "rem_s", "awake_s", "sleep_score", "body_battery_high", "body_battery_low",
    "stress_avg", "vo2max_run", "vo2max_bike", "training_readiness",
    "readiness_level", "weight_kg", "body_fat_pct",
]
_SLEEP_COLS = {"sleep_s", "deep_s", "light_s", "rem_s", "awake_s"}

ACT_COLS = [
    "activity_key", "sport", "sub_sport", "start_time", "duration_s", "distance_m",
    "avg_hr", "max_hr", "avg_speed_ms", "avg_cadence", "total_ascent", "calories",
    "pool_length", "num_lengths", "total_strokes", "z1_s", "z2_s", "z3_s", "z4_s",
    "z5_s", "avg_power", "np_power", "avg_cadence_excl0", "max_cadence", "is_indoor",
    "power_source", "ef_watt", "p1_s", "p2_s", "p3_s", "p4_s", "p5_s", "p6_s",
    "user_note", "training_label", "wind_speed", "wind_direction", "wind_gusts",
    "temperature_c", "excluded_reason", "summary_json", "active_s", "garmin_activity_id",
    "activity_name",
]

_ABBR = {"running": "run", "cycling": "bike", "swimming": "swim",
         "walking": "walk", "transition": "T"}
_SUB_ABBR = {"virtual_activity": "virtual", "lap_swimming": "pool",
             "open_water": "openwater", "treadmill": "treadmill",
             "indoor_running": "treadmill", "generic": None}


class ToolInputError(ValueError):
    """Ongeldige invoer; de boodschap gaat naar Claude terug."""


# ------------------------------------------------------------ validatie --

def parse_date(value: str, name: str) -> date:
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError as e:
        raise ToolInputError(f"{name} must be YYYY-MM-DD, got {value!r}") from e


def parse_range(start: str, end: str | None, max_days: int = MAX_RANGE_DAYS) -> tuple[date, date]:
    s = parse_date(start, "start")
    e = parse_date(end, "end") if end else date.today()
    if e < s:
        raise ToolInputError("end is before start")
    if (e - s).days + 1 > max_days:
        raise ToolInputError(f"range too long: max {max_days} days per call")
    return s, e


def _utc_bounds(s: date, e: date) -> tuple[str, str]:
    """Lokale kalenderdagen → UTC-ISO-grenzen voor de start_time-kolom."""
    van = pd.Timestamp(s).tz_localize("Europe/Amsterdam").tz_convert("UTC")
    tot = pd.Timestamp(e + timedelta(days=1)).tz_localize("Europe/Amsterdam").tz_convert("UTC")
    return van.isoformat(), tot.isoformat()


def _sport_filter(sport: str | None) -> str | None:
    if not sport:
        return None
    s = sport.strip().lower()
    alias = {"run": "running", "bike": "cycling", "ride": "cycling", "swim": "swimming",
             "walk": "walking"}
    s = alias.get(s, s)
    if not re.fullmatch(r"[a-z_]{2,30}", s):
        raise ToolInputError("sport must be e.g. running, cycling, swimming, walking")
    return s


# ---------------------------------------------------------- formattering --

def _nan(x) -> bool:
    return x is None or (isinstance(x, float) and math.isnan(x))


def fmt_dur(seconds) -> str:
    if _nan(seconds):
        return "—"
    s = int(round(float(seconds)))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def fmt_hm(seconds) -> str:
    if _nan(seconds):
        return "—"
    m = int(round(float(seconds) / 60))
    return f"{m // 60}:{m % 60:02d}"


def _pace_km(speed_ms) -> str:
    if _nan(speed_ms) or speed_ms <= 0:
        return "—"
    s = 1000 / speed_ms
    return f"{int(s // 60)}:{int(round(s % 60)):02d}/km".replace(":60/", ":59/")


def _pace_100(speed_ms) -> str:
    if _nan(speed_ms) or speed_ms <= 0:
        return "—"
    s = 100 / speed_ms
    return f"{int(s // 60)}:{int(round(s % 60)):02d}/100m".replace(":60/", ":59/")


def speed_text(sport: str, dist, dur) -> str:
    if _nan(dist) or _nan(dur) or not dur or not dist:
        return "—"
    v = float(dist) / float(dur)
    if sport == "running" or sport == "walking":
        return _pace_km(v)
    if sport == "swimming":
        return _pace_100(v)
    return f"{v * 3.6:.1f} km/h"


def _short_id(key: str) -> str:
    return key.replace("+00:00", "")


def _num(x, nd=0):
    if _nan(x):
        return "—"
    return f"{float(x):.{nd}f}"


# ------------------------------------------------------------ belasting --

def _rest_hr(conn) -> float:
    rij = db.query(conn, "SELECT AVG(resting_hr) FROM wellness WHERE resting_hr IS NOT NULL "
                         "AND day >= date('now', '-30 days')")
    return float(rij[0][0]) if rij and rij[0][0] else float(SWIM_REST_HR_FALLBACK)


def _swim_params(conn, athlete: dict) -> tuple[float, float, float]:
    """Zelfde ijking als tricoach.progress.swim_trimp_params, op de ro-verbinding."""
    max_hr = float(athlete.get("max_hr") or 190)
    rust = min(_rest_hr(conn), max_hr - 20)
    grens = bounds_from_lthr(run_lthr(athlete), zone_pcts(athlete))[1]
    hrr = min(max((grens - rust) / (max_hr - rust), 0.05), 1.0)
    return rust, max_hr, SWIM_TRIMP_MIDWEIGHT / _banister_per_min(hrr)


def trimp(row: dict, swim_params) -> float:
    """TRIMP per sessie, identiek aan tricoach.progress.trimp_per_session."""
    if row.get("sport") == "swimming" and not _nan(row.get("avg_hr")):
        rust, max_hr, factor = swim_params
        actief = row.get("active_s")
        minuten = (actief if not _nan(actief) and actief > 0 else row.get("duration_s") or 0) / 60
        hrr = min(max((row["avg_hr"] - rust) / (max_hr - rust), 0.0), 1.0)
        return float(minuten * hrr * 0.64 * math.exp(1.92 * hrr) * factor)
    return float(sum((row.get(c) or 0) / 60 * w for c, w in TRIMP_WEIGHTS.items()))


def bike_load(row: dict, ftp: float | None) -> dict:
    """IF, TSS en VI voor een rit met vermogen (Coggan)."""
    np_w = row.get("np_power")
    if _nan(np_w) or not ftp:
        return {}
    dur = row.get("active_s") if not _nan(row.get("active_s")) else row.get("duration_s")
    if_ = float(np_w) / float(ftp)
    out = {"IF": if_, "TSS": float(dur or 0) * float(np_w) * if_ / (float(ftp) * 3600) * 100}
    if not _nan(row.get("avg_power")) and row["avg_power"]:
        out["VI"] = float(np_w) / float(row["avg_power"])
    return out


# --------------------------------------------------------------- laden --

def _acts(conn, where: str, params=()) -> list[dict]:
    rows = db.query(conn, f"SELECT {','.join(ACT_COLS)} FROM activities "
                          f"WHERE deleted_at IS NULL AND {where} ORDER BY start_time", params)
    return [dict(zip(ACT_COLS, r)) for r in rows]


def _find_activity(conn, ident: str) -> dict:
    ident = (ident or "").strip()
    if not ident or len(ident) > 40 or not re.fullmatch(r"[0-9T:\-+Z ]+", ident):
        raise ToolInputError("id must be an activity id from list_activities "
                             "(e.g. 2026-05-12T18:00:00) or a Garmin activity id")
    if ident.isdigit():
        rows = _acts(conn, "garmin_activity_id = ? AND sport != 'transition'", (ident,))
    else:
        rows = _acts(conn, "activity_key LIKE ?", (ident.replace("Z", "").replace(" ", "T") + "%",))
    if not rows:
        raise ToolInputError(f"no activity found for id {ident!r}")
    return rows[0]


def _records(conn, key: str) -> pd.DataFrame:
    rows = db.query(conn, "SELECT timestamp, heart_rate, speed_ms, distance_m, cadence, "
                          "power, altitude_m FROM records WHERE activity_key = ? "
                          "ORDER BY timestamp", (key,))
    df = pd.DataFrame(rows, columns=["timestamp", "heart_rate", "speed_ms", "distance_m",
                                     "cadence", "power", "altitude_m"])
    if not df.empty:
        df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True, format="ISO8601")
    return df


# =========================================================== de tools ==

def athlete_profile(include_goals_document: bool = False) -> str:
    config = load_config()
    a = config.get("athlete") or {}
    regels = ["# Athlete profile (from coach app settings)"]
    regels.append(f"max HR {a.get('max_hr', '—')} bpm")
    bron = run_lthr_source(a)
    regels.append(f"run LTHR {run_lthr(a)} bpm" + (f" (source: {bron})" if bron else ""))
    regels.append(f"bike LTHR {bike_lthr(a)} bpm" + (" (estimated from run LTHR)" if bike_lthr_is_estimated(a) else ""))
    f = athlete_ftp(a)
    regels.append(f"FTP {f:.0f} W" if f else "FTP unknown")
    for sport in ("running", "cycling"):
        b = hr_zone_bounds(a, sport)
        if b:
            regels.append(f"{sport} HR zone lower bounds Z2..Z5: {', '.join(map(str, b))} bpm")
    regels.append("")
    regels.append(zone_overview_text(a))
    for k, label in (("training_days", "training days"), ("session_time", "session time")):
        if a.get(k):
            regels.append(f"{label}: {a[k]}")
    fase = (config.get("training") or {}).get("phase")
    if fase is not None:
        regels.append(f"training phase: {fase}")
    races = config.get("races") or []
    if races:
        regels.append("\n## Races (config)")
        for r in races:
            regels.append(f"- {r.get('date')} {r.get('name')}: {r.get('distances') or ''} "
                          f"goal: {r.get('goal') or '—'} target: {r.get('target_time') or '—'}")
    with db.readonly() as conn:
        w = db.query(conn, "SELECT day, weight_kg FROM wellness WHERE weight_kg IS NOT NULL "
                           "ORDER BY day DESC LIMIT 1")
        if not w:
            w = db.query(conn, "SELECT measured_on, weight_kg FROM body_composition "
                               "WHERE weight_kg IS NOT NULL ORDER BY measured_on DESC LIMIT 1")
        if w:
            regels.append(f"\nlatest weight {w[0][1]:.1f} kg ({w[0][0]})")
        v = db.query(conn, "SELECT day, vo2max_run, vo2max_bike FROM wellness "
                           "WHERE vo2max_run IS NOT NULL OR vo2max_bike IS NOT NULL "
                           "ORDER BY day DESC LIMIT 1")
        if v:
            regels.append(f"latest VO2max run {_num(v[0][1], 1)} bike {_num(v[0][2], 1)} ({v[0][0]})")
    doelen = settings.MEMORY_DIR / "doelen.md"
    if doelen.exists():
        tekst = doelen.read_text(encoding="utf-8")
        if include_goals_document:
            regels.append("\n## Goals document (doelen.md)\n" + tekst[:20000])
        else:
            m = re.search(r"## Doelraces.*?(?=\n## )", tekst, re.S)
            if m:
                regels.append("\n## Goal races (from doelen.md)\n" + m.group(0)[:3000])
            regels.append("\n(Full goals/preferences document: call again with "
                          "include_goals_document=true.)")
    return "\n".join(regels)


def list_activities(start: str, end: str | None = None, sport: str | None = None,
                    limit: int = 200) -> str:
    s, e = parse_range(start, end)
    sport = _sport_filter(sport)
    limit = max(1, min(int(limit or 200), MAX_LIST_ROWS))
    van, tot = _utc_bounds(s, e)
    where, params = "start_time >= ? AND start_time < ?", [van, tot]
    if sport:
        where += " AND sport = ?"
        params.append(sport)
    elif True:
        where += " AND sport != 'transition'"
    config = load_config()
    a = config.get("athlete") or {}
    ftp = athlete_ftp(a)
    with db.readonly() as conn:
        rows = _acts(conn, where, params)
        sp = _swim_params(conn, a)
    if not rows:
        return f"No activities {s}..{e}" + (f" for {sport}" if sport else "") + "."
    afgekapt = len(rows) > limit
    rows = rows[-limit:] if afgekapt else rows
    uit = [f"{len(rows)} activities {s}..{e} (local time; id | when | sport | moving time | "
           "distance | pace/speed | avg HR | power/load | TRIMP | flags)"]
    if afgekapt:
        uit.append(f"(truncated to the most recent {limit}; narrow the range for older ones)")
    for r in rows:
        t = local_time(r["start_time"])
        sub = _SUB_ABBR.get(r["sub_sport"], r["sub_sport"])
        sp_txt = _ABBR.get(r["sport"], r["sport"]) + (f"/{sub}" if sub else "")
        dur = r["active_s"] if not _nan(r["active_s"]) else r["duration_s"]
        dist = f"{(r['distance_m'] or 0) / 1000:.2f} km" if r["distance_m"] else "—"
        power = ""
        if not _nan(r["np_power"]):
            bl = bike_load(r, ftp)
            power = f"{_num(r['avg_power'])}W NP{_num(r['np_power'])}"
            if bl:
                power += f" IF{bl['IF']:.2f} TSS{bl['TSS']:.0f}"
        flags = [x for x in (
            "indoor" if r["is_indoor"] else None,
            r["excluded_reason"],
            f"label:{r['training_label']}" if r["training_label"] else None,
            "note" if r["user_note"] else None) if x]
        uit.append(" | ".join([
            _short_id(r["activity_key"]), f"{t:%a %d-%m %H:%M}", sp_txt, fmt_dur(dur), dist,
            speed_text(r["sport"], r["distance_m"], dur),
            f"HR{_num(r['avg_hr'])}" if not _nan(r["avg_hr"]) else "HR—",
            power or "—", f"{trimp(r, sp):.0f}", ",".join(flags) or "-"]))
    return "\n".join(uit)


def _splits(df: pd.DataFrame, step_m: float, sport: str) -> list[str]:
    d = df.dropna(subset=["distance_m"])
    if d.empty or d["distance_m"].max() < step_m:
        return []
    dist = d["distance_m"].to_numpy(float)
    t = (d["timestamp"] - d["timestamp"].iloc[0]).dt.total_seconds().to_numpy(float)
    # Monotoon maken (GPS-ruis) voor de interpolatie.
    dist = np.maximum.accumulate(dist)
    grenzen = np.arange(step_m, dist[-1] + 1e-6, step_m)[:MAX_SPLITS]
    tijden = np.interp(grenzen, dist, t)
    uit, vorig_t, vorig_d = [], 0.0, 0.0
    for i, (g, tg) in enumerate(zip(grenzen, tijden), 1):
        mask = (t > vorig_t) & (t <= tg)
        hr = d["heart_rate"].to_numpy(float)[mask]
        pw = d["power"].to_numpy(float)[mask]
        dur = tg - vorig_t
        tempo = speed_text(sport, g - vorig_d, dur)
        regel = f"{g / 1000:g} km {fmt_dur(dur)} {tempo} HR{_num(np.nanmean(hr) if hr.size and not np.all(np.isnan(hr)) else None)}"
        if pw.size and not np.all(np.isnan(pw)):
            regel += f" {np.nanmean(pw):.0f}W"
        uit.append(regel)
        vorig_t, vorig_d = tg, g
    rest = dist[-1] - vorig_d
    if rest > step_m * 0.1 and len(grenzen) < MAX_SPLITS:
        dur = t[-1] - vorig_t
        uit.append(f"+{rest / 1000:.2f} km {fmt_dur(dur)} {speed_text(sport, rest, dur)}")
    return uit


def _run_decoupling(df: pd.DataFrame) -> float | None:
    """Pa:HR — snelheid/HR van de 2e helft t.o.v. de 1e, in % (positief = drift)."""
    d = df.dropna(subset=["speed_ms", "heart_rate"])
    d = d[(d["speed_ms"] > 0.5) & (d["heart_rate"] > 0)]
    if len(d) < 1200:
        return None
    mid = d["timestamp"].iloc[0] + (d["timestamp"].iloc[-1] - d["timestamp"].iloc[0]) / 2
    h1, h2 = d[d["timestamp"] <= mid], d[d["timestamp"] > mid]
    ef1 = h1["speed_ms"].mean() / h1["heart_rate"].mean()
    ef2 = h2["speed_ms"].mean() / h2["heart_rate"].mean()
    return float((ef1 - ef2) / ef1 * 100) if ef1 > 0 else None


def _swim_blocks(conn, key: str, pool: float | None) -> list[str]:
    rows = db.query(conn, "SELECT total_timer_time, total_strokes, swim_stroke FROM lengths "
                          "WHERE activity_key = ? ORDER BY timestamp", (key,))
    if not rows or not pool:
        return []
    per = max(1, round(100 / pool))
    uit, slagen = [], {}
    for i in range(0, len(rows), per):
        blok = rows[i:i + per]
        tijd = sum(r[0] or 0 for r in blok)
        n = sum(r[1] or 0 for r in blok)
        for r in blok:
            slagen[r[2] or "?"] = slagen.get(r[2] or "?", 0) + 1
        afstand = len(blok) * pool
        uit.append(f"{(i // per) + 1}: {afstand:.0f}m {fmt_dur(tijd)} "
                   f"{_pace_100(afstand / tijd) if tijd else '—'} strokes{n}")
        if len(uit) >= MAX_SPLITS:
            uit.append("(truncated)")
            break
    mix = ", ".join(f"{k} {v}" for k, v in sorted(slagen.items(), key=lambda x: -x[1]))
    return [f"lengths per stroke: {mix}"] + uit


def get_activity(activity_id: str) -> str:
    config = load_config()
    a = config.get("athlete") or {}
    ftp = athlete_ftp(a)
    with db.readonly() as conn:
        r = _find_activity(conn, activity_id)
        df = _records(conn, r["activity_key"])
        sp = _swim_params(conn, a)
        combo = db.query(conn, "SELECT c.combo_id, c.status, m.positie FROM combo_members m "
                               "JOIN combos c USING(combo_id) WHERE m.activity_key = ? "
                               "AND c.status != 'losgemaakt'", (r["activity_key"],))
        fb = db.query(conn, "SELECT count(*) FROM session_feedback WHERE activity_key = ?",
                      (r["activity_key"],))
        swim = _swim_blocks(conn, r["activity_key"], r["pool_length"]) if r["sport"] == "swimming" else []
    summ = json.loads(r["summary_json"] or "{}")
    sport = r["sport"]
    t = local_time(r["start_time"])
    dur = r["active_s"] if not _nan(r["active_s"]) else r["duration_s"]
    L = [f"# {sport}/{r['sub_sport'] or '-'} {t:%A %Y-%m-%d %H:%M} (id {_short_id(r['activity_key'])}, "
         f"garmin {r['garmin_activity_id'] or '—'})"
         + (f" — \"{r['activity_name']}\"" if r["activity_name"] else "")]
    L.append(f"time: moving {fmt_dur(dur)} | timer {fmt_dur(r['duration_s'])} | elapsed "
             f"{fmt_dur(summ.get('total_elapsed_time'))}")
    if r["distance_m"]:
        L.append(f"distance {r['distance_m'] / 1000:.2f} km | avg {speed_text(sport, r['distance_m'], dur)}"
                 + (f" | ascent {r['total_ascent']:.0f} m" if not _nan(r["total_ascent"]) else ""))
    L.append(f"HR avg {_num(r['avg_hr'])} max {_num(r['max_hr'])} | kcal {_num(r['calories'])} | "
             f"TRIMP {trimp(r, sp):.0f}")
    zones = [r[f"z{i}_s"] for i in range(1, 6)]
    if any(z for z in zones if not _nan(z)):
        tot = sum(z or 0 for z in zones) or 1
        bounds = hr_zone_bounds(a, sport)
        L.append("HR zones (min, %): " + " ".join(
            f"Z{i}:{(z or 0) / 60:.0f}({(z or 0) / tot * 100:.0f}%)" for i, z in enumerate(zones, 1))
            + (f" | Z2..Z5 from {bounds} bpm" if bounds else ""))
    if sport == "cycling":
        if not _nan(r["np_power"]):
            bl = bike_load(r, ftp)
            L.append(f"power avg {_num(r['avg_power'])} W NP {_num(r['np_power'])} W"
                     + (f" | IF {bl['IF']:.2f} TSS {bl['TSS']:.0f}" if bl else "")
                     + (f" VI {bl['VI']:.2f}" if bl.get("VI") else "")
                     + (f" | EF {r['ef_watt']:.2f} W/bpm" if not _nan(r["ef_watt"]) else "")
                     + f" | FTP used {ftp:.0f} W" if ftp else "")
            pz = [r[f"p{i}_s"] for i in range(1, 7)]
            if any(p for p in pz if not _nan(p)):
                L.append("power zones (min): " + " ".join(
                    f"P{i}:{(p or 0) / 60:.0f}" for i, p in enumerate(pz, 1)))
            dec = power_decoupling(df) if not df.empty else None
            if dec is not None:
                L.append(f"decoupling Pw:HR {dec:+.1f}%")
        L.append(f"cadence avg {_num(r['avg_cadence_excl0'] or r['avg_cadence'])} max "
                 f"{_num(r['max_cadence'])} rpm | indoor {'yes' if r['is_indoor'] else 'no'}"
                 + (f" | power source {r['power_source']}" if r["power_source"] else ""))
    if sport == "running":
        spm = run_cadence_spm(summ.get("avg_running_cadence") or r["avg_cadence"])
        extra = [f"cadence {spm:.0f} spm" if spm else None]
        for k, lab, f_ in (("avg_stance_time", "GCT", "{:.0f} ms"),
                           ("avg_vertical_oscillation", "VO", "{:.1f} mm"),
                           ("avg_step_length", "step", "{:.0f} mm"),
                           ("avg_power", "power", "{:.0f} W")):
            if summ.get(k) is not None:
                extra.append(f"{lab} " + f_.format(summ[k]))
        L.append(" | ".join(x for x in extra if x))
        dec = _run_decoupling(df) if not df.empty else None
        if dec is not None:
            L.append(f"decoupling Pa:HR {dec:+.1f}%")
    if not _nan(r["wind_speed"]) or not _nan(r["temperature_c"]):
        L.append(f"weather: wind {_num(r['wind_speed'])} km/h from {_num(r['wind_direction'])}°"
                 f" gusts {_num(r['wind_gusts'])} | temp {_num(r['temperature_c'], 1)} °C")
    meta = []
    if r["training_label"]:
        meta.append(f"label: {r['training_label']}")
    if r["excluded_reason"]:
        meta.append(f"excluded from trends: {r['excluded_reason']}")
    if sport == "running" and r["is_indoor"]:
        meta.append("treadmill: pace/distance are a watch estimate (or belt "
                    "setting), not comparable to outdoor GPS pace; no wind/elevation")
    if combo:
        meta.append(f"part of brick/triathlon combo #{combo[0][0]} ({combo[0][1]}), leg {combo[0][2]}")
    meta.append(f"coach feedback stored: {'yes' if fb and fb[0][0] else 'no'}")
    L.append(" | ".join(meta))
    if r["user_note"]:
        L.append(f"athlete note: {r['user_note'][:500]}")
    if sport == "running" and not df.empty:
        s = _splits(df, 1000, sport)
        if s:
            L.append("\n## splits per km\n" + "\n".join(s))
    elif sport == "cycling" and not df.empty and not r["is_indoor"]:
        s = _splits(df, 5000, sport)
        if s:
            L.append("\n## splits per 5 km\n" + "\n".join(s))
    elif sport == "cycling" and not df.empty:
        s = _time_splits(df, 600)
        if s:
            L.append("\n## splits per 10 min\n" + "\n".join(s))
    if swim:
        L.append("\n## swim per 100 m (pool lengths)\n" + "\n".join(swim))
    return "\n".join(L)


def _time_splits(df: pd.DataFrame, step_s: int) -> list[str]:
    d = df.copy()
    d["t"] = (d["timestamp"] - d["timestamp"].iloc[0]).dt.total_seconds()
    d["blok"] = (d["t"] // step_s).astype(int)
    uit = []
    for b, g in d.groupby("blok"):
        if len(uit) >= MAX_SPLITS:
            break
        uit.append(f"{b * step_s // 60}-{(b + 1) * step_s // 60} min HR{_num(g['heart_rate'].mean())}"
                   f" {_num(g['power'].mean())}W cad{_num(g['cadence'].mean())}")
    return uit


def get_activity_samples(activity_id: str, from_sec: int | None = None,
                         to_sec: int | None = None, resolution: int | None = None) -> str:
    with db.readonly() as conn:
        r = _find_activity(conn, activity_id)
        df = _records(conn, r["activity_key"])
    if df.empty:
        return "No per-second samples stored for this activity."
    df["t"] = (df["timestamp"] - df["timestamp"].iloc[0]).dt.total_seconds().round().astype(int)
    lo = max(0, int(from_sec or 0))
    hi = int(to_sec) if to_sec is not None else int(df["t"].iloc[-1])
    if hi <= lo:
        raise ToolInputError("to_sec must be greater than from_sec")
    df = df[(df["t"] >= lo) & (df["t"] <= hi)]
    if df.empty:
        return "No samples in that window."
    span = hi - lo + 1
    if resolution is None:
        venster = from_sec is not None or to_sec is not None
        resolution = 1 if venster and span <= MAX_SAMPLE_ROWS else max(1, math.ceil(span / DEFAULT_SAMPLE_ROWS))
    resolution = max(int(resolution), math.ceil(span / MAX_SAMPLE_ROWS), 1)
    df = df.assign(b=(df["t"] - lo) // resolution)
    agg = df.groupby("b").agg(t=("t", "first"), hr=("heart_rate", "mean"),
                              v=("speed_ms", "mean"), p=("power", "mean"),
                              cad=("cadence", "mean"), alt=("altitude_m", "mean"),
                              dist=("distance_m", "max"))
    cols = [("t", "t_s", 0), ("hr", "hr", 0), ("v", "speed_kmh", 1), ("p", "power_w", 0),
            ("cad", "cadence", 0), ("alt", "alt_m", 0), ("dist", "dist_m", 0)]
    cols = [c for c in cols if agg[c[0]].notna().any()]
    uit = [f"# samples {r['sport']} {_short_id(r['activity_key'])}: {lo}-{hi}s, "
           f"{resolution}s buckets (means), {len(agg)} rows. Run cadence is per leg (x2 = spm).",
           ",".join(c[1] for c in cols)]
    for _, row in agg.iterrows():
        vals = []
        for k, _, nd in cols:
            x = row[k]
            if k == "v" and not pd.isna(x):
                x = x * 3.6
            vals.append("" if pd.isna(x) else f"{x:.{nd}f}")
        uit.append(",".join(vals))
    return "\n".join(uit)


def get_wellness(start: str, end: str | None = None, metrics: list[str] | None = None) -> str:
    s, e = parse_range(start, end)
    if metrics:
        onbekend = [m for m in metrics if m not in WELLNESS_METRICS]
        if onbekend:
            raise ToolInputError(f"unknown metrics {onbekend}; choose from {WELLNESS_METRICS}")
        cols = list(dict.fromkeys(metrics))
    else:
        cols = WELLNESS_METRICS
    with db.readonly() as conn:
        rows = db.query(conn, f"SELECT day, {','.join(cols)} FROM wellness "
                              "WHERE day BETWEEN ? AND ? ORDER BY day",
                        (s.isoformat(), e.isoformat()))
    if not rows:
        return f"No wellness data {s}..{e}."
    # Kolommen die over het hele bereik leeg zijn weglaten.
    gevuld = [i for i, c in enumerate(cols) if any(r[i + 1] is not None for r in rows)]
    kop = ["day"] + [cols[i] + ("_hm" if cols[i] in _SLEEP_COLS else "") for i in gevuld]
    uit = [f"# wellness {s}..{e}, {len(rows)} days (Garmin; sleep as h:mm, HRV ms, weight kg). "
           "Day-to-day noise is large: judge 7-day trends.", ",".join(kop)]
    for r in rows:
        vals = [r[0]]
        for i in gevuld:
            x = r[i + 1]
            c = cols[i]
            if x is None:
                vals.append("")
            elif c in _SLEEP_COLS:
                vals.append(fmt_hm(x))
            elif isinstance(x, float):
                vals.append(f"{x:.1f}" if c in ("vo2max_run", "vo2max_bike", "weight_kg", "body_fat_pct") else f"{x:.0f}")
            else:
                vals.append(str(x))
        uit.append(",".join(vals))
    return "\n".join(uit)


def _period(t: pd.Timestamp, gran: str) -> str:
    if gran == "day":
        return f"{t:%Y-%m-%d}"
    if gran == "month":
        return f"{t:%Y-%m}"
    iso = t.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def get_training_summary(start: str, end: str | None = None, granularity: str = "week") -> str:
    gran = (granularity or "week").lower()
    if gran not in ("day", "week", "month"):
        raise ToolInputError("granularity must be day, week or month")
    s, e = parse_range(start, end, max_days=120 if gran == "day" else MAX_RANGE_DAYS)
    config = load_config()
    a = config.get("athlete") or {}
    ftp = athlete_ftp(a)
    with db.readonly() as conn:
        alle = _acts(conn, "sport != 'transition'")
        sp = _swim_params(conn, a)
        kracht = db.query(conn, "SELECT started_at FROM strength_workout WHERE deleted_at IS NULL "
                                "AND completed_at IS NOT NULL AND date(started_at) BETWEEN ? AND ?",
                          (s.isoformat(), e.isoformat()))
    if not alle:
        return "No activities."
    # CTL/ATL over de hele geschiedenis (zelfde model als de app).
    per_dag: dict[date, float] = {}
    for r in alle:
        d = local_time(r["start_time"]).date()
        per_dag[d] = per_dag.get(d, 0.0) + trimp(r, sp)
    eerste = min(per_dag)
    k_ctl, k_atl = 1 - math.exp(-1 / CTL_TAU), 1 - math.exp(-1 / ATL_TAU)
    c = at = 0.0
    curve: dict[date, tuple[float, float]] = {}
    d = eerste
    while d <= e:
        v = per_dag.get(d, 0.0)
        c += (v - c) * k_ctl
        at += (v - at) * k_atl
        curve[d] = (c, at)
        d += timedelta(days=1)

    perioden: dict[str, dict] = {}
    for r in alle:
        t = local_time(r["start_time"])
        if not (s <= t.date() <= e):
            continue
        p = perioden.setdefault(_period(t, gran), {"sport": {}, "trimp": 0.0, "end": t.date()})
        p["end"] = max(p["end"], t.date())
        sport = "transport" if r["excluded_reason"] == "transport" else r["sport"]
        x = p["sport"].setdefault(sport, {"n": 0, "s": 0.0, "m": 0.0, "tss": 0.0})
        dur = r["active_s"] if not _nan(r["active_s"]) else (r["duration_s"] or 0)
        x["n"] += 1
        x["s"] += dur or 0
        x["m"] += r["distance_m"] or 0
        x["tss"] += bike_load(r, ftp).get("TSS", 0.0) if sport == "cycling" else 0.0
        p["trimp"] += trimp(r, sp)
    for (st,) in kracht:
        t = local_time(pd.Timestamp(st).tz_localize("Europe/Amsterdam")
                       if pd.Timestamp(st).tzinfo is None else st)
        p = perioden.setdefault(_period(t, gran), {"sport": {}, "trimp": 0.0, "end": t.date()})
        p["strength"] = p.get("strength", 0) + 1

    uit = [f"# training summary {s}..{e} per {gran} (moving time h:mm, km; TRIMP = HR-zone load; "
           "TSS only for rides with power; CTL/ATL/TSB at period end; transport rides count in "
           "volume but not as training)"]
    for k in sorted(perioden):
        p = perioden[k]
        tot_s = sum(x["s"] for x in p["sport"].values())
        delen = []
        for sport in sorted(p["sport"], key=lambda z: ["running", "cycling", "swimming"].index(z)
                            if z in ("running", "cycling", "swimming") else 9):
            x = p["sport"][sport]
            deel = f"{_ABBR.get(sport, sport)} {x['n']}x {fmt_hm(x['s'])} {x['m'] / 1000:.1f}km"
            if x["tss"]:
                deel += f" TSS{x['tss']:.0f}"
            delen.append(deel)
        if p.get("strength"):
            delen.append(f"strength {p['strength']}x")
        einde = min(p["end"] if gran == "day" else _period_end(k, gran), e)
        ctl, atl = curve.get(einde, (float("nan"), float("nan")))
        uit.append(f"{k}: total {fmt_hm(tot_s)} TRIMP {p['trimp']:.0f} | " + " | ".join(delen)
                   + f" | CTL {ctl:.0f} ATL {atl:.0f} TSB {ctl - atl:+.0f}")
    if len(uit) == 1:
        uit.append("No activities in range.")
    return "\n".join(uit)


def _period_end(key: str, gran: str) -> date:
    if gran == "month":
        j, m = map(int, key.split("-"))
        return (date(j + (m == 12), m % 12 + 1, 1) - timedelta(days=1))
    j, w = key.split("-W")
    return date.fromisocalendar(int(j), int(w), 7)


def get_strength_sessions(start: str, end: str | None = None) -> str:
    s, e = parse_range(start, end)
    with db.readonly() as conn:
        ws = db.query(conn, "SELECT id, template_code_snapshot, phase, started_at, completed_at, "
                            "legs_feel, session_rpe, is_deload, notes FROM strength_workout "
                            "WHERE deleted_at IS NULL AND date(started_at) BETWEEN ? AND ? "
                            "ORDER BY started_at", (s.isoformat(), e.isoformat()))
        sets = {}
        if ws:
            ids = [w[0] for w in ws]
            q = ",".join("?" * len(ids))
            for row in db.query(conn, f"SELECT workout_id, exercise_name_snapshot, reps, weight_kg, "
                                      f"total_load_kg, seconds, meters, side, rpe, is_warmup, "
                                      f"implement_name_snapshot FROM strength_set "
                                      f"WHERE workout_id IN ({q}) ORDER BY workout_id, id", ids):
                sets.setdefault(row[0], []).append(row[1:])
        core = db.query(conn, "SELECT log_date, count(*) FROM core_log WHERE log_date BETWEEN ? AND ? "
                              "GROUP BY log_date ORDER BY log_date", (s.isoformat(), e.isoformat()))
    if not ws and not core:
        return f"No strength or core sessions {s}..{e}."
    uit = [f"# strength sessions {s}..{e}: {len(ws)} (sets as reps x kg; warm-up sets omitted)"]
    for wid, code, fase, start_at, klaar, benen, rpe, deload, notes in ws:
        kop = f"\n## {start_at[:16].replace('T', ' ')} {code} (phase {fase})"
        kop += f" RPE {rpe:g}" if rpe is not None else ""
        kop += f" legs {benen}/5" if benen is not None else ""
        kop += " deload" if deload else ""
        kop += "" if klaar else " (not completed)"
        uit.append(kop)
        per_oef: dict[str, list[str]] = {}
        for naam, reps, kg, load, sec, m, side, srpe, warm, impl in sets.get(wid, []):
            if warm:
                continue
            gewicht = load if load is not None else kg
            if reps is not None:
                t = f"{reps}" + (f"x{gewicht:g}" if gewicht else "")
            elif sec is not None:
                t = f"{sec}s" + (f"@{gewicht:g}" if gewicht else "")
            elif m is not None:
                t = f"{m:g}m" + (f"@{gewicht:g}" if gewicht else "")
            else:
                t = "?"
            if side and side != "both":
                t += f"({side[0]})"
            if srpe is not None:
                t += f" rpe{srpe:g}"
            per_oef.setdefault(naam + (f" [{impl}]" if impl else ""), []).append(t)
        for naam, lijst in per_oef.items():
            uit.append(f"- {naam}: {', '.join(lijst)}")
        if notes:
            uit.append(f"  note: {notes[:300]}")
    if core:
        uit.append("\n## core exercises logged per day: " +
                   ", ".join(f"{d} {n}" for d, n in core))
    return "\n".join(uit)
