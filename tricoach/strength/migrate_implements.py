"""Migratie naar implements + doel-snapshots (28-09-2026).

Vult voor alle bestaande sets zonder ``implement_id``: het implement, de
naam-/leeggewichtsnapshot, ``plates_kg`` en ``total_load_kg`` (en
``weight_kg`` = totaal, zodat de oude CSV-export klopt). Workouts zonder
``targets_snapshot`` krijgen de doelen uit het huidige sjabloon voor hun fase
(een reconstructie — vanaf nu worden ze bij het starten vastgelegd), en hun
sets de bijbehorende ``target_*_snapshot``.

**Generieke regel.** Implement = de standaard van de oefening. Sinds de
stangkeuze is het gelogde ``weight_kg`` het totaal, dus
``plates_kg = weight_kg / unit_count − unit_weight_kg`` (leeg = 0).

**Uitzonderingen** (:data:`OVERRIDES`): sets waarvan je weet dat de generieke
regel niet klopt, bijvoorbeeld omdat je alleen de schijven invulde. Standaard
leeg; vul ze zelf in vóór het draaien.

Draaien vanuit de projectroot::

    python -m tricoach.strength.migrate_implements --dry-run   # alleen tonen
    python -m tricoach.strength.migrate_implements             # uitvoeren

Maakt eerst een backup (``tricoach.backup``), voert alles in één transactie
uit en schrijft een logbestand met elke gewijzigde rij naast de backups.
Idempotent: alleen sets zonder ``implement_id`` worden aangeraakt.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import datetime

from tricoach.strength import catalog, store
from tricoach.strength.rules import total_load

LOGGED = "logged"  # plates_kg = het gelogde weight_kg (dat waren de schijven)

# (datum, oefeningnaam) -> (implementnaam, plates_kg of LOGGED)
# Bijvoorbeeld: ("2026-01-05", "Deadlift"): ("Lange halterstang", LOGGED)
OVERRIDES: dict[tuple[str, str], tuple[str, float | str]] = {}


def migrate(conn: sqlite3.Connection, dry_run: bool = False) -> list[dict]:
    """Voer de migratie uit (of simuleer met ``dry_run``). Geeft per set een
    dict met oud/nieuw terug."""
    store.ensure_tables(conn)
    impl = {r["name"]: r for r in catalog.load_implements(conn).to_dict("records")}
    impl_by_id = {r["id"]: r for r in impl.values()}
    geen = impl[catalog.GEEN_IMPLEMENT]

    # Doel-snapshots per workout (alleen waar die nog ontbreken).
    workouts = conn.execute(
        "SELECT id, template_id, phase, targets_snapshot FROM strength_workout").fetchall()
    doelen: dict[int, dict] = {}
    nieuwe_snapshots: dict[int, str] = {}
    for wid, tid, fase, snap in workouts:
        if snap:
            doelen[wid] = json.loads(snap)
        else:
            doelen[wid] = store.template_targets(conn, tid, int(fase))
            nieuwe_snapshots[wid] = json.dumps(doelen[wid])

    rijen = conn.execute(
        "SELECT s.id, s.workout_id, substr(w.started_at, 1, 10), s.exercise_id, "
        "s.exercise_name_snapshot, s.is_warmup, s.weight_kg, e.default_implement_id "
        "FROM strength_set s JOIN strength_workout w ON w.id = s.workout_id "
        "LEFT JOIN strength_exercise e ON e.id = s.exercise_id "
        "WHERE s.implement_id IS NULL ORDER BY s.id").fetchall()

    wijzigingen = []
    for sid, wid, dag, ex_id, naam, warmup, gewicht, default_id in rijen:
        override = OVERRIDES.get((dag, naam))
        if override:
            im = impl[override[0]]
            platen = float(gewicht or 0) if override[1] == LOGGED else float(override[1])
            bron = "uitzondering"
        else:
            im = impl_by_id.get(default_id, geen)
            platen = (max(0.0, float(gewicht) / im["unit_count"] - im["unit_weight_kg"])
                      if gewicht else 0.0)
            bron = "generiek"
        totaal = total_load(im["unit_weight_kg"], im["unit_count"], platen)
        doel_sets, doel_reps = (doelen.get(wid, {}).get(str(ex_id)) or [None, None])
        wijzigingen.append({
            "set_id": sid, "workout_id": wid, "datum": dag, "oefening": naam,
            "opwarm": bool(warmup), "oud_weight_kg": gewicht, "implement": im["name"],
            "plates_kg": platen, "total_load_kg": totaal,
            "target_sets": doel_sets, "target_reps": doel_reps, "bron": bron,
            "_implement_id": int(im["id"]), "_leeg": float(im["empty_kg"]),
        })

    if dry_run:
        return wijzigingen
    with conn:  # één transactie: alles of niets
        for wid, snap in nieuwe_snapshots.items():
            conn.execute("UPDATE strength_workout SET targets_snapshot = ? WHERE id = ?",
                         (snap, wid))
        for w in wijzigingen:
            conn.execute(
                "UPDATE strength_set SET implement_id = ?, implement_name_snapshot = ?, "
                "implement_weight_snapshot_kg = ?, plates_kg = ?, total_load_kg = ?, "
                "weight_kg = ?, target_sets_snapshot = COALESCE(target_sets_snapshot, ?), "
                "target_reps_snapshot = COALESCE(target_reps_snapshot, ?) WHERE id = ?",
                (w["_implement_id"], w["implement"], w["_leeg"], w["plates_kg"],
                 w["total_load_kg"], w["total_load_kg"] or None, w["target_sets"],
                 w["target_reps"], w["set_id"]))
    return wijzigingen


def _regel(w: dict) -> str:
    oud = "leeg" if w["oud_weight_kg"] is None else f"{w['oud_weight_kg']:g} kg"
    return (f"set {w['set_id']:>3} {w['datum']} {w['oefening']:<34}"
            f"{' (opwarm)' if w['opwarm'] else '         '} gewicht {oud:>7} -> "
            f"{w['implement']} + {w['plates_kg']:g} = {w['total_load_kg']:g} kg"
            f"  doel {w['target_sets']}x{w['target_reps']}  [{w['bron']}]")


def main() -> None:
    from tricoach import backup
    from tricoach.config import PROJECT_ROOT, load_config, resolve_path
    from tricoach.storage import connect

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    config = load_config()
    db_path = resolve_path(config, "database")
    settings = backup.settings_from_config(config, PROJECT_ROOT)
    conn = connect(db_path)
    if args.dry_run:
        for w in migrate(conn, dry_run=True):
            print(_regel(w))
        return

    pad = backup.make_backup(db_path, settings, reason="vóór migratie implements")
    print(f"Backup: {pad}")
    wijzigingen = migrate(conn)
    log_pad = settings.backup_dir / f"migratie_implements_{datetime.now():%Y%m%d_%H%M%S}.log"
    tekst = "\n".join(_regel(w) for w in wijzigingen)
    log_pad.write_text(f"Migratie implements — backup vooraf: {pad.name}\n"
                       f"{len(wijzigingen)} sets bijgewerkt\n\n{tekst}\n", encoding="utf-8")
    print(tekst)
    print(f"\n{len(wijzigingen)} sets bijgewerkt. Log: {log_pad}")


if __name__ == "__main__":
    main()
