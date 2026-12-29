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
