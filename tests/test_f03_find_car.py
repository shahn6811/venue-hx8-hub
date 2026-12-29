"""Comprehensive F-03 Find Car & Phone Live GPS tests."""

from datetime import datetime, timedelta
from unittest.mock import MagicMock

import app as hub_app
from bluelink_client import BluelinkClient, _extract_snapshot
from time_utils import IST


def test_f03_fetch_location_safe_sets_timeout_and_preserves_alt_head_speed():
    bc = BluelinkClient()
    api = MagicMock()
    api.SPA_API_URL = "https://example.invalid/"
    api._get_authenticated_headers.return_value = {}
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {
        "retCode": "S",
        "resMsg": {
            "coord": {"lat": 19.076, "lon": 72.8777, "alt": 14.5},
            "head": 182.0,
            "speed": {"value": 0.0},
            "time": "20261226200000",
        },
    }
    api.session.get.return_value = resp
    veh = MagicMock()
    veh.id = "veh1"
    veh.data = {"state": {"Vehicle": {"Date": "20261226143000.000"}}}
    veh.location_latitude = 19.076
    veh.location_longitude = 72.8777
    veh.location_last_updated_at = None

    loc = bc._fetch_location_safe(api, MagicMock(), veh, 1)
    assert loc is not None
    # Verify explicit timeout was passed so Hyundai gateway cannot hang indefinitely
    assert api.session.get.call_args.kwargs.get("timeout") == 15
    veh.data["vehicleLocation"] = loc
    snap = _extract_snapshot(veh, mode="cached")
    assert snap["location"]["alt_m"] == 14.5
    assert snap["location"]["heading_deg"] == 182.0
    assert snap["location"]["location_time"] == "2026-12-26 20:00:00"


def test_f03_location_push_validates_timestamp_bounds_and_dedupes(tmp_path, monkeypatch):
    from telemetry_store import TelemetryStore
    monkeypatch.setenv("VENUE_LEGACY_PHONE_UPLOAD", "1")
    temp_store = TelemetryStore(tmp_path / "test_gps.db")
    monkeypatch.setattr(hub_app, "store", temp_store)
    client = hub_app.app.test_client()

    # Invalid & future timestamps rejected (cannot poison Find Car ordering)
    assert client.post("/api/location/push", json={"lat": 19.0, "lon": 72.8, "timestamp": "not-a-date"}).status_code == 400
    future_ts = (datetime.now(IST) + timedelta(days=365)).strftime("%Y-%m-%d %H:%M:%S")
    assert client.post("/api/location/push", json={"lat": 19.0, "lon": 72.8, "timestamp": future_ts}).status_code == 400

    # Invalid numeric bounds rejected
    assert client.post("/api/location/push", json={"lat": 19.0, "lon": 72.8, "speed_kmh": -5}).status_code == 400
    assert client.post("/api/location/push", json={"lat": 19.0, "lon": 72.8, "heading_deg": 400}).status_code == 400

    # Valid push inserts once, duplicate timestamp skips rebuild cleanly
    ok_ts = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    r1 = client.post("/api/location/push", json={"lat": 19.1234, "lon": 72.8567, "timestamp": ok_ts})
    assert r1.status_code == 201
    assert r1.get_json()["inserted"] is True
    r2 = client.post("/api/location/push", json={"lat": 19.1234, "lon": 72.8567, "timestamp": ok_ts})
    assert r2.status_code == 201
    assert r2.get_json()["inserted"] is False
