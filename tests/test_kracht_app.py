"""Tests voor de kracht-app (kracht_app/server.py) en de store-uitbreidingen
die ervoor nodig waren (``logged_at``, gewicht corrigeren, weekuren).

Gebruik:  python -m pytest tests/test_kracht_app.py
(de API-tests hebben ``fastapi`` nodig en worden anders overgeslagen; draai ze
in de kracht-image: ``docker run --rm -v $PWD:/app -w /app kracht:latest
python -m pytest tests/test_kracht_app.py`` na ``pip install pytest``).

Alles op een tijdelijke database; de echte data wordt niet aangeraakt.
"""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from tricoach.config import load_config
from tricoach.storage import connect
from tricoach.strength import catalog, store


def _conn():
    tmp = Path(tempfile.mkdtemp(prefix="kracht_app_test_"))
    return connect(tmp / "test.db")


def _impl(conn, naam):
    df = catalog.load_implements(conn)
    return int(df[df["name"] == naam].iloc[0]["id"])


def test_logged_at_en_gewicht_corrigeren():
    conn = _conn()
    tpl = int(catalog.load_templates(conn).iloc[0]["id"])
    wid = store.start_workout(conn, tpl, 1)
    deadlift = int(catalog.load_exercises(conn).set_index("name").loc["Deadlift", "id"])
    stang = _impl(conn, "Lange halterstang")
    sid = store.log_set(conn, wid, deadlift, 1, reps=8, implement_id=stang, plates_kg=20)
    rij = store.load_sets(conn, workout_id=wid).iloc[0]
    assert rij["logged_at"], "elke nieuwe set krijgt een tijdstip"
    assert rij["total_load_kg"] == 40

    # Schijven corrigeren herberekent totaal én weight_kg (oude CSV-betekenis).
    store.update_set(conn, sid, plates_kg=22.5)
    rij = store.load_sets(conn, workout_id=wid).iloc[0]
    assert rij["total_load_kg"] == 42.5 and rij["weight_kg"] == 42.5
    assert rij["plates_kg"] == 22.5 and rij["implement_name_snapshot"] == "Lange halterstang"

    # Ander implement: snapshot van naam en leeggewicht gaat mee.
    db = _impl(conn, "Dumbbells (2 handvatten)")
    store.update_set(conn, sid, implement_id=db, plates_kg=5)
    rij = store.load_sets(conn, workout_id=wid).iloc[0]
    assert rij["total_load_kg"] == 14 and rij["implement_weight_snapshot_kg"] == 4

    # Gewone velden werken nog zoals vroeger.
    store.update_set(conn, sid, reps=6, rpe=7)
    rij = store.load_sets(conn, workout_id=wid).iloc[0]
    assert rij["reps"] == 6 and rij["rpe"] == 7


def test_weekuren_alleen_afgeronde_sessies():
    conn = _conn()
    tpl = int(catalog.load_templates(conn).iloc[0]["id"])
    a = store.start_workout(conn, tpl, 1)
    conn.execute("UPDATE strength_workout SET started_at = '2026-11-23T18:00:00', "
                 "completed_at = '2026-11-23T18:45:00' WHERE id = ?", (a,))
    b = store.start_workout(conn, tpl, 1)          # nooit afgerond: telt niet
    c = store.start_workout(conn, tpl, 1)          # verwijderd: telt niet
    conn.execute("UPDATE strength_workout SET started_at = '2026-11-24T18:00:00', "
                 "completed_at = '2026-11-24T19:00:00' WHERE id = ?", (c,))
    conn.commit()
    store.soft_delete_workout(conn, c)
    df = store.weekly_strength_hours(conn)
    assert list(df.columns) == ["week", "sport", "uren"]
    assert df.to_dict("records") == [{"week": "2026-W48", "sport": "strength", "uren": 0.75}]
    assert b  # (gebruikt)


# ------------------------------------------------------------------ API --

fastapi = pytest.importorskip("fastapi")


@pytest.fixture()
def client(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    import kracht_app.server as server

    basis = load_config()
    cfg_pad = tmp_path / "config.yaml"

    def fake_load(path=None):
        import copy
        cfg = copy.deepcopy(basis)
        cfg["paths"]["database"] = str(tmp_path / "test.db")
        cfg["paths"]["backups"] = str(tmp_path / "backups")
        cfg.setdefault("training", {})["phase"] = fake_load.phase
        if fake_load.core is not None:
            cfg["core"] = dict(fake_load.core)
        return cfg
    fake_load.phase, fake_load.core = 1, None

    def fake_save(cfg, path=None):
        fake_load.phase = cfg["training"]["phase"]
        fake_load.core = cfg.get("core")
        cfg_pad.write_text("x")

    monkeypatch.setattr(server, "load_config", fake_load)
    monkeypatch.setattr(server, "save_config", fake_save)
    monkeypatch.setattr(server, "resolve_path", lambda cfg, key: Path(cfg["paths"][key]))
    monkeypatch.setattr(server, "_conn", None)
    server._conflict_cache.update(t=0.0, dag=None, data=[])
    yield TestClient(server.app)
    if server._conn is not None:
        server._conn.close()
    monkeypatch.setattr(server, "_conn", None)


def test_api_sessie_flow(client):
    t = client.get("/api/today").json()
    assert t["session"] is None and t["start"]["suggested_id"]
    tpl = t["start"]["suggested_id"]

    s = client.post("/api/workouts", json={"template_id": tpl, "legs_feel": 4}).json()
    assert s["legs_feel"] == 4 and not s["completed_at"]
    # Nogmaals starten geeft dezelfde open sessie terug, geen tweede.
    assert client.post("/api/workouts", json={"template_id": tpl}).json()["id"] == s["id"]

    ex = next(e for e in s["exercises"] if e["per_side"])
    sg = ex["suggest"]["work"]
    body = {"client_id": "abc", "exercise_id": ex["exercise_id"], "reps": 10,
            "side": ex["next_side"]["work"], "implement_id": sg["implement_id"], "plates_kg": 5}
    s = client.post(f"/api/workouts/{s['id']}/sets", json=body).json()
    eerste_id = s["created_set_id"]
    # Dezelfde client_id opnieuw (antwoord kwam niet aan): niet dubbel gelogd.
    s2 = client.post(f"/api/workouts/{s['id']}/sets", json=body).json()
    assert s2["created_set_id"] == eerste_id
    e = next(x for x in s2["exercises"] if x["exercise_id"] == ex["exercise_id"])
    assert len(e["sets"]) == 1 and e["rounds_incomplete"] == 1
    # Na links staat rechts klaar, met dezelfde waarden.
    assert e["next_side"]["work"] != body["side"]
    assert e["suggest"]["work"]["reps"] == 10 and e["suggest"]["work"]["plates_kg"] == 5

    s = client.post(f"/api/workouts/{s['id']}/sets",
                    json={**body, "client_id": "def", "side": e["next_side"]["work"]}).json()
    e = next(x for x in s["exercises"] if x["exercise_id"] == ex["exercise_id"])
    assert e["rounds_done"] == 1 and e["rounds_incomplete"] == 0 and s["last_set_at"]

    # Set corrigeren en verwijderen.
    s = client.patch(f"/api/sets/{eerste_id}", json={"plates_kg": 7.5, "rpe": 6}).json()
    e = next(x for x in s["exercises"] if x["exercise_id"] == ex["exercise_id"])
    gecorrigeerd = next(x for x in e["sets"] if x["id"] == eerste_id)
    assert gecorrigeerd["plates_kg"] == 7.5 and gecorrigeerd["rpe"] == 6
    s = client.delete(f"/api/sets/{eerste_id}").json()
    e = next(x for x in s["exercises"] if x["exercise_id"] == ex["exercise_id"])
    assert len(e["sets"]) == 1

    # Afronden, heropenen, opnieuw afronden.
    s = client.post(f"/api/workouts/{s['id']}/complete", json={"session_rpe": 6, "notes": " ok "}).json()
    assert s["completed_at"] and s["notes"] == "ok"
    assert client.get("/api/today").json()["session"] is None
    assert client.post(f"/api/workouts/{s['id']}/resume").json()["completed_at"] is None
    client.post(f"/api/workouts/{s['id']}/complete", json={"session_rpe": 6})

    hist = client.get("/api/history").json()
    assert hist["total"] == 1 and hist["items"][0]["session_rpe"] == 6
    assert client.get("/api/progress").status_code == 200
    assert client.get(f"/api/progress/{ex['exercise_id']}").json()["sessions"]
    zip_ = client.get("/api/export.zip")
    assert zip_.status_code == 200 and zip_.content[:2] == b"PK"

    # Verwijderen haalt hem uit de historie; herstellen zet hem terug.
    client.delete(f"/api/workouts/{s['id']}")
    assert client.get("/api/history").json()["total"] == 0
    client.post(f"/api/workouts/{s['id']}/restore")
    assert client.get("/api/history").json()["total"] == 1


def test_api_core_en_beheer(client):
    from datetime import date, timedelta

    c = client.get("/api/core").json()
    eid = c["exercises"][0]["id"]
    c = client.post(f"/api/core/{eid}", json={"date": c["date"], "done": True}).json()
    assert next(e for e in c["exercises"] if e["id"] == eid)["done"]
    c = client.post(f"/api/core/{eid}", json={"date": c["date"], "done": False}).json()
    assert not next(e for e in c["exercises"] if e["id"] == eid)["done"]
    te_oud = (date.today() - timedelta(days=30)).isoformat()
    assert client.post(f"/api/core/{eid}", json={"date": te_oud, "done": True}).status_code == 400

    a = client.put("/api/admin/phase", json={"phase": 2}).json()
    assert a["phase"] == 2
    assert client.put("/api/admin/phase", json={"phase": 4}).status_code == 400
    a = client.post("/api/admin/exercises", json={"name": "Goblet squat", "load_type": "weight"}).json()
    nieuw = next(e for e in a["exercises"] if e["name"] == "Goblet squat")
    tpl = a["templates"][0]
    a = client.post(f"/api/admin/templates/{tpl['id']}/items",
                    json={"exercise_id": nieuw["id"], "target_sets_p2": 3, "target_reps_p2": "8"}).json()
    item = next(i for i in a["templates"][0]["items"] if i["exercise_id"] == nieuw["id"])
    assert item["target_reps_p2"] == "8"
    a = client.patch(f"/api/admin/items/{item['id']}", json={"is_active": False}).json()
    assert not next(i for i in a["templates"][0]["items"] if i["id"] == item["id"])["is_active"]
    a = client.patch(f"/api/admin/exercises/{nieuw['id']}", json={"is_active": False, "per_side": True}).json()
    e = next(x for x in a["exercises"] if x["id"] == nieuw["id"])
    assert not e["is_active"] and e["per_side"]

    # Core-beheer en weekteller (de Core-tab in Streamlit is weg).
    a = client.put("/api/admin/core-settings", json={"threshold": 3, "goal": 5}).json()
    assert a["core_settings"] == {"threshold": 3, "goal": 5}
    assert client.put("/api/admin/core-settings", json={"threshold": 0, "goal": 5}).status_code == 400
    a = client.post("/api/admin/core", json={"name": "Copenhagen plank", "category": "romp",
                                             "dosage": "2x20 s", "quick": True}).json()
    nieuw = next(x for x in a["core"] if x["name"] == "Copenhagen plank")
    assert nieuw["quick"] and nieuw["dosage"] == "2x20 s"
    a = client.patch(f"/api/admin/core/{nieuw['id']}", json={"quick": False, "is_active": False}).json()
    nieuw = next(x for x in a["core"] if x["id"] == nieuw["id"])
    assert not nieuw["quick"] and not nieuw["is_active"]
    actief = [x["id"] for x in a["core"] if x["is_active"]]
    a = client.put("/api/admin/core-order", json={"ids": actief[::-1]}).json()
    assert [x["id"] for x in sorted((x for x in a["core"] if x["is_active"]), key=lambda x: x["sort_order"])] == actief[::-1]
    c = client.get("/api/core").json()
    assert len(c["grid"]["days"]) == 14 and c["calendar"]["levels"]
    assert all(len(r["done"]) == 14 for r in c["grid"]["rows"])


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
