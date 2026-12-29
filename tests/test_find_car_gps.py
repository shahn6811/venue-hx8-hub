"""Regression tests for Find Car GPS freshness overlay and security headers."""

from telemetry_store import TelemetryStore


def _base_snap(vt: str, lt: str, lat: float, lon: float) -> dict:
    return {
        "vehicle_time": vt,
        "fetched_at": vt,
        "source": "cached",
        "odometer_km": 3400.0,
        "fuel_pct": 70,
        "range_km": 400,
        "battery_12v_pct": 85,
        "sleep_mode": 1,
        "doors_ok": True,
        "all_locked": True,
        "location": {
            "lat": lat,
            "lon": lon,
            "alt_m": 10.0,
            "heading_deg": 90.0,
            "gps_speed_kmh": 0.0,
            "location_time": lt,
        },
    }


def test_find_car_updates_gps_when_vehicle_time_unchanged(tmp_path):
    store = TelemetryStore(tmp_path / "test.db")
    r1 = store.record_snapshot(_base_snap("2026-12-26 20:00:00", "2026-12-26 19:00:00", 19.0760, 72.8777))
    assert r1["inserted"] is True

    # Hyundai CCU sends the SAME vehicle_time, but a NEWER location_time
    r2 = store.record_snapshot(_base_snap("2026-12-26 20:00:00", "2026-12-26 21:30:00", 19.1136, 72.8697))
    assert r2["inserted"] is False
    assert r2["location_inserted"] is True

    latest = store.get_dashboard_payload(limit_snapshots=10)["latest"]
    assert abs(latest["lat"] - 19.1136) < 1e-5
    assert abs(latest["lon"] - 72.8697) < 1e-5
    assert latest["location_time"] == "2026-12-26 21:30:00"


def test_find_car_ignores_newer_external_phone_gps(tmp_path):
    store = TelemetryStore(tmp_path / "test.db")
    store.record_snapshot(_base_snap("2026-12-26 20:00:00", "2026-12-26 19:00:00", 19.0760, 72.8777))
    store.record_external_gps_point(19.2000, 72.9000, timestamp="2026-12-26 22:00:00")

    latest = store.get_dashboard_payload(limit_snapshots=10)["latest"]
    assert latest["lat"] == 19.076 and latest["lon"] == 72.8777
    assert latest["location_source"] == "vehicle"
    assert latest["location_time"] == "2026-12-26 19:00:00"
    assert store.get_dashboard_payload()["recent_points"][-1]["point_source"] == "vehicle"


def test_external_offsets_cross_midnight(tmp_path):
    store = TelemetryStore(tmp_path/"offset.db")
    a = store.record_external_gps_point(20, 70, timestamp="2025-12-31T22:15:00Z")
    b = store.record_external_gps_point(20, 70, timestamp="2026-01-01T03:45:00+05:30")
    assert a["location_time"] == b["location_time"] == "2026-01-01 03:45:00"
    assert not b["inserted"]


def test_security_headers_present():
    import app as hub_app

    client = hub_app.app.test_client()
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert resp.headers.get("X-Frame-Options") == "DENY"
    assert resp.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"
    assert "geolocation=(self)" in (resp.headers.get("Permissions-Policy") or "")
