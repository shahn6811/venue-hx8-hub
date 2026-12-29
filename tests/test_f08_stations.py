"""Comprehensive F-08 Petrol Stations, Favorites & On-Route Finder tests."""

from unittest.mock import patch

import app as hub_app
from db_manager import DatabaseManager
import external_apis
from fuelio_store import FuelioStore
from telemetry_store import TelemetryStore
from vault_store import CarSuperAppStore


def _wire_temp_app(tmp_path, monkeypatch):
    import telemetry_store as ts_mod
    monkeypatch.setattr(ts_mod, "LEGACY_DESKTOP_JSON_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(ts_mod, "LEGACY_JSONL_FILE", tmp_path / "missing.jsonl")
    db_path = tmp_path / "f08.db"
    ts = TelemetryStore(db_path)
    fs = FuelioStore(db_path)
    dm = DatabaseManager(db_path)
    vs = CarSuperAppStore(dm)
    monkeypatch.setattr(hub_app, "store", ts)
    monkeypatch.setattr(hub_app, "fuelio", fs)
    monkeypatch.setattr(hub_app, "db_mgr", dm)
    monkeypatch.setattr(hub_app, "vault", vs)
    return fs, hub_app.app.test_client()


def test_f08_fav_station_pair_validation_and_soft_delete(tmp_path, monkeypatch):
    _, client = _wire_temp_app(tmp_path, monkeypatch)

    # Half coordinates (lat without lon) must be rejected
    assert client.post("/api/stations", json={"name": "Bad Pump", "lat": 19.0}).status_code == 400
    assert client.post("/api/stations", json={"name": "Bad Pump", "lon": 72.8}).status_code == 400

    # Valid station without coords succeeds, deletes cleanly, 404 on repeat
    r1 = client.post("/api/stations", json={"name": "HP Express", "brand": "HP", "last_price_l": 102.5})
    assert r1.status_code == 201
    sid = r1.get_json()["station"]["id"]
    assert client.delete(f"/api/stations/{sid}").status_code == 200
    assert client.delete(f"/api/stations/{sid}").status_code == 404


def test_f08_on_route_validation_and_long_route_fallback_field(tmp_path, monkeypatch):
    _, client = _wire_temp_app(tmp_path, monkeypatch)

    # Bad coords payloads rejected with 400
    assert client.post("/api/stations/on-route", json={"coords": "not-a-list"}).status_code == 400
    assert client.post("/api/stations/on-route", json={"coords": [123]}).status_code == 400
    assert client.post("/api/stations/on-route", json={"coords": [[19.0, 72.8]], "buffer_km": float("inf")}).status_code == 400

    # Long-route fallback populates distance_from_route_km (prevents "undefined km off route")
    with patch.object(external_apis, "fetch_nearby_stations", return_value=[{"name": "Highway HP", "distance_km": 3.4}]):
        res = external_apis.fetch_stations_on_route([(18.5, 73.8), (21.0, 75.5)], buffer_km=2.0)
    assert res[0]["distance_from_route_km"] == 3.4


def test_f08_external_location_flag_and_sanitized_errors(tmp_path, monkeypatch):
    _, client = _wire_temp_app(tmp_path, monkeypatch)

    # Default external_location=False blocks outbound calls with 403
    with patch.object(hub_app, "fetch_nearby_stations", side_effect=AssertionError("must not call Overpass")), \
            patch.object(hub_app, "fetch_stations_on_route", side_effect=AssertionError("must not call Overpass")):
        assert client.post("/api/stations/nearby", json={"lat": 19.0, "lon": 72.8}).status_code == 403
        assert client.post("/api/stations/on-route", json={"coords": [[19.0, 72.8], [19.1, 72.9]]}).status_code == 403
        tp = client.post("/api/trip-planner", json={"distance_km": 50, "dest_lat": 19.1, "dest_lon": 72.9})
        assert tp.status_code == 200 and tp.get_json()["stations"] == []

    # Enabling external_location allows calls, and upstream failures do not leak raw exception strings
    assert client.post("/api/features", json={"key": "external_location", "enabled": True}).status_code == 200
    with patch.object(hub_app, "fetch_nearby_stations", side_effect=RuntimeError("secret-internal-token-trace")), \
            patch.object(hub_app, "fetch_stations_on_route", side_effect=RuntimeError("secret-internal-token-trace")):
        r_near = client.post("/api/stations/nearby", json={"lat": 19.0, "lon": 72.8})
        r_route = client.post("/api/stations/on-route", json={"coords": [[19.0, 72.8], [19.1, 72.9]]})
    assert r_near.status_code == 502 and "secret-internal-token-trace" not in r_near.get_json()["error"]
    assert r_route.status_code == 502 and "secret-internal-token-trace" not in r_route.get_json()["error"]
