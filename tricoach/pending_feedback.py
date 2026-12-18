"""Wachtrij voor coach-feedback op sessies die de periodieke Garmin-sync binnenhaalde.

De sync via ``tricoach.garmin_cli`` draait zonder gebruiker: hij importeert een
sessie volledig (archief, trainingslog, observatie, wind), maar de
coach-feedback en de transport-vraag ("was dit een boodschappenritje?") horen
bij het moment dat de atleet de app opent. Daarom zet de sync nieuwe sessies
in ``garmin_pending_feedback``; de app pakt ze bij het laden op via
:func:`rebuild` — de sessie wordt opnieuw uit het gearchiveerde origineel
geparst, zodat de feedback exact dezelfde invoer krijgt als bij een
handmatige upload.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from tricoach.config import PROJECT_ROOT
from tricoach.fit_parser import parse_fit
from tricoach.importer import ImportResult
from tricoach.sportzones import hr_zone_bounds
from tricoach.weather import WindData
from tricoach.zones import time_in_zones


def load(conn: sqlite3.Connection) -> list[dict]:
    """Openstaande items, oudste eerst. Lege lijst als de tabel nog niet bestaat."""
    try:
        rows = conn.execute(
            "SELECT activity_key, garmin_id, observation, wind_json, "
            "transport_suggested FROM garmin_pending_feedback ORDER BY activity_key"
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [dict(zip(("activity_key", "garmin_id", "observation", "wind_json",
                      "transport_suggested"), r)) for r in rows]


def drop(conn: sqlite3.Connection, activity_key: str) -> None:
    conn.execute("DELETE FROM garmin_pending_feedback WHERE activity_key = ?",
                 (activity_key,))
    conn.commit()


def rebuild(conn: sqlite3.Connection, config: dict, item: dict) -> ImportResult | None:
    """Zet een wachtrij-item terug om naar een :class:`ImportResult`, zoals de
    import het had opgeleverd. None als de sessie inmiddels verwijderd is,
    al feedback heeft of het origineel ontbreekt (dan valt er niets te doen)."""
    key = item["activity_key"]
    row = conn.execute(
        "SELECT archived_path, deleted_at, user_note, training_label, excluded_reason "
        "FROM activities WHERE activity_key = ?", (key,)).fetchone()
    if row is None:
        return None
    archived, deleted_at, note, label, excluded = row
    if deleted_at or excluded:
        return None  # verwijderd, of al als transport/wissel gemarkeerd
    try:
        if conn.execute("SELECT 1 FROM session_feedback WHERE activity_key = ? LIMIT 1",
                        (key,)).fetchone():
            return None
    except sqlite3.OperationalError:
        pass
    if not archived:
        return None
    pad = Path(archived)
    pad = pad if pad.is_absolute() else PROJECT_ROOT / pad
    if not pad.exists():
        return None
    with open(pad, "rb") as f:
        acts = [a for a in parse_fit(f, pad.name) if a.activity_key == key]
    if not acts:
        return None
    act = acts[0]
    bounds = hr_zone_bounds(config["athlete"], act.sport)
    tiz = time_in_zones(act.records, bounds) if not act.records.empty else {}
    wind = None
    if item.get("wind_json"):
        try:
            wind = WindData(**json.loads(item["wind_json"]))
        except (TypeError, ValueError):
            wind = None
    return ImportResult(
        act, "nieuw", tiz=tiz, observation=item.get("observation"),
        user_note=note, training_label=label, wind=wind,
        transport_suggested=bool(item.get("transport_suggested")),
        archived=archived,
    )
