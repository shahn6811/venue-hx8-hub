"""Unit & API regression tests for experimental manual-only GET /location probe (100% mocked)."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import app as hub_app
import bluelink_client as bc
from db_manager import DatabaseManager
from fuelio_store import FuelioStore
from poller import AdaptivePoller
from telemetry_store import TelemetryStore
from time_utils import FMT, IST
from vault_store import CarSuperAppStore


def _setup_app(monkeypatch, db_path, *, enabled=True, batt=85, age_h=0.1, driving=False):
    store = TelemetryStore(db_path)
    fuelio = FuelioStore(db_path)
    db_mgr = DatabaseManager(db_path)
    vault = CarSuperAppStore(db_mgr)
    poller = AdaptivePoller(Mock(), store)
    monkeypatch.setattr(hub_app, "store", store)
    monkeypatch.setattr(hub_app, "fuelio", fuelio)
    monkeypatch.setattr(hub_app, "db_mgr", db_mgr)
    monkeypatch.setattr(hub_app, "vault", vault)
    monkeypatch.setattr(hub_app, "poller", poller)
    monkeypatch.setattr(hub_app, "get_feature_flags", lambda *_: {"live_gps_locate": enabled})
    if batt is not None:
        ts = (datetime.now(IST) - timedelta(hours=age_h)).strftime(FMT)
        store.record_snapshot({
            "vehicle_time": ts,
            "fetched_at": ts,
            "source": "cached",
            "battery_12v_pct": batt,
            "ignition1": 1 if driving else 0,
            "driving_ready": driving,
            "sleep_mode": 0 if driving else 1,
        })
    return store, poller, hub_app.app.test_client()


def test_locate_tz_normalization_utc_ist_explicit_and_future():
    now_u = datetime(2027, 1, 2, 7, 0, 0, tzinfo=timezone.utc)  # 12:30:00 IST
    # Naive UTC compact string matching now_u -> converted +5h30m to IST
    ts, tz = bc._parse_live_location_time("20270102070000", now_utc=now_u)
    assert ts == "2027-01-02 12:30:00" and tz == "utc"
    # Naive IST compact string matching now_i -> kept as IST
    ts2, tz2 = bc._parse_live_location_time("20270102123000", now_utc=now_u)
    assert ts2 == "2027-01-02 12:30:00" and tz2 == "ist"
    # Explicit Z -> converted to IST
    ts3, tz3 = bc._parse_live_location_time("2027-01-02T06:55:00Z", now_utc=now_u)
    assert ts3 == "2027-01-02 12:25:00" and tz3 == "explicit"
    # Future timestamp -> rejected
    ts4, tz4 = bc._parse_live_location_time("20270102140000", now_utc=now_u)
    assert ts4 is None and tz4 == "invalid_future"


def test_locate_flag_validation_and_12v_safety(monkeypatch, tmp_path):
    _, poller, c = _setup_app(monkeypatch, tmp_path / "off.db", enabled=False)
    assert c.post("/api/location/locate", json={"confirmed": True}).status_code == 403

    # Validation
    store, poller, c = _setup_app(monkeypatch, tmp_path / "low.db", enabled=True, batt=60, age_h=0.1, driving=False)
    poller.client.probe_live_location.return_value = {"ok": True, "outcome": "ok", "http_status": 200, "tz_detected": "utc",
                                                      "fix": {"location_time": "2027-01-02 12:30:00", "lat": 25.45, "lon": 83.69}}
    assert c.post("/api/location/locate", json={}).status_code == 400
    assert c.post("/api/location/locate", json={"confirmed": True, "extra": 1}).status_code == 400
    assert c.post("/api/location/locate", json={"confirmed": True, "override_stale_12v": "yes"}).status_code == 400
    # Parked 60% -> hard block even with override
    r_low = c.post("/api/location/locate", json={"confirmed": True, "override_stale_12v": True})
    assert r_low.status_code == 409 and r_low.get_json()["blocked_reason"] == "low_12v"
    assert poller.client.probe_live_location.call_count == 0

    # Fresh driving at 60% -> exempt (alternator charging!)
    store2, poller2, c2 = _setup_app(monkeypatch, tmp_path / "drv.db", enabled=True, batt=60, age_h=0.01, driving=True)
    now_s = datetime.now(IST).strftime(FMT)
    poller2.client.probe_live_location.return_value = {
        "ok": True, "outcome": "ok", "http_status": 200, "tz_detected": "utc",
        "fix": {"location_time": now_s, "lat": 25.45, "lon": 83.69, "alt_m": 80.0, "heading_deg": 90.0, "gps_speed_kmh": 40.0},
    }
    r_drv = c2.post("/api/location/locate", json={"confirmed": True})
    assert r_drv.status_code == 200
    assert r_drv.get_json()["result"]["tz_detected"] == "utc"
    # Second call immediately hits 300s cooldown
    assert c2.post("/api/location/locate", json={"confirmed": True}).status_code == 429
    assert poller2.client.probe_live_location.call_count == 1
    # Ensure coordinates never leak into events_log
    ev = store2.get_recent_events("gps_locate", limit=5)
    assert ev and "25.45" not in ev[0]["message"] and "83.69" not in ev[0]["message"]


def test_locate_missing_12v_override_and_atomic_budget(monkeypatch, tmp_path):
    db_path = tmp_path / "stale.db"
    store, poller, c = _setup_app(monkeypatch, db_path, enabled=True, batt=None)
    poller.client.probe_live_location.return_value = {
        "ok": True, "outcome": "ok", "http_status": 200, "tz_detected": "ist",
        "fix": {"location_time": datetime.now(IST).strftime(FMT), "lat": 25.45, "lon": 83.69},
    }
    r1 = c.post("/api/location/locate", json={"confirmed": True})
    assert r1.status_code == 409 and r1.get_json()["needs_stale_12v_override"] is True
    assert poller.client.probe_live_location.call_count == 0

    # Concurrent race for slot #6 (seed 5 expired attempts inside 24h)
    with store._connect() as conn:
        for i in range(5):
            conn.execute(
                """INSERT INTO locate_attempts(id, reserved_at, protected_until, outcome)
                   VALUES (?, datetime('now','+330 minutes','-3 hours'), datetime('now','+330 minutes','-2 hours'), 'ok')""",
                (f"old-{i}",),
            )
    s1, s2 = TelemetryStore(db_path), TelemetryStore(db_path)
    with ThreadPoolExecutor(2) as pool:
        winners = [ok for ok in pool.map(lambda s: s.reserve_locate(300, f"r-{id(s)}"), [s1, s2]) if ok]
    assert len(winners) == 1
    # Budget exhausted (6/6) -> 429 even with override
    ts = datetime.now(IST).strftime(FMT)
    store.record_snapshot({"vehicle_time": ts, "fetched_at": ts, "source": "cached", "battery_12v_pct": 85})
    assert c.post("/api/location/locate", json={"confirmed": True}).status_code == 429
    assert poller.client.probe_live_location.call_count == 0


@pytest.mark.parametrize("outcome,status_code", [("unsupported", 404), ("rate_limited", 429), ("rejected", 200)])
def test_locate_circuit_breaker_and_no_overwrite_newer_fix(monkeypatch, tmp_path, outcome, status_code):
    store, poller, c = _setup_app(monkeypatch, tmp_path / f"{outcome}.db", enabled=True, batt=85, age_h=0.1)
    poller.client.probe_live_location.return_value = {
        "ok": False, "outcome": outcome, "http_status": status_code, "res_code": "4004", "tz_detected": "",
        "error": f"Synthetic {outcome}",
    }
    r1 = c.post("/api/location/locate", json={"confirmed": True})
    assert r1.status_code in (429, 502)
    assert store.locate_status()["circuit_remaining_s"] > 0
    # Next attempt blocked before hitting client!
    r2 = c.post("/api/location/locate", json={"confirmed": True})
    assert r2.status_code == 429 and r2.get_json()["blocked_reason"] == "circuit_open"
    assert poller.client.probe_live_location.call_count == 1

    # record_location_fix never overwrites a newer pin
    t_new = "2027-01-02 12:30:00"
    t_old = "2027-01-02 10:00:00"
    assert store.record_location_fix({"location_time": t_new, "lat": 25.50, "lon": 83.70})["updated_latest"] is True
    assert store.record_location_fix({"location_time": t_old, "lat": 25.10, "lon": 83.10})["updated_latest"] is False
    latest = store.get_dashboard_payload(limit_snapshots=1)["latest"]
    assert latest["location_time"] == t_new and latest["lat"] == 25.50


def test_probe_live_location_client_parses_single_get(monkeypatch):
    client = bc.BluelinkClient()
    resp = Mock(status_code=200)
    resp.json.return_value = {
        "retCode": "S",
        "resMsg": {"gpsDetail": {"time": datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S"),
                                 "coord": {"lat": 25.43, "lon": 83.67, "alt": 78}, "head": 180, "speed": {"value": 0}}},
    }
    api = Mock()
    api.SPA_API_URL = "https://synthetic.invalid/api/v1/spa/"
    api._get_authenticated_headers.return_value = {}
    api.session.get.return_value = resp
    vm = Mock()
    vm.vehicles = {"v1": SimpleNamespace(id="v1", ccu_ccs2_protocol_support=1)}
    vm.api = api
    vm.token = object()
    monkeypatch.setattr(client, "_ensure_vm", lambda: vm)
    monkeypatch.setattr(client, "_check_circuit_breaker", lambda: None)

    out = client.probe_live_location()
    assert out["ok"] is True and out["tz_detected"] == "utc"
    assert isinstance(out["elapsed_s"], float) and out["elapsed_s"] >= 0.0
    assert api.session.get.call_count == 1
    assert api.session.get.call_args.args[0].endswith("/vehicles/v1/location")
    to = api.session.get.call_args.kwargs["timeout"]
    assert isinstance(to, tuple) and to[0] == 10.0 and 80.0 <= to[1] <= 90.0


def test_probe_live_location_requests_timeout_and_sanitized_exc_type(monkeypatch, tmp_path):
    import requests

    def _make_client(exc):
        client = bc.BluelinkClient()
        api = Mock()
        api.SPA_API_URL = "https://synthetic.invalid/api/v1/spa/"
        api._get_authenticated_headers.return_value = {}
        api.session.get.side_effect = exc
        vm = Mock()
        vm.vehicles = {"v1": SimpleNamespace(id="v1", ccu_ccs2_protocol_support=1)}
        vm.api = api
        vm.token = object()
        client._vm = vm
        monkeypatch.setattr(client, "_ensure_vm", lambda: vm)
        monkeypatch.setattr(client, "_check_circuit_breaker", lambda: None)
        return client, api

    # requests.exceptions.ReadTimeout is NOT a TimeoutError subclass — must still classify as timeout (504).
    c_to, api_to = _make_client(requests.exceptions.ReadTimeout("https://secret.example/vin-123"))
    res_to = c_to.probe_live_location()
    assert res_to["ok"] is False and res_to["outcome"] == "timeout"
    assert res_to["exc_type"] == "ReadTimeout"
    assert "secret.example" not in res_to["error"] and "vin-123" not in res_to["error"]
    assert c_to._vm is None and api_to.session.get.call_count == 1

    # ConnectionError stays transport_error, clears stale session, and leaks only class name.
    c_ce, api_ce = _make_client(requests.exceptions.ConnectionError("VIN=SECRET_999"))
    res_ce = c_ce.probe_live_location()
    assert res_ce["ok"] is False and res_ce["outcome"] == "transport_error"
    assert res_ce["exc_type"] == "ConnectionError"
    assert "SECRET_999" not in res_ce["error"]
    assert c_ce._vm is None and api_ce.session.get.call_count == 1

    # API route maps ReadTimeout -> 504 and ConnectionError -> 502 with sanitized event log & unsafe exc_type stripped.
    store1, poller1, client1 = _setup_app(monkeypatch, tmp_path / "to.db", enabled=True, batt=85, age_h=0.1)
    poller1.client.probe_live_location.return_value = res_to
    r1 = client1.post("/api/location/locate", json={"confirmed": True})
    assert r1.status_code == 504
    assert r1.get_json()["result"]["exc_type"] == "ReadTimeout"
    ev1 = store1.get_recent_events("gps_locate", limit=1)
    assert ev1 and "timeout: ReadTimeout" in ev1[0]["message"]

    store2, poller2, client2 = _setup_app(monkeypatch, tmp_path / "ce.db", enabled=True, batt=85, age_h=0.1)
    poller2.client.probe_live_location.return_value = {**res_ce, "exc_type": "Bad Type!"}
    r2 = client2.post("/api/location/locate", json={"confirmed": True})
    assert r2.status_code == 502
    assert "exc_type" not in r2.get_json()["result"]
    ev2 = store2.get_recent_events("gps_locate", limit=1)
    assert ev2 and "Bad Type!" not in ev2[0]["message"]

    # SDK ApiImplSession converts requests.Timeout -> RequestTimeoutError (subclass of APIError, NOT TimeoutError).
    from hyundai_kia_connect_api.exceptions import RequestTimeoutError
    c_sdk, api_sdk = _make_client(RequestTimeoutError("Read timed out url=https://secret.example"))
    res_sdk = c_sdk.probe_live_location()
    assert res_sdk["ok"] is False and res_sdk["outcome"] == "timeout"
    assert res_sdk["exc_type"] == "RequestTimeoutError"
    assert isinstance(res_sdk["elapsed_s"], float) and res_sdk["elapsed_s"] >= 0.0
    assert "secret.example" not in res_sdk["error"]
    assert c_sdk._vm is None and api_sdk.session.get.call_count == 1

    store3, poller3, client3 = _setup_app(monkeypatch, tmp_path / "sdkto.db", enabled=True, batt=85, age_h=0.1)
    poller3.client.probe_live_location.return_value = res_sdk
    r3 = client3.post("/api/location/locate", json={"confirmed": True})
    assert r3.status_code == 504
    assert r3.get_json()["result"]["exc_type"] == "RequestTimeoutError"
    assert isinstance(r3.get_json()["result"]["elapsed_s"], float)
    assert store3.locate_status()["circuit_remaining_s"] > 0
    ev3 = store3.get_recent_events("gps_locate", limit=1)
    assert ev3 and "timeout: RequestTimeoutError" in ev3[0]["message"] and "s, HTTP" in ev3[0]["message"]
