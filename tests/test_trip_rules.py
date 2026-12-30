"""Tests for ported trip_rules safeguards (conflict guard, expiry, time/coord checks)."""

import pytest

import app as hub_app
from db_manager import DatabaseManager
from fuelio_store import FuelioStore
from telemetry_store import TelemetryStore
from trip_rules import TripConflict, check_coordinates, expire_active, timed, trip_times
from vault_store import CarSuperAppStore


def _wire(tmp_path, monkeypatch):
    import telemetry_store as ts_mod
    monkeypatch.setattr(ts_mod, "LEGACY_DESKTOP_JSON_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(ts_mod, "LEGACY_JSONL_FILE", tmp_path / "missing.jsonl")
    db_path = tmp_path / "rules.db"
    ts = TelemetryStore(db_path)
    fs = FuelioStore(db_path)
    dm = DatabaseManager(db_path)
    vs = CarSuperAppStore(dm)
    monkeypatch.setattr(hub_app, "store", ts)
    monkeypatch.setattr(hub_app, "fuelio", fs)
    monkeypatch.setattr(hub_app, "db_mgr", dm)
    monkeypatch.setattr(hub_app, "vault", vs)
    return ts, fs, hub_app.app.test_client()


def test_trip_rules_helpers():
    assert timed({"status": "completed", "quality": "verified", "duration_min": 12.0}) is True
    assert timed({"status": "completed", "quality": "sparse", "duration_min": 12.0}) is False
    assert timed({"status": "recovered", "quality": "recovered", "duration_min": 12.0}) is False
    assert timed({"status": "completed", "quality": "verified", "duration_min": None}) is False

    old_active = {"status": "active", "end_time": "2020-01-01 10:00:00"}
    expire_active(old_active, 20)
    assert old_active["status"] == "completed"

    with pytest.raises(ValueError):
        trip_times("2026-12-20 10:00:00", "2026-12-20 12:00:00", 150.0, 40.0)
    # Moving duration shorter than total window (e.g. drive with a stop) is allowed
    assert trip_times("2026-12-20 10:00:00", "2026-12-20 11:00:00", 30.0, 15.0)[2] == 30.0
    with pytest.raises(ValueError):
        trip_times("2026-12-20 10:00:00", "2026-12-20 10:10:00", 10.0, 60.0)
    with pytest.raises(ValueError):
        check_coordinates(19.07, None, None, None)


def test_trip_revision_conflict_409_and_self_compare_rejected(tmp_path, monkeypatch):
    ts, _, client = _wire(tmp_path, monkeypatch)
    r = client.post("/api/trips", json={
        "title": "Run A",
        "start_time": "2026-12-20 06:00:00",
        "end_time": "2026-12-20 07:00:00",
        "distance_km": 40.0,
        "duration_min": 60.0,
    })
    assert r.status_code == 201
    trip = r.get_json()["trip"]
    rev = trip["revision"]
    tid = trip["id"]

    # Reject self-comparison
    assert client.get(f"/api/trips/compare?a=manual:{tid}&b=manual:{tid}").status_code == 400
    # Reject unpaired coords on create
    assert client.post("/api/trips", json={"title": "Half Coord", "distance_km": 5.0, "start_lat": 19.07}).status_code == 400

    # Valid edit with matching revision succeeds and advances revision
    r2 = client.patch(f"/api/journeys/{tid}", json={"source": "manual", "label": "Updated", "revision": rev})
    assert r2.status_code == 200
    assert r2.get_json()["trip"]["revision"] != rev

    # Stale revision returns 409 Conflict
    r_stale = client.patch(f"/api/journeys/{tid}", json={"source": "manual", "label": "Overwrite", "revision": rev})
    assert r_stale.status_code == 409

    # Bluelink journey revision conflict check + non-string rejection
    with ts._connect() as conn:
        jid = conn.execute(
            "INSERT INTO journeys (start_time, end_time, status, distance_km, duration_min, point_count)"
            " VALUES ('2026-12-20 08:00:00', '2026-12-20 08:30:00', 'completed', 12.0, 30.0, 0)"
        ).lastrowid
    d = client.get(f"/api/journeys/{jid}?source=bluelink").get_json()
    assert client.patch(f"/api/journeys/{jid}", json={"source": "bluelink", "label": 123}).status_code == 400
    assert client.patch(f"/api/journeys/{jid}", json={"source": "bluelink", "label": "OK", "revision": d["revision"]}).status_code == 200
    assert client.patch(f"/api/journeys/{jid}", json={"source": "bluelink", "label": "Stale", "revision": d["revision"]}).status_code == 409
