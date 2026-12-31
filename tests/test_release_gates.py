"""Synthetic release regressions. No provider credentials or network required."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier
from uuid import uuid4
import sqlite3
from unittest.mock import Mock

import pytest

import app as hub
from db_manager import DatabaseManager
from fuelio_store import FuelioStore
from telemetry_store import TelemetryStore
from turso_adapter import TursoConnection
from vault_store import CarSuperAppStore


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    path = tmp_path / "fixture.db"
    store = TelemetryStore(path)
    fuel = FuelioStore(path)
    db = DatabaseManager(path)
    for key, value in {"store": store, "fuelio": fuel, "db_mgr": db,
                       "vault": CarSuperAppStore(db)}.items():
        monkeypatch.setattr(hub, key, value)
    monkeypatch.setattr(hub.poller, "store", store)
    monkeypatch.setattr(hub.client, "fetch_telemetry", Mock(side_effect=AssertionError("No car calls")))
    yield db
    hub.client.fetch_telemetry.assert_not_called()


def test_cycles_and_filtered_dashboard(sandbox):
    with sandbox.connect() as conn:
        conn.execute("INSERT INTO vehicles(id,name) VALUES(2,'Second')")
        conn.executemany(
            """INSERT INTO refuel_events(vehicle_id,event_time,odometer_km,full_tank,liters_actual,exclude_distance,source)
               VALUES(?,?,?,?,?,?,'manual')""",
            [(1,"2025-01-01 00:00:00",1000,1,10,0),(2,"2025-01-02 00:00:00",2000,1,10,0),
             (1,"2025-01-03 00:00:00",1100,0,5,20),(1,"2025-01-04 00:00:00",1200,1,5,0)])
        rows = hub.fuelio._compute_refuel_rows(conn)
        assert rows[2]["computed_kml"] is None
        assert rows[0]["computed_kml"] == 18
    c = hub.app.test_client()
    primary = c.get("/api/dashboard").get_json()
    assert primary["active_vehicle_id"] == 1
    assert primary["analytics"]["true_avg_kml"] == 18
    view = c.get("/api/dashboard?vehicle_id=2&period=month").get_json()
    assert view["active_vehicle_id"] == 2 and view["active_period"] == "month"
    assert len(view["fuelio"]["refuels"]) == 1


def test_replay_after_lost_response_and_conflict(sandbox):
    payload = {"title": "Fixture", "category_id": 1, "amount": 120}
    def send(body):
        return hub.app.test_client().post("/api/costs", json=body, headers={"Idempotency-Key": "op1"})
    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(send, [payload, payload]))
    assert [r.status_code for r in responses] == [201, 201]
    assert len({r.get_json()["cost"]["id"] for r in responses}) == 1
    assert send(dict(payload, amount=20)).status_code == 409
    with sandbox.connect() as conn:
        assert conn.execute("SELECT count(*) FROM costs").fetchone()[0] == 1
    for path, body in [("reminders", {"title": "Service", "due_date":"2027-01-01"}),
                       ("geofences", {"name":"Test", "lat":20, "lon":70}),
                       ("tyres", {"event_type":"air_check", "fl_psi":32}),
                       ("documents", {"title":"Test"}),
                       ("trips", {"title":"Test", "distance_km":30}),
                       ("refuels", {"odometer_km":1000, "liters_actual":10, "cost_inr":900})]:
        c = hub.app.test_client()
        for repeat in (False, True):
            r = c.post("/api/" + path, json=body, headers={"Idempotency-Key":"operation"})
            assert r.status_code == 201, path
            assert bool(r.headers.get("X-Idempotent-Replay")) == repeat


def test_fastag_switch_and_race(sandbox):
    hub.store.set_runtime_meta("fastag_webhook_key", "fixture")
    def send(_):
        return hub.app.test_client().post("/api/webhooks/fastag", headers={"X-Fastag-Key":"fixture"},
            json={"text":"Rs 85 debited from FASTag at Toll Plaza A on 2025-12-27 09:15"})
    hub.store.set_runtime_meta("feature_flags", {"fastag_webhook":False})
    assert send(0).status_code == 403
    hub.store.set_runtime_meta("feature_flags", {"fastag_webhook":True})
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(send, range(2)))
    assert sorted(r.status_code for r in results) == [200,201]
    assert sum(r.get_json()["saved"] for r in results) == 1
    with sandbox.connect() as conn:
        assert conn.execute("SELECT count(*) FROM costs").fetchone()[0] == 1


def test_snapshot_count(sandbox):
    with sandbox.connect() as conn:
        conn.execute("""WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n<3000)
            INSERT INTO telemetry_snapshots(vehicle_time,fetched_at,source)
            SELECT datetime('2025-01-01','+'||n||' minutes'),'2025-01-01 00:00:00','cached' FROM seq""")
    dashboard = hub.store.get_dashboard_payload(300)
    assert len(dashboard["snapshots"]) == 300
    assert dashboard["analytics"]["total_snapshots"] == 3000


def _local_hrana(sql):
    # Emulate the Hrana stream on a local SQLite connection, including skipped steps.
    remote = TursoConnection("libsql://fixture.invalid", "fixture")
    def post(url, *, json, timeout):
        request, close = json["requests"]
        assert request["type"] == "batch" and close["type"] == "close"
        results, errors = [], []
        for step in request["batch"]["steps"]:
            condition = step.get("condition")
            run = True
            if condition:
                inv = condition["type"] == "not"
                previous = condition["cond"] if inv else condition
                run = (results[previous["step"]] is not None) != inv
            result = error = None
            if run:
                try:
                    stmt = step["stmt"]
                    cur = sql.execute(stmt["sql"], [x["value"] for x in stmt.get("args", [])])
                    result = {"affected_row_count":cur.rowcount,"last_insert_rowid":str(cur.lastrowid)}
                except sqlite3.Error as exc:
                    error = {"message":str(exc)}
            results.append(result)
            errors.append(error)
        reply = Mock(ok=True,status_code=200)
        reply.json.return_value = {"results":[{"type":"ok","response":{"type":"batch","result":{
            "step_results":results, "step_errors":errors}}}]}
        return reply
    remote._session = Mock(post=Mock(side_effect=post))
    return remote


def test_turso_conditional_batch_rolls_back():
    sql = sqlite3.connect(":memory:", isolation_level=None)
    sql.executescript("CREATE TABLE links(id INTEGER PRIMARY KEY);INSERT INTO links VALUES (1);")
    remote = _local_hrana(sql)
    with pytest.raises(sqlite3.OperationalError):
        remote.execute_batch([("DELETE FROM links",()), ("INSERT INTO missing VALUES(2)",()),
                              ("INSERT INTO links VALUES(3)",())])
    assert sql.execute("SELECT id FROM links").fetchall() == [(1,)]
    assert not sql.in_transaction
    assert remote.execute_batch([("DELETE FROM links",())])[0]["affected_row_count"] == 1


def test_purge_cannot_remove_restored_bytes(sandbox):
    doc = hub.vault.save_document({"title":"Fixture","filename":"example.pdf"})
    sandbox.put_file_blob("example.pdf","document",b"sample","application/pdf","example.pdf")
    assert hub.vault.soft_delete_document(doc["id"])
    assert sandbox.restore_item("documents", doc["id"])
    assert not sandbox.purge_trash_item("documents", doc["id"])
    assert sandbox.get_file_blob("example.pdf")


def test_receipt_replay_does_not_duplicate_file_or_refuel(sandbox, monkeypatch):
    import io
    monkeypatch.setenv("VERCEL", "1")
    client = hub.app.test_client()
    body = {"odometer_km":"1234","liters_actual":"8","cost_inr":"720"}
    path = "/api/refuels"
    for method in ["POST","PATCH","POST"]:
        for attempt in range(2):
            data = dict(body, file=(io.BytesIO(bytes.fromhex("ffd8ff") + b"fixture"),"sample.jpg"))
            result = client.open(path, method=method, data=data, headers={"Idempotency-Key":"photo"})
            assert result.status_code in (200,201)
            assert bool(result.headers.get("X-Idempotent-Replay")) == bool(attempt)
        path = "/api/refuels/" + str(result.get_json()["refuel"]["id"])
        body["edit_revision"] = str(result.get_json()["refuel"]["edit_revision"])
        if method == "PATCH":
            # Exercise replay on a real draft state, not a confirmed manual fill.
            with sandbox.connect() as conn:
                conn.execute("UPDATE refuel_events SET status='draft',source='auto' WHERE id=?", (result.get_json()["refuel"]["id"],))
            path += "/confirm"
    with sandbox.connect() as conn:
        assert conn.execute("SELECT count(*) FROM refuel_events").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM attachments").fetchone()[0] == 3


def test_snapshot_failure_rolls_back_prior_links(sandbox):
    from telemetry_store import _JourneyWrites
    with sandbox.connect() as conn:
        conn.execute("INSERT INTO location_points(location_time,lat,lon,journey_id) VALUES('2025-01-01 01:00:00',20,70,7)")
    batch = _JourneyWrites()
    batch.execute("UPDATE location_points SET journey_id=NULL")
    batch.execute("INSERT INTO absent VALUES(1)")
    with pytest.raises(sqlite3.OperationalError), sandbox.connect() as conn:
        batch.publish(conn)
    with sandbox.connect() as conn:
        assert conn.execute("SELECT journey_id FROM location_points").fetchone()[0] == 7


def test_poll_reports_newest_persisted_vehicle_pin(sandbox, monkeypatch):
    old = "2025-12-20 11:00:00"
    current = "2025-12-20 12:00:00"
    for status_time, pin in [("2025-12-20 13:00:00", current), ("2025-12-20 14:00:00", old)]:
        hub.store.record_snapshot({
            "vehicle_time": status_time, "fetched_at": status_time, "source": "cached",
            "odometer_km": 1000, "sleep_mode": 1,
            "location": {"lat": 20.0, "lon": 70.0, "location_time": pin},
        })
    diag = {"park_status": "ok", "selected": "park", "fix_time": old}
    monkeypatch.setattr(hub.poller, "poll_once", Mock(return_value={"ok": True, "gps_diag": diag}))
    response = hub.app.test_client().post("/api/poll", json={"force": False})
    assert response.status_code == 200
    data = response.get_json()
    assert data["dashboard"]["latest"]["location_time"] == current
    assert data["result"]["gps_diag"] == {**diag, "fix_time": current, "selected": "previous"}
    assert diag["fix_time"] == old


def test_hybrid_api_isolated_offline_replay_expiry_and_history(sandbox, monkeypatch):
    hub.store.set_runtime_meta("feature_flags", {"hybrid_gps": True})
    import time
    now = int(time.time()*1000)
    client = hub.app.test_client()
    poll = Mock(side_effect=AssertionError("tracking must never poll"))
    monkeypatch.setattr(hub.poller, "poll_once", poll)
    hub.store.record_snapshot(dict(vehicle_time="2025-12-20 12:00:00", fetched_at="2025-12-20 12:00:00",
        source="cached", odometer_km=1200, sleep_mode=1, location=dict(lat=20,lon=70,location_time="2025-12-20 12:00:00")))
    first = dict(trip="phone_fixture_01", t=now-60000, lat=21, lon=71, a=12, s=30)
    last = dict(first, t=now-10000, lon=71.01)
    def post(points):
        return client.post("/api/tracking", json={"points":points})
    def view():
        response = client.get("/api/tracking")
        assert response.status_code == 200
        assert "no-store" in response.headers["Cache-Control"]
        return response.get_json()
    assert view()["current"] is None
    for invalid in [dict(a=55),dict(t=now+40000),dict(lat=True),dict(s=-1),dict(t=0),dict(trip="bad"),dict(end=1)]:
        assert post([first,dict(last, **invalid)]).status_code == 400
    assert post([first]*61).status_code == 400
    assert not view()["route"]
    assert post([first]).status_code == 200
    assert view()["current"]["state"] == "stale"
    assert post([last,first]).status_code == 200
    assert view()["current"]["state"] == "live"
    assert view()["current"]["fixes"] == 2
    assert view()["vehicle"]["lon"] == 70 and view()["route"][-1]["lon"] == 71.01
    assert post([dict(last,end=True),last]).status_code == 200
    assert view()["current"]["state"] == "ended"
    assert post([dict(last,trip="phone_fixture_02",t=now)]).status_code == 200
    assert view()["current"]["trip"] == "phone_fixture_02"
    assert client.get("/api/tracking?trip=phone_fixture_01").get_json()["current"]["state"] == "ended"
    with sandbox.connect() as conn:
        conn.execute("UPDATE phone_fixes SET t=t-200000")
        assert conn.execute("SELECT count(*) FROM location_points WHERE point_source='phone'").fetchone()[0] == 0
    assert view()["current"]["state"] == "stale"
    assert hub.store.get_dashboard_payload()["latest"]["lon"] == 70
    poll.assert_not_called()


def test_phone_permit_is_write_only_and_revoked_on_logout(sandbox, monkeypatch):
    hub.store.set_runtime_meta("feature_flags", {"hybrid_gps": True})
    import time
    monkeypatch.setenv("VENUE_PASSCODE","fixture")
    client = hub.app.test_client()
    auth = {"Authorization":"Bearer " + hub._issue_mobile_token("fixture")}
    assert client.get("/api/tracking").status_code == 401
    assert client.post("/api/tracking/permit").status_code == 401
    permit = client.post("/api/tracking/permit", headers=auth).get_json()["permit"]
    upload = {"X-Phone-Upload":permit}
    sample = dict(trip="phone_fixture_01",t=int(time.time()*1000),lat=20,lon=71,s=36,a=4)
    assert client.get("/api/tracking",headers=upload).status_code == 401
    assert client.get("/api/dashboard",headers=upload).status_code == 401
    assert client.post("/api/tracking/permit",headers=upload).status_code == 401
    assert client.post("/api/tracking",json={"points":[sample]},headers=upload).status_code == 200
    assert client.post("/api/tracking",json={"points":[sample]},headers={**upload,"Origin":"https://elsewhere.invalid"}).status_code == 403
    assert client.post("/api/auth/logout",headers=auth).status_code == 200
    assert client.post("/api/tracking",json={"points":[sample]},headers=upload).status_code == 401


def test_phase3_private_defaults_history_and_retention(sandbox):
    import time
    from hybrid_gps import prune_tracks
    c = hub.app.test_client()
    assert c.get("/api/tracking").status_code == 403
    assert c.post("/api/tracking/permit").status_code == 403
    assert c.post("/api/location/push", json={}).status_code == 403
    assert c.get("/phone-gps").status_code == 302
    hub.store.set_runtime_meta("feature_flags", {"hybrid_gps": True})
    now = int(time.time()*1000)
    items = [dict(trip=f"phone_fixture_{i}", lat=20, lon=70, a=10, t=now-i*1000, s=15) for i in range(22)]
    assert c.post("/api/tracking", json={"points": items}).status_code == 200
    assert c.get("/api/tracking").json["more"]
    assert len(c.get("/api/tracking?offset=20").json["trips"]) == 2
    detail = c.get("/api/tracking?trip=phone_fixture_21").json
    assert detail["current"]["trip"] == items[-1]["trip"] and detail["vehicle"] is None
    with sandbox.connect() as conn:
        conn.execute("UPDATE phone_fixes SET t=1 WHERE trip=?", (items[0]["trip"],))
    prune_tracks(sandbox)
    with sandbox.connect() as conn:
        assert conn.execute("SELECT count(*) FROM phone_fixes").fetchone()[0] == 21
    assert c.delete("/api/phone-history", json={}).status_code == 400
    assert c.delete("/api/phone-history", json={"confirm":"delete-phone-history"}).status_code == 200
    assert not c.get("/api/tracking").json["trips"]


def test_phase3_vehicle_evidence(sandbox):
    from bluelink_client import _vehicle_fix, BluelinkClient
    from types import SimpleNamespace
    from time_utils import now_ist_str
    now = now_ist_str()
    raw = dict(coord=dict(lat=20, lon=70, alt=99999), head=500, speed={"value":999})
    assert _vehicle_fix(None, {}, dict(raw,time="20990101000000"))[1] is None
    pin = _vehicle_fix(None, {}, dict(raw,time=now))[1]
    assert pin["alt_m"] is pin["heading_deg"] is pin["gps_speed_kmh"] is None
    hub.store.record_external_gps_point(21, 71, timestamp=now)
    hub.store.record_snapshot(dict(vehicle_time=now, fetched_at=now, source="cached",
                                   location=pin, sleep_mode=1, odometer_km=100))
    data = hub.store.get_dashboard_payload()
    assert [p["point_source"] for p in data["recent_points"]] == ["vehicle"]
    c = hub.app.test_client()
    home = dict(name="Home", lat=20, lon=70, radius_m=250)
    assert c.post("/api/geofences", json=dict(home,lon=71)).status_code == 409
    assert c.post("/api/geofences", json=home).status_code == 201
    vm = SimpleNamespace(vehicles={"A": None})
    client = BluelinkClient(hub.store.get_runtime_meta,hub.store.set_runtime_meta)
    assert client._primary_id(vm) == "A"
    vm.vehicles = {"B": None, "A": None}
    assert client._primary_id(vm) == "A"
    del vm.vehicles["A"]
    with pytest.raises(RuntimeError):
        client._primary_id(vm)


def test_phase3_valet_crossing():
    from smart_features import evaluate_valet_rules
    from time_utils import parse_dt
    now = parse_dt("2026-01-01 14:00:00")
    cfg = {"enabled": True, "started_at": "2026-01-01 13:50:00"}
    def check(minute, lat, speed):
        nonlocal cfg
        ts = f"2026-01-01 13:{minute}:00"
        result = evaluate_valet_rules(cfg, dict(activity="parked", lat=lat, lon=70, vehicle_time=ts,
                                                 location_time=ts, gps_speed_kmh=speed), now)
        cfg = result["cfg"]
        return {entry["key"] for entry in result["violations"]}
    assert not check(10, 21, 90) and cfg["gps_state"] == "Awaiting parked GPS"
    assert not check(51, 20, 0)
    assert check(52, 21, 90) == {"valet_speed", "valet_geofence"}
    assert not check(52, 21, 90)
    assert not check(53, 21, 90)
    assert not check(54, 20, 0)
    assert check(55, 21, 0) == {"valet_geofence"}


def test_offline_cost_receipts_and_stale_edits(sandbox):
    c = hub.app.test_client()
    scope = c.get("/api/dashboard").get_json()["app_meta"]["offline_scope"]
    payload = dict(vehicle_id=1, title="Fixture", amount=99)
    headers = {"X-Venue-Scope": scope, "Idempotency-Key": str(uuid4())}
    result = c.post("/api/costs", json=payload, headers=headers)
    assert result.status_code == 201
    assert result.headers.get("X-Venue-Receipt") == headers["Idempotency-Key"]
    cost = result.get_json()["cost"]
    path = f"/api/costs/{cost['id']}"
    edit = dict(amount=110, edit_revision=cost["edit_revision"])
    headers["Idempotency-Key"] = str(uuid4())
    for replay in (False, True):
        response = c.patch(path, json=edit, headers=headers)
        assert response.status_code == 200
        assert ("X-Idempotent-Replay" in response.headers) == replay
        assert response.get_json()["cost"]["edit_revision"] == 1
    headers["Idempotency-Key"] = str(uuid4())
    assert c.patch(path, json=dict(edit, amount=101), headers=headers).status_code == 409
    headers["X-Venue-Scope"] = "other-hub"
    assert c.post("/api/costs", json=payload, headers=headers).status_code == 409
    with sandbox.connect() as db:
        assert [r[0] for r in db.execute("SELECT amount FROM costs")] == [110]


@pytest.mark.parametrize("path,field,body", [
    ("/api/parking-note", "parking_note", {"timer_min": 30, "note": "Test level", "pillar": "Demo"}),
    ("/api/parking-note", "parking_note", {"timer_ends_at": "2030-01-01T10:00:00+05:30", "note": "Test level"}),
    ("/api/parking-note", "parking_note", {"timer_ends_at": "", "note": "Test level"}),
    ("/api/parking-note", "parking_note", {"clear": True}),
    ("/api/valet", "valet_mode", {"enabled": True, "max_speed_kmh": 45, "radius_m": 250}),
    ("/api/valet", "valet_mode", {"enabled": False}),
])
def test_parked_action_retries(sandbox, path, field, body):
    c = hub.app.test_client()
    headers = {"Idempotency-Key": str(uuid4()), "X-Venue-Scope": hub._offline_scope()}
    first = c.post(path, json=body, headers=headers)
    assert first.status_code == 200 and "X-Idempotent-Replay" not in first.headers
    assert first.headers.get("X-Venue-Receipt") == headers["Idempotency-Key"]
    result = first.get_json()
    # Another unrelated change must be present in the dashboard on replay.
    hub.store.set_runtime_meta("emergency_card", {"ice_name": "Later change"})
    retry = c.post(path, json=dict(reversed(list(body.items()))), headers=headers)
    assert retry.status_code == 200 and retry.headers.get("X-Idempotent-Replay") == "1"
    assert retry.headers.get("X-Venue-Receipt") == headers["Idempotency-Key"]
    assert retry.get_json()["dashboard"]["emergency_card"]["ice_name"] == "Later change"
    assert retry.get_json()[field] == result[field] == hub.store.get_runtime_meta(field)
    assert retry.get_json().get("warning") == result.get("warning")
    if body.get("enabled"):
        assert result["warning"] and result[field]["anchor_lat"] is None
    changed = {"enabled": not body.get("enabled")} if field == "valet_mode" else {"note": "Other"}
    assert c.post(path, json=changed, headers=headers).status_code == 409
    assert c.post(path, json=body, headers={**headers, "X-Venue-Scope": "other"}).status_code == 409
    with sandbox.connect() as db:
        rows = db.execute("SELECT path,status_code,response_json FROM idempotency_keys").fetchall()
    assert len(rows) == 1 and rows[0]["path"] == path and rows[0]["status_code"] == 200
    assert set(json.loads(rows[0]["response_json"])) == {"fingerprint", "result_digest"}
    # A delayed retry cannot undo a newer action or claim the old status is still active.
    assert c.post(path, json=changed, headers={"Idempotency-Key": str(uuid4())}).status_code == 200
    current = hub.store.get_runtime_meta(field)
    assert c.post(path, json=body, headers=headers).status_code == 409
    assert hub.store.get_runtime_meta(field) == current != result[field]


@pytest.mark.parametrize("path,field,body", [
    ("/api/parking-note", "parking_note", {"timer_min": 60}),
    ("/api/valet", "valet_mode", {"enabled": True}),
])
@pytest.mark.parametrize("different", [False, True])
def test_parked_action_concurrent_claim(sandbox, monkeypatch, path, field, body, different):
    # Force both requests past the receipt lookup before either writes.
    barrier = Barrier(2, timeout=10)
    original = hub.store.set_runtime_meta

    def concurrent(name, *args, **kwargs):
        if name == field:
            barrier.wait()
        return original(name, *args, **kwargs)

    monkeypatch.setattr(hub.store, "set_runtime_meta", concurrent)
    headers = {"Idempotency-Key": str(uuid4())}
    other = {"enabled": False} if field == "valet_mode" else {"timer_min": 120}

    def post(data):
        return hub.app.test_client().post(path, headers=headers, json=data)

    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(post, [body, other if different else body]))
    assert sorted(r.status_code for r in responses) == [200, 409 if different else 200]
    assert sum("X-Idempotent-Replay" in r.headers for r in responses) == (0 if different else 1)
    for r in responses:
        if r.status_code == 200:
            assert r.get_json()[field] == hub.store.get_runtime_meta(field)
    with sandbox.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM idempotency_keys").fetchone()[0] == 1


def test_parked_action_validation_and_rollback(sandbox):
    c = hub.app.test_client()
    path = "/api/parking-note"
    headers = {"Idempotency-Key": str(uuid4())}
    body = {"timer_min": 120}
    assert c.post(path, headers=headers, json={"timer_ends_at": "invalid"}).status_code == 400
    assert c.post(path, headers=headers, json={"clear": "false"}).status_code == 400
    assert c.post(path, headers=headers, json=[]).status_code == 400
    assert c.post(path, headers={"Idempotency-Key": "a"*129}, json=body).status_code == 400
    assert c.post(path, headers={"Idempotency-Key": " "}, json=body).status_code == 400
    assert c.post("/api/valet", headers=headers, json={"enabled": "no"}).status_code == 400
    with sandbox.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM idempotency_keys").fetchone()[0] == 0
        db.execute("""CREATE TRIGGER fail_parking BEFORE INSERT ON app_meta WHEN NEW.key='parking_note'
                      BEGIN SELECT RAISE(ABORT,'test rollback'); END""")
    assert c.post(path, headers=headers, json=body).status_code == 409
    with sandbox.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM idempotency_keys").fetchone()[0] == 0
        db.execute("DROP TRIGGER fail_parking")
    assert c.post(path, headers=headers, json=body).status_code == 200
    # The same action ID on another endpoint has its own namespace.
    assert c.post("/api/valet", headers=headers, json={"enabled": False}).status_code == 200
    # Older clients without an operation ID still submit independent edits.
    assert c.post(path, json={"note": "Legacy"}).status_code == 200
    assert c.post(path, json={"clear": True}).get_json()["parking_note"] is None
    with sandbox.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM idempotency_keys").fetchone()[0] == 2


@pytest.mark.parametrize("path,field,body", [
    ("/api/parking-note", "parking_note", {"timer_min": 60}),
    ("/api/valet", "valet_mode", {"enabled": True}),
])
def test_parked_action_lost_reply(sandbox, monkeypatch, path, field, body):
    # Lose the response after the transaction commits, as during a disconnected drive.
    c = hub.app.test_client()
    headers = {"Idempotency-Key": str(uuid4())}
    original = hub.store.set_runtime_meta

    def lose_reply(name, *args, **kwargs):
        original(name, *args, **kwargs)
        if name == field:
            raise sqlite3.OperationalError("simulated loss after commit")

    monkeypatch.setattr(hub.store, "set_runtime_meta", lose_reply)
    assert c.post(path, json=body, headers=headers).status_code >= 500
    saved = hub.store.get_runtime_meta(field)
    assert saved
    retry = c.post(path, json=body, headers=headers)
    assert retry.status_code == 200 and retry.headers.get("X-Idempotent-Replay") == "1"
    assert retry.get_json()[field] == saved


def test_parked_action_turso_batch_and_rollback(sandbox, monkeypatch):
    with sandbox.connect() as db:
        db.isolation_level = None
        remote = _local_hrana(db)
        monkeypatch.setattr(hub.store, "_connect", lambda: remote)
        op = (str(uuid4()), "/api/parking-note", "fingerprint")
        save = hub.store.set_runtime_meta
        save("parking_note", {"note": "First"}, operation=op)
        assert remote._session.post.call_count == 1
        with pytest.raises(sqlite3.IntegrityError):
            save("parking_note", {"note": "Other"}, operation=op)
        assert json.loads(db.execute("SELECT value FROM app_meta WHERE key='parking_note'").fetchone()[0]) == {"note": "First"}
        db.execute("""CREATE TRIGGER fail_valet BEFORE INSERT ON app_meta WHEN NEW.key='valet_mode'
                      BEGIN SELECT RAISE(ABORT,'test rollback'); END""")
        valet_op = (str(uuid4()), "/api/valet", "fingerprint")
        with pytest.raises(sqlite3.OperationalError):
            save("valet_mode", {"enabled": True}, operation=valet_op)
        assert not db.in_transaction
        assert db.execute("SELECT COUNT(*) FROM idempotency_keys").fetchone()[0] == 1
        db.execute("DROP TRIGGER fail_valet")
        save("valet_mode", {"enabled": True}, operation=valet_op)
        assert db.execute("SELECT COUNT(*) FROM idempotency_keys").fetchone()[0] == 2
