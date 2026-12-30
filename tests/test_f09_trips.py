"""Comprehensive F-09 Trip Log, Route Playback, Merge & Compare tests."""

import app as hub_app
from db_manager import DatabaseManager
from fuelio_store import FuelioStore
from telemetry_store import TelemetryStore
from vault_store import CarSuperAppStore


def _wire_temp_app(tmp_path, monkeypatch):
    import telemetry_store as ts_mod
    monkeypatch.setattr(ts_mod, "LEGACY_DESKTOP_JSON_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(ts_mod, "LEGACY_JSONL_FILE", tmp_path / "missing.jsonl")
    db_path = tmp_path / "f09.db"
    ts = TelemetryStore(db_path)
    fs = FuelioStore(db_path)
    dm = DatabaseManager(db_path)
    vs = CarSuperAppStore(dm)
    monkeypatch.setattr(hub_app, "store", ts)
    monkeypatch.setattr(hub_app, "fuelio", fs)
    monkeypatch.setattr(hub_app, "db_mgr", dm)
    monkeypatch.setattr(hub_app, "vault", vs)
    return fs, hub_app.app.test_client()


def test_f09_partial_trip_patch_preserves_metrics_and_deleted_trip_hidden(tmp_path, monkeypatch):
    _, client = _wire_temp_app(tmp_path, monkeypatch)

    # Validation rejects bad start_time / out-of-range coords / inverted time window
    assert client.post("/api/trips", json={"title": "Bad", "start_time": "nope", "distance_km": 10}).status_code == 400
    assert client.post("/api/trips", json={"title": "Bad", "start_lat": 120.0, "distance_km": 10}).status_code == 400
    assert client.post("/api/trips", json={
        "title": "Inverted",
        "start_time": "2026-12-20 10:00:00",
        "end_time": "2026-12-20 09:00:00",
        "distance_km": 10,
    }).status_code == 400

    # Create full manual trip
    r1 = client.post("/api/trips", json={
        "title": "Mumbai-Pune",
        "start_name": "Bandra",
        "end_name": "Baner",
        "start_time": "2026-12-20 06:00:00",
        "end_time": "2026-12-20 09:00:00",
        "distance_km": 150.0,
        "duration_min": 180.0,
        "max_speed_kmh": 95.0,
        "trip_cost": 1450.0,
    })
    assert r1.status_code == 201
    tid = r1.get_json()["trip"]["id"]

    # Partial PATCH saving notes ONLY must preserve distance/duration/cost/speeds/endpoints/dates
    r2 = client.patch(f"/api/journeys/{tid}", json={
        "source": "manual",
        "label": "Expressway Run",
        "title": "Expressway Run",
        "notes": "Light morning traffic",
    })
    assert r2.status_code == 200
    up = r2.get_json()["trip"]
    assert up["title"] == "Expressway Run"
    assert up["notes"] == "Light morning traffic"
    assert up["distance_km"] == 150.0
    assert up["duration_min"] == 180.0
    assert up["avg_speed_kmh"] == 50.0
    assert up["max_speed_kmh"] == 95.0
    assert up["trip_cost"] == 1450.0
    assert up["start_name"] == "Bandra"
    assert up["end_name"] == "Baner"
    assert up["start_time"] == "2026-12-20 06:00:00"
    assert up["end_time"] == "2026-12-20 09:00:00"

    # Inverted end_time rejected on PATCH too
    assert client.patch(f"/api/journeys/{tid}", json={
        "source": "manual",
        "start_time": "2026-12-20 10:00:00",
        "end_time": "2026-12-20 08:00:00",
    }).status_code == 400

    # Invalid source allowlist rejected on detail / compare / export / route
    assert client.get(f"/api/journeys/{tid}?source=bogus").status_code == 400
    assert client.get(f"/api/journeys/{tid}/export.json?source=bogus").status_code == 400
    assert client.get(f"/api/journeys/{tid}/route?source=bogus").status_code == 400
    assert client.get(f"/api/journeys/{tid}/export.gpx?source=manual").status_code == 400
    assert client.get(f"/api/trips/compare?a=bogus:{tid}&b=manual:{tid}").status_code == 400

    # Unicode digit compare ID rejected
    assert client.get(f"/api/trips/compare?a=manual:٣&b=manual:{tid}").status_code == 400

    # Soft delete hides trip from detail & compare endpoints
    assert client.delete(f"/api/trips/{tid}").status_code == 200
    assert client.get(f"/api/journeys/{tid}?source=manual").status_code == 404
    assert client.get(f"/api/trips/compare?a=manual:{tid}&b=manual:{tid}").status_code == 400


def test_f09_zero_and_null_trip_cost_plus_cost_km_and_label_edit(tmp_path, monkeypatch):
    _, client = _wire_temp_app(tmp_path, monkeypatch)

    # Seed two full-tank refuels: 100 km on 10 L at 100 INR/L => est_cost_per_km = 10.0
    assert client.post("/api/refuels", json={
        "event_time": "2026-12-01 08:00:00",
        "odometer_km": 1000.0,
        "liters_actual": 20.0,
        "price_per_l": 100.0,
        "is_full_tank": True,
    }).status_code == 201
    assert client.post("/api/refuels", json={
        "event_time": "2026-12-10 08:00:00",
        "odometer_km": 1100.0,
        "liters_actual": 10.0,
        "price_per_l": 100.0,
        "is_full_tank": True,
    }).status_code == 201

    # Explicit zero cost must stay 0.0 everywhere (not overwritten by est_cost_per_km)
    r_free = client.post("/api/trips", json={
        "title": "Free Shuttle",
        "start_time": "2026-12-21 09:00:00",
        "end_time": "2026-12-21 10:00:00",
        "distance_km": 20.0,
        "duration_min": 60.0,
        "trip_cost": 0,
    })
    assert r_free.status_code == 201
    free_id = r_free.get_json()["trip"]["id"]
    free_list = next(t for t in r_free.get_json()["dashboard"]["fuelio"]["trips"] if t["id"] == free_id)
    assert free_list["trip_cost"] == 0.0
    assert free_list["trip_cost_km"] == 0.0
    assert free_list["trip_cost_estimated"] is False
    free_detail = client.get(f"/api/journeys/{free_id}?source=manual").get_json()
    assert free_detail["trip_cost"] == 0.0
    assert free_detail["trip_cost_estimated"] is False

    # Omitted/null cost should be estimated consistently across list, detail, compare & export
    r_auto = client.post("/api/trips", json={
        "title": "Auto Est Run",
        "start_time": "2026-12-22 09:00:00",
        "end_time": "2026-12-22 10:00:00",
        "distance_km": 15.0,
        "duration_min": 30.0,
        "trip_cost": None,
    })
    assert r_auto.status_code == 201
    auto_id = r_auto.get_json()["trip"]["id"]
    auto_list = next(t for t in r_auto.get_json()["dashboard"]["fuelio"]["trips"] if t["id"] == auto_id)
    assert auto_list["trip_cost"] == 150.0
    assert auto_list["trip_cost_estimated"] is True
    auto_detail = client.get(f"/api/journeys/{auto_id}?source=manual").get_json()
    assert auto_detail["trip_cost"] == 150.0
    assert auto_detail["trip_cost_estimated"] is True
    cmp_j = client.get(f"/api/trips/compare?a=manual:{free_id}&b=manual:{auto_id}").get_json()
    assert cmp_j["a"]["trip_cost"] == 0.0 and cmp_j["a"]["trip_cost_estimated"] is False
    assert cmp_j["b"]["trip_cost"] == 150.0 and cmp_j["b"]["trip_cost_estimated"] is True
    exp_j = client.get(f"/api/journeys/{auto_id}/export.json?source=manual").get_json()
    assert exp_j["trip_cost"] == 150.0 and exp_j["trip_cost_estimated"] is True

    # Paid trip saves trip_cost_km; label-only PATCH preserves title; coords update works
    r_paid = client.post("/api/trips", json={
        "title": "Airport Run",
        "start_time": "2026-12-23 06:00:00",
        "end_time": "2026-12-23 07:00:00",
        "distance_km": 50.0,
        "duration_min": 60.0,
        "trip_cost": 500.0,
    })
    assert r_paid.status_code == 201
    paid_trip = r_paid.get_json()["trip"]
    assert paid_trip["trip_cost_km"] == 10.0
    r_patch = client.patch(f"/api/journeys/{paid_trip['id']}", json={
        "source": "manual",
        "label": "Early Flight",
        "notes": "Smooth drive",
        "start_lat": 19.076,
        "start_lon": 72.8777,
        "end_lat": 19.0896,
        "end_lon": 72.8656,
    })
    assert r_patch.status_code == 200
    patched = r_patch.get_json()["trip"]
    assert patched["title"] == "Airport Run"
    assert patched["label"] == "Early Flight"
    assert patched["notes"] == "Smooth drive"
    assert patched["trip_cost_km"] == 10.0
    paid_detail = client.get(f"/api/journeys/{paid_trip['id']}?source=manual").get_json()
    assert len(paid_detail["points"]) == 2


def test_f09_gpx_empty_and_tz_and_bluelink_patch_dashboard(tmp_path, monkeypatch):
    _, client = _wire_temp_app(tmp_path, monkeypatch)
    with hub_app.store._connect() as conn:
        jid = conn.execute(
            "INSERT INTO journeys (start_time, end_time, status, start_odo_km, end_odo_km, distance_km, duration_min, point_count)"
            " VALUES ('2026-12-20 10:00:00', '2026-12-20 10:30:00', 'completed', 100.0, 112.0, 12.0, 30.0, 0)"
        ).lastrowid

    # 0-GPS Bluelink journey must return 400 JSON instead of empty GPX XML
    gpx_empty = client.get(f"/api/journeys/{jid}/export.gpx")
    assert gpx_empty.status_code == 400
    assert "No GPS" in gpx_empty.get_json()["error"]

    # Bluelink PATCH returns dashboard + trip alongside top-level fields
    patch_r = client.patch(f"/api/journeys/{jid}", json={
        "source": "bluelink",
        "label": "Office Commute",
        "notes": "Steady cruise",
    })
    assert patch_r.status_code == 200
    pj = patch_r.get_json()
    assert pj["label"] == "Office Commute"
    assert pj["trip"]["label"] == "Office Commute"
    assert "dashboard" in pj and "fuelio" in pj["dashboard"]

    # Existing Z/offset timestamp must not get +05:30 appended twice
    with hub_app.store._connect() as conn:
        conn.execute(
            "INSERT INTO location_points (location_time, lat, lon, point_source, journey_id)"
            " VALUES ('2026-12-20 10:05:00', 19.07, 72.87, 'vehicle', ?),"
            "        ('2026-12-20T10:20:00Z', 19.08, 72.88, 'vehicle', ?)",
            (jid, jid),
        )
    gpx_ok = client.get(f"/api/journeys/{jid}/export.gpx")
    assert gpx_ok.status_code == 200
    xml = gpx_ok.data.decode("utf-8")
    assert "<time>2026-12-20T10:05:00+05:30</time>" in xml
    assert "<time>2026-12-20T10:20:00Z</time>" in xml
    assert "Z+05:30" not in xml


def test_f09_gap_bridge_no_start_time_collision(tmp_path, monkeypatch):
    _wire_temp_app(tmp_path, monkeypatch)
    with hub_app.store._connect() as conn:
        conn.executemany(
            "INSERT INTO telemetry_snapshots (vehicle_time, fetched_at, source, odometer_km, ignition1, wheel_speed_kmh, parking_position)"
            " VALUES (?, ?, 'cached', ?, ?, ?, ?)",
            [
                ("2026-12-20 08:00:00", "2026-12-20 08:00:00", 100.0, 1, 40.0, 0),
                ("2026-12-20 13:00:00", "2026-12-20 13:00:00", 125.0, 0, 0.0, 1),
            ],
        )
    hub_app.store.rebuild_journeys()
    with hub_app.store._connect() as conn:
        rows = [dict(r) for r in conn.execute("SELECT start_time, end_time, status, distance_km FROM journeys ORDER BY start_time").fetchall()]
    assert len(rows) == 1
    assert rows[0]["status"] == "recovered"
    assert rows[0]["distance_km"] == 25.0

    # With a 2-row active segment before a >3h gap, BOTH segments must survive
    with hub_app.store._connect() as conn:
        conn.execute("DELETE FROM telemetry_snapshots")
        conn.execute("DELETE FROM journeys")
        conn.executemany(
            "INSERT INTO telemetry_snapshots (vehicle_time, fetched_at, source, odometer_km, ignition1, wheel_speed_kmh, parking_position)"
            " VALUES (?, ?, 'cached', ?, ?, ?, ?)",
            [
                ("2026-12-20 08:00:00", "2026-12-20 08:00:00", 100.0, 1, 40.0, 0),
                ("2026-12-20 08:05:00", "2026-12-20 08:05:00", 103.0, 1, 35.0, 0),
                ("2026-12-20 13:00:00", "2026-12-20 13:00:00", 128.0, 0, 0.0, 1),
            ],
        )
    hub_app.store.rebuild_journeys()
    with hub_app.store._connect() as conn:
        rows = [dict(r) for r in conn.execute("SELECT start_time, status, distance_km FROM journeys ORDER BY start_time").fetchall()]
    assert [(r["start_time"], r["status"], r["distance_km"]) for r in rows] == [
        ("2026-12-20 08:00:00", "completed", 3.0),
        ("2026-12-20 08:05:00", "recovered", 25.0),
    ]


def _cached_history(seq):
    from time_utils import IST
    from datetime import datetime, timedelta

    now = datetime.now(IST)
    with hub_app.store._connect() as conn:
        for offset, odo, speed in seq:
            stamp = (now + timedelta(minutes=offset)).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute("""INSERT INTO telemetry_snapshots
                (vehicle_time,fetched_at,source,odometer_km,wheel_speed_kmh,ignition1,sleep_mode)
                VALUES (?,?,'cached',?,?,?,?)""",
                (stamp, stamp, odo, max(speed, 0), int(speed >= 0), int(speed == -1)))
    hub_app.store.update_settings({"merge_stop_gap_min": 0, "journey_gap_min": 15})


def _history():
    with hub_app.store._connect() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM journeys ORDER BY start_time")]


def test_merge_preview_split_and_partial_update(tmp_path, monkeypatch):
    _, c = _wire_temp_app(tmp_path, monkeypatch)
    _cached_history([(-90, 100, 20), (-88, 101, 20), (-86, 101, -2), (-83, 103, 25), (-81, 105, 25)])
    for i, row in enumerate(_history()):
        hub_app.store.update_journey_meta(row["id"], f"Title {i}", f"Note {i}")
    original = _history()
    preview = c.get("/api/journeys/preview?gap=15&merge=10").get_json()
    assert preview["archived"] == 1 and preview["after"] == 1
    assert _history() == original
    hub_app.store.update_settings({"merge_stop_gap_min": 10})
    hub_app.store.rebuild_journeys()
    assert len(_history()) == 1
    hub_app.store.update_settings({"merge_stop_gap_min": 0})
    assert _history() == original
    url = "/api/journeys/" + str(original[0]["id"])
    rev = c.get(url).get_json()["revision"]
    assert c.patch(url, json={"revision": rev, "label": "Edited"}).get_json()["notes"] == "Note 0"
    assert c.patch(url, json={"revision": rev, "notes": "stale"}).status_code == 409
    assert c.patch(url, json={"notes": None}).get_json()["label"] == "Edited"
    with hub_app.store._connect() as db:
        db.execute("DELETE FROM telemetry_snapshots")
    result = c.post("/api/journeys/rebuild").get_json()
    assert result["skipped"] and result["retained"] == 2


def test_reconcile_unknown_distance_without_score(tmp_path, monkeypatch):
    _, c = _wire_temp_app(tmp_path, monkeypatch)
    _cached_history([(-90, 100, 20), (-85, 102, 20), (-30, 115, 30), (-25, 118, 30)])
    assert [(r["status"], r["distance_km"]) for r in _history()] == [
        ("completed", 2), ("completed", 13), ("completed", 3)]
    dash = c.get("/api/dashboard").get_json()
    assert dash["analytics"]["total_trip_min"] == 10
    assert dash["smart"]["driving_score_trips"] == 2
    assert dash["fuelio"]["stats"]["sparse_gap_km"] == 13


def test_parked_idle_short_future_and_unrecorded_gps(tmp_path, monkeypatch):
    _, c = _wire_temp_app(tmp_path, monkeypatch)
    _cached_history([(-155, 500, -1), (-55, 520, -1), (-50, 520.2, -1),
                     (-40, 520.2, 0), (-36, 520.2, 0), (80, 530, 20), (90, 535, 20)])
    rows = _history()
    assert [(r["quality"], r["distance_km"]) for r in rows] == [("sparse", 20), ("sparse", 0.2)]
    dash = c.get("/api/dashboard").get_json()
    assert dash["smart"]["driving_score_trips"] == dash["analytics"]["total_trip_min"] == 0
    with hub_app.store._connect() as db:
        db.execute("UPDATE journeys SET start_lat=12, start_lon=72, end_lat=13, end_lon=74")
    url = "/api/journeys/" + str(rows[0]["id"])
    assert not c.get(url).get_json()["points"]
    assert c.get(url + "/export.gpx").status_code == 400


def test_manual_clock_coordinates_revision_and_identity(tmp_path, monkeypatch):
    _, c = _wire_temp_app(tmp_path, monkeypatch)
    data = dict(title="First", start_time="2025-01-01 23:30:17", distance_km=30)
    for bad in [dict(vehicle_id=999), dict(start_lat=0), dict(start_time=data["start_time"] + "x"),
                dict(duration_min=90, end_time="2025-01-02 00:30:17"), dict(duration_min=1)]:
        assert c.post("/api/trips", json={**data, **bad}).status_code == 400
    record = c.post("/api/trips", json=dict(data, duration_min=60, end_lat=0, end_lon=20)).get_json()["trip"]
    assert record["end_time"] == "2025-01-02 00:30:17"
    url = "/api/journeys/" + str(record["id"])
    assert c.get(url + "?source=external").status_code == 404
    payload = dict(source="manual", title="Second", revision=record["revision"])
    changed = c.patch(url, json=payload).get_json()["trip"]
    assert changed["label"] == "Second" and changed["start_time"] == data["start_time"]
    assert c.patch(url, json=payload).status_code == 409
    assert c.patch(url, json={"source": "external", "title": "wrong"}).status_code == 404
    uid = f"manual:{record['id']}"
    assert c.get(f"/api/trips/compare?a={uid}&b={uid}").status_code == 400
    dash = c.post("/api/trips", json=data).get_json()["dashboard"]["fuelio"]
    assert dash["stats"]["all_trips_avg_speed"] == 30
    assert next(t for t in dash["trips"] if t["uid"] == uid)["point_count"] == 1


def test_outlier_and_parking_do_not_create_phantom_activity(tmp_path, monkeypatch):
    _, c = _wire_temp_app(tmp_path, monkeypatch)
    _cached_history([(-70, 100, 0), (-65, 100, 0), (-60, 100, 0),
                     (-6, 100, 25), (-4, 101, 25), (-2, 101, -1)])
    with hub_app.store._connect() as db:
        times = db.execute("SELECT vehicle_time FROM telemetry_snapshots ORDER BY vehicle_time LIMIT 3").fetchall()
        for row, lat in zip(times, [12, 13, 12]):
            db.execute("INSERT INTO location_points(location_time,lat,lon,point_source) VALUES(?,?,72,'vehicle')",
                       (row["vehicle_time"], lat))
    hub_app.store.rebuild_journeys()
    assert [(r["status"], r["distance_km"]) for r in _history()] == [("completed", 1)]
    assert c.get("/api/dashboard").get_json()["analytics"]["active_journey"] is None


def test_route_provenance_and_offline_fallback(tmp_path, monkeypatch):
    _, c = _wire_temp_app(tmp_path, monkeypatch)
    t = c.post("/api/trips", json=dict(title="Two stops", start_lat=0, start_lon=50,
                                       end_lat=0, end_lon=51)).get_json()["trip"]
    url = f"/api/journeys/{t['id']}/route?source=manual"
    monkeypatch.setattr(hub_app, "get_feature_flags", lambda *_: {"external_location": True})

    def offline(_):
        raise OSError("private provider message")

    monkeypatch.setattr(hub_app, "fetch_osrm_road_route", offline)
    resp = c.get(url).get_json()
    assert resp["kind"] == "endpoints" and resp["error"] == "Road estimate unavailable."
    monkeypatch.setattr(hub_app, "fetch_osrm_road_route", lambda pts: dict(points=pts, estimated=True))
    assert c.get(url).get_json()["kind"] == "estimated"


def test_phone_fixes_jump_filter_avg_speed_and_accuracy(tmp_path, monkeypatch):
    from datetime import datetime, timedelta
    from time_utils import IST

    _, c = _wire_temp_app(tmp_path, monkeypatch)
    # 120s drive window so a valid Bluelink trip exists to fuse with.
    base = datetime.now(IST) - timedelta(minutes=20)
    with hub_app.store._connect() as conn:
        t0 = base.strftime("%Y-%m-%d %H:%M:%S")
        t1 = (base + timedelta(seconds=120)).strftime("%Y-%m-%d %H:%M:%S")
        conn.executemany(
            "INSERT INTO telemetry_snapshots (vehicle_time, fetched_at, source, odometer_km, wheel_speed_kmh, ignition1)"
            " VALUES (?, ?, 'cached', ?, ?, 1)",
            [(t0, t0, 500.0, 20.0), (t1, t1, 501.0, 0.0)],
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS phone_fixes ("
            "  trip TEXT NOT NULL, t INTEGER NOT NULL, lat REAL NOT NULL, lon REAL NOT NULL,"
            "  accuracy REAL NOT NULL DEFAULT 0, speed REAL NOT NULL DEFAULT 0, ended INTEGER NOT NULL DEFAULT 0,"
            "  PRIMARY KEY (trip, t))"
        )
        ms0 = int(base.timestamp() * 1000)
        # Include 1 bad accuracy fix (90m) + 1 teleport jump (~111 km in 10s)
        conn.executemany(
            "INSERT INTO phone_fixes (trip, t, lat, lon, accuracy, speed, ended) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("gps_test_trip_01", ms0, 19.0700, 72.8700, 6.0, 20.0, 0),
                ("gps_test_trip_01", ms0 + 10_000, 19.0710, 72.8710, 90.0, 30.0, 0),   # rejected: accuracy > 50
                ("gps_test_trip_01", ms0 + 20_000, 20.0700, 72.8700, 5.0, 95.0, 0),    # rejected: teleport spike
                ("gps_test_trip_01", ms0 + 40_000, 19.0725, 72.8725, 7.0, 40.0, 1),    # accepted (40s total, <1m)
            ],
        )
    hub_app.store.rebuild_journeys()
    rows = _history()
    assert len(rows) == 1
    j = rows[0]
    assert j["quality"] == "phone_fused"
    assert j["point_count"] == 2  # spike + inaccurate fix excluded
    assert j["max_speed_kmh"] == 40.0
    # Average speed must NOT silently copy max_speed (40.0) when duration < 1 min!
    assert j["avg_speed_kmh"] == 30.0
    detail = c.get(f"/api/journeys/{j['id']}?source=bluelink").get_json()
    assert detail["points"][0]["accuracy_m"] == 6.0


def test_upgrades_1_3_5_live_phone_only_and_geofence_naming(tmp_path, monkeypatch):
    from datetime import datetime, timedelta
    import time
    from time_utils import IST
    from hybrid_gps import read_live_phone_trip

    _, c = _wire_temp_app(tmp_path, monkeypatch)
    # Seed a Bluelink snapshot 6h ago so rebuild_journeys runs without skipping
    old_t = (datetime.now(IST) - timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")
    now_ms = int(time.time() * 1000)
    with hub_app.store._connect() as conn:
        conn.execute(
            "INSERT INTO telemetry_snapshots (vehicle_time, fetched_at, source, odometer_km, wheel_speed_kmh, ignition1)"
            " VALUES (?, ?, 'cached', 1000.0, 0.0, 0)",
            (old_t, old_t),
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS phone_fixes ("
            "  trip TEXT NOT NULL, t INTEGER NOT NULL, lat REAL NOT NULL, lon REAL NOT NULL,"
            "  accuracy REAL NOT NULL DEFAULT 0, speed REAL NOT NULL DEFAULT 0, ended INTEGER NOT NULL DEFAULT 0,"
            "  PRIMARY KEY (trip, t))"
        )
        # Unmatched live phone drive (~1.4 km over 2 min, active right now)
        conn.executemany(
            "INSERT INTO phone_fixes (trip, t, lat, lon, accuracy, speed, ended) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("gps_live_only_01", now_ms - 120_000, 19.0760, 72.8777, 5.0, 28.0, 0),
                ("gps_live_only_01", now_ms - 60_000, 19.0820, 72.8777, 5.0, 35.0, 0),
                ("gps_live_only_01", now_ms - 10_000, 19.0890, 72.8777, 5.0, 42.0, 0),
            ],
        )

    # Upgrade #1: live_phone_trip reader returns active live drive
    live = read_live_phone_trip(hub_app.db_mgr)
    assert live is not None
    assert live["trip"] == "gps_live_only_01"
    assert live["state"] == "live"
    assert live["fixes"] == 3
    assert live["last_speed_kmh"] == 42.0

    # Upgrade #3: unmatched phone trip surfaces as standalone phone_only journey
    hub_app.store.rebuild_journeys()
    rows = _history()
    assert len(rows) == 1
    assert rows[0]["quality"] == "phone_only"
    assert rows[0]["route_source"] == "phone"
    assert rows[0]["start_odo_km"] is None
    assert rows[0]["distance_km"] >= 1.0

    # Upgrade #5: saved geofences auto-name start/end & generic title locally
    trips_sample = [
        {"title": "Phone GPS Drive (+1.4 km)", "start_name": None, "end_name": None,
         "start_lat": 19.0760, "start_lon": 72.8777, "end_lat": 19.0890, "end_lon": 72.8777},
        {"title": "Custom Roadtrip", "start_name": None, "end_name": None,
         "start_lat": 19.0760, "start_lon": 72.8777, "end_lat": 19.0890, "end_lon": 72.8777},
    ]
    gfs = [
        {"name": "Home", "lat": 19.0760, "lon": 72.8777, "radius_m": 250},
        {"name": "Office", "lat": 19.0890, "lon": 72.8777, "radius_m": 250},
    ]
    hub_app._attach_geofence_place_names(trips_sample, gfs)
    assert trips_sample[0]["start_name"] == "Home"
    assert trips_sample[0]["end_name"] == "Office"
    assert trips_sample[0]["title"] == "Home → Office"
    assert trips_sample[1]["title"] == "Custom Roadtrip"  # never overwrites custom user title

    # Dashboard exposes live_phone_trip ONLY when hybrid_gps flag is ON
    assert c.get("/api/dashboard").get_json()["live_phone_trip"] is None
    c.post("/api/features", json={"flags": {"hybrid_gps": True}})
    dash_on = c.get("/api/dashboard").get_json()
    assert dash_on["live_phone_trip"]["trip"] == "gps_live_only_01"


def test_commute_clusters_baseline_and_skip_gaps(tmp_path, monkeypatch):
    _wire_temp_app(tmp_path, monkeypatch)
    sample = [
        {"start_lat": 19.0760, "start_lon": 72.8777, "end_lat": 19.1100, "end_lon": 72.8900,
         "start_name": "Home", "end_name": "Office", "distance_km": 4.2, "duration_min": 20.0,
         "trip_avg_kml": 12.0, "status": "completed", "quality": "phone_fused"},
        {"start_lat": 19.0765, "start_lon": 72.8780, "end_lat": 19.1104, "end_lon": 72.8902,
         "start_name": "Home", "end_name": "Office", "distance_km": 4.3, "duration_min": 30.0,
         "trip_avg_kml": 10.0, "status": "completed", "quality": "verified"},
        {"start_lat": 19.0760, "start_lon": 72.8777, "end_lat": 19.1100, "end_lon": 72.8900,
         "distance_km": 4.0, "duration_min": None, "status": "recovered", "quality": "recovered"},
        {"start_lat": 18.5000, "start_lon": 73.8500, "end_lat": 18.6000, "end_lon": 73.9000,
         "distance_km": 15.0, "duration_min": 40.0, "status": "completed", "quality": "verified"},
    ]
    hub_app._attach_commute_clusters(sample)
    assert sample[0]["cluster_count"] == 2
    assert sample[0]["cluster_label"] == "Home → Office"
    assert sample[0]["cluster_avg_min"] == 25.0
    assert sample[0]["cluster_delta_min"] == -5
    assert sample[1]["cluster_delta_min"] == 5
    assert sample[0]["cluster_best_kml"] == 12.0
    assert "cluster_id" not in sample[2]  # gap excluded
    assert "cluster_id" not in sample[3]  # singleton excluded
