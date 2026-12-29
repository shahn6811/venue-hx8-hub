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
