"""Phase 1 & Phase 2 audit regression tests (100% isolated, zero live traffic)."""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from hyundai_kia_connect_api.exceptions import APIError

import app as hub_app
import bluelink_client as bc
import notifier
from telemetry_store import TelemetryStore


def test_find_001_isolation_blocks_winreg_and_live_vm(monkeypatch):
    # Registry reads must be disabled under pytest / VENUE_DISABLE_WINREG=1
    monkeypatch.setenv("VENUE_DISABLE_WINREG", "1")
    monkeypatch.delenv("BLUELINK_USERNAME", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    assert bc._read_env_or_user_reg("BLUELINK_USERNAME", "") == ""
    assert notifier._read_secret("TELEGRAM_BOT_TOKEN") == ""

    # Unmocked BluelinkClient._ensure_vm must refuse to instantiate VehicleManager
    monkeypatch.setenv("VENUE_DISABLE_LIVE_VEHICLE", "1")
    monkeypatch.setenv("BLUELINK_USERNAME", "synthetic@example.invalid")
    monkeypatch.setenv("BLUELINK_PASSWORD", "synthetic-not-real")
    client = bc.BluelinkClient()
    with pytest.raises(RuntimeError, match="disabled"):
        client._ensure_vm()


def test_find_006_provider_pin_rejection_keeps_cooldown(monkeypatch, tmp_path):
    store = TelemetryStore(tmp_path / "p1.db")
    monkeypatch.setattr(hub_app, "store", store)
    monkeypatch.setattr(hub_app.poller, "store", store)
    monkeypatch.setattr(hub_app, "get_feature_flags", lambda *_: {"bluelink_remote_controls": True})

    client = bc.BluelinkClient()
    vm = Mock()
    vm.token = SimpleNamespace(pin="0000", control_token="old", control_token_expiry=9999999999)
    vm.vehicles = {"vid1": SimpleNamespace(id="vid1")}
    vm.lock.side_effect = APIError("Invalid PIN from upstream")
    monkeypatch.setattr(client, "_ensure_vm", lambda: vm)
    monkeypatch.setattr(client, "_check_circuit_breaker", lambda: None)
    monkeypatch.setattr(hub_app.poller, "client", client)

    c = hub_app.app.test_client()
    r1 = c.post("/api/remote/command", json={"action": "lock", "pin": "9999"})
    assert r1.status_code == 400
    assert "pin" in r1.get_json()["error"].lower()
    # Second immediate call MUST be blocked by 30s cooldown (never cleared on provider PIN error!)
    r2 = c.post("/api/remote/command", json={"action": "lock", "pin": "1111"})
    assert r2.status_code == 429
    assert vm.lock.call_count == 1


def test_find_007_atomic_cross_worker_remote_cooldown(tmp_path):
    db_path = tmp_path / "race.db"
    s1 = TelemetryStore(db_path)
    s2 = TelemetryStore(db_path)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda s: s.reserve_remote_cooldown(30), [s1, s2]))
    winners = [r for r in results if r]
    assert len(winners) == 1
    assert s1.reserve_remote_cooldown(30) is None


@pytest.mark.parametrize("bad_dur", [0, -5, 11, 999, 5.5, True, "5"])
def test_find_008_strict_remote_duration_validation(monkeypatch, tmp_path, bad_dur):
    store = TelemetryStore(tmp_path / "dur.db")
    monkeypatch.setattr(hub_app, "store", store)
    monkeypatch.setattr(hub_app, "get_feature_flags", lambda *_: {"bluelink_remote_controls": True})
    monkeypatch.setattr(hub_app.poller.client, "execute_remote_command", Mock(side_effect=AssertionError("must not run")))
    c = hub_app.app.test_client()
    r = c.post("/api/remote/command", json={"action": "start_engine", "confirmed": True, "duration_min": bad_dur})
    assert r.status_code == 400


def test_find_009_recursive_sentry_scrubbing():
    event = {
        "request": {
            "query_string": "token=secret",
            "headers": {"Authorization": "Bearer real", "Accept": "application/json"},
            "data": {"nested": {"vin": "MALSYNTH00000001", "lat": 25.43, "lon": 83.67, "ok": 1}},
        },
        "extra": {"vehicle": {"pin": "4321", "api_key": "abc", "note": "keep"}},
        "breadcrumbs": {"values": [{"data": {"latitude": 25.4, "longitude": 83.6, "msg": "hi"}}]},
    }
    scrubbed = hub_app._scrub_sentry_event(event)
    text = str(scrubbed)
    for leak in ("MALSYNTH00000001", "25.43", "83.67", "4321", "abc", "25.4", "83.6", "Bearer real"):
        assert leak not in text
    assert scrubbed["request"]["data"]["nested"]["ok"] == 1
    assert scrubbed["extra"]["vehicle"]["note"] == "keep"


def test_find_010_batch_features_rejects_unknown_keys(monkeypatch, tmp_path):
    store = TelemetryStore(tmp_path / "feat.db")
    monkeypatch.setattr(hub_app, "store", store)
    c = hub_app.app.test_client()
    r = c.post("/api/features", json={"flags": {"smart_insights": True, "typo_nonexistent": True}})
    assert r.status_code == 400
    assert "typo_nonexistent" in r.get_json()["error"]


def test_find_011_csv_import_filler_neck_margin_and_upper_bound(tmp_path):
    from fuelio_store import FuelioStore
    db_path = tmp_path / "csv.db"
    TelemetryStore(db_path)
    fs = FuelioStore(db_path)
    ok_csv = (
        "## Log\nDate,Odo (km),Fuel (l),Price,Full\n"
        "2025-01-01 10:00,1000,45.51,4551,1\n"
    )
    res = fs.import_fuelio_csv(ok_csv)
    assert res["refuels_imported"] == 1
    bad_csv = (
        "## Log\nDate,Odo (km),Fuel (l),Price,Full\n"
        "2025-01-02 10:00,1400,50.0,5000,1\n"
    )
    with pytest.raises(ValueError, match="tank capacity"):
        fs.import_fuelio_csv(bad_csv)


def test_find_012_fine_dust_alert_hides_missing_level(tmp_path):
    st = TelemetryStore(tmp_path / "dust.db")
    st.record_snapshot({
        "vehicle_time": "2026-12-30 10:00:00",
        "fetched_at": "2026-12-30 10:00:00",
        "source": "cached",
        "fine_dust_pm": 145,
        "fine_dust_level": None,
        "sleep_mode": 1,
    })
    dash = st.get_dashboard_payload(limit_snapshots=5)
    dust_alerts = [a for a in dash["analytics"]["alerts"] if "Fine Dust" in a["title"]]
    assert dust_alerts
    assert "None" not in dust_alerts[0]["detail"]
    assert "level" not in dust_alerts[0]["detail"]


def _make_full_store(monkeypatch, db_path):
    from db_manager import DatabaseManager
    from fuelio_store import FuelioStore
    from vault_store import CarSuperAppStore
    store = TelemetryStore(db_path)
    fuelio = FuelioStore(db_path)
    db_mgr = DatabaseManager(db_path)
    vault = CarSuperAppStore(db_mgr)
    monkeypatch.setattr(hub_app, "store", store)
    monkeypatch.setattr(hub_app, "db_mgr", db_mgr)
    monkeypatch.setattr(hub_app, "fuelio", fuelio)
    monkeypatch.setattr(hub_app, "vault", vault)
    return store


def _seed_12v(store: TelemetryStore, pct, age_hours: float = 0.0):
    from datetime import datetime, timedelta
    from time_utils import IST
    ts = (datetime.now(IST) - timedelta(hours=age_hours)).strftime("%Y-%m-%d %H:%M:%S")
    store.record_snapshot({"vehicle_time": ts, "fetched_at": ts, "source": "cached", "battery_12v_pct": pct})


def _mock_ok_fetch(monkeypatch, poller):
    mock_client = Mock()
    from datetime import datetime
    from time_utils import IST
    now_s = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    mock_client.fetch_telemetry.return_value = {
        "snapshot": {"vehicle_time": now_s, "fetched_at": now_s, "source": "force", "battery_12v_pct": 85},
        "maintenance": [],
    }
    mock_client.fetch_official_trips.return_value = {}
    monkeypatch.setattr(poller, "client", mock_client)
    return mock_client


@pytest.mark.parametrize("pct,expect_ok", [(64, False), (65, True), (85, True)])
def test_find_002_wake_12v_hard_floor_boundary(monkeypatch, tmp_path, pct, expect_ok):
    from poller import AdaptivePoller
    store = _make_full_store(monkeypatch, tmp_path / "floor.db")
    _seed_12v(store, pct, age_hours=0.1)
    poller = AdaptivePoller(Mock(), store)
    mock_client = _mock_ok_fetch(monkeypatch, poller)
    monkeypatch.setattr(hub_app, "poller", poller)
    c = hub_app.app.test_client()
    # Even explicit override_stale_12v MUST NOT bypass fresh <65% hard floor!
    r = c.post("/api/poll", json={"force": True, "override_stale_12v": True})
    if expect_ok:
        assert r.status_code == 200
        assert mock_client.fetch_telemetry.call_count == 1
    else:
        assert r.status_code == 409
        body = r.get_json()["result"]
        assert body["blocked_reason"] == "low_12v"
        assert mock_client.fetch_telemetry.call_count == 0
        assert store.wake_status(120)["today"] == 0


@pytest.mark.parametrize("pct,age_h", [(None, 0.0), (80, 30.0), (50, 30.0)])
def test_find_002_missing_or_stale_12v_requires_explicit_override(monkeypatch, tmp_path, pct, age_h):
    from poller import AdaptivePoller
    store = _make_full_store(monkeypatch, tmp_path / "stale.db")
    if pct is not None:
        _seed_12v(store, pct, age_hours=age_h)
    poller = AdaptivePoller(Mock(), store)
    mock_client = _mock_ok_fetch(monkeypatch, poller)
    monkeypatch.setattr(hub_app, "poller", poller)
    c = hub_app.app.test_client()

    # Non-boolean / cached-mode override rejected with 400
    assert c.post("/api/poll", json={"force": True, "override_stale_12v": "yes"}).status_code == 400
    assert c.post("/api/poll", json={"force": False, "override_stale_12v": True}).status_code == 400

    # Without override -> 409
    r1 = c.post("/api/poll", json={"force": True})
    assert r1.status_code == 409
    assert r1.get_json()["result"]["needs_stale_12v_override"] is True
    assert mock_client.fetch_telemetry.call_count == 0

    # With explicit override -> 200
    r2 = c.post("/api/poll", json={"force": True, "override_stale_12v": True})
    assert r2.status_code == 200
    assert mock_client.fetch_telemetry.call_count == 1


def test_find_002_daily_wake_budget_and_concurrent_race(monkeypatch, tmp_path):
    from poller import AdaptivePoller
    db_path = tmp_path / "budget.db"
    store = _make_full_store(monkeypatch, db_path)
    _seed_12v(store, 85, age_hours=0.1)
    # Seed 5 expired wake attempts inside the last 24h window
    with store._connect() as conn:
        for i in range(5):
            conn.execute(
                """INSERT INTO wake_attempts(id, reserved_at, protected_until, outcome)
                   VALUES (?, datetime('now','+330 minutes','-3 hours'),
                           datetime('now','+330 minutes','-2 hours'), 'status_received')""",
                (f"old-{i}",),
            )
    # Concurrent race for slot #6 must allow exactly 1 winner
    s1, s2 = TelemetryStore(db_path), TelemetryStore(db_path)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda s: s.reserve_wake(120, f"race-{id(s)}"), [s1, s2]))
    assert sum(1 for ok in results if ok) == 1
    # Expire cooldown on slot #6 and confirm slot #7 is rejected with 429 daily_budget
    with store._connect() as conn:
        conn.execute(
            """UPDATE wake_attempts
               SET reserved_at = datetime('now','+330 minutes','-2 hours'),
                   protected_until = datetime('now','+330 minutes','-1 hours')"""
        )
    poller = AdaptivePoller(Mock(), store)
    mock_client = _mock_ok_fetch(monkeypatch, poller)
    monkeypatch.setattr(hub_app, "poller", poller)
    r = hub_app.app.test_client().post("/api/poll", json={"force": True})
    assert r.status_code == 429
    assert r.get_json()["result"]["blocked_reason"] == "daily_budget"
    assert mock_client.fetch_telemetry.call_count == 0
    assert poller.get_status()["wake_budget_remaining"] == 0


def test_find_002_remote_start_blocked_below_65_but_lock_and_cached_allowed(monkeypatch, tmp_path):
    from poller import AdaptivePoller
    store = _make_full_store(monkeypatch, tmp_path / "remote_floor.db")
    _seed_12v(store, 60, age_hours=0.1)
    poller = AdaptivePoller(Mock(), store)
    mock_client = _mock_ok_fetch(monkeypatch, poller)
    mock_client.pin_configured.return_value = True
    mock_client.execute_remote_command.return_value = {"ok": True, "action": "lock", "outcome": "sent", "summary": "Locked."}
    monkeypatch.setattr(hub_app, "poller", poller)
    monkeypatch.setattr(hub_app, "get_feature_flags", lambda *_: {"bluelink_remote_controls": True})
    c = hub_app.app.test_client()

    # start_engine blocked even with override_stale_12v=True and MUST NOT burn cooldown
    r_start = c.post("/api/remote/command", json={"action": "start_engine", "confirmed": True, "override_stale_12v": True})
    assert r_start.status_code == 409
    assert r_start.get_json()["blocked_reason"] == "low_12v"
    assert mock_client.execute_remote_command.call_count == 0

    # lock MUST still succeed immediately!
    r_lock = c.post("/api/remote/command", json={"action": "lock"})
    assert r_lock.status_code == 200
    assert mock_client.execute_remote_command.call_count == 1

    # cached poll MUST still succeed below 65%!
    r_cached = c.post("/api/poll", json={"force": False})
    assert r_cached.status_code == 200
    assert mock_client.fetch_telemetry.call_count == 1


def test_find_002_remote_start_missing_12v_requires_override(monkeypatch, tmp_path):
    from poller import AdaptivePoller
    store = TelemetryStore(tmp_path / "remote_stale.db")
    poller = AdaptivePoller(Mock(), store)
    mock_client = _mock_ok_fetch(monkeypatch, poller)
    mock_client.pin_configured.return_value = True
    mock_client.execute_remote_command.return_value = {"ok": True, "action": "start_engine", "outcome": "sent", "summary": "Started."}
    monkeypatch.setattr(hub_app, "store", store)
    monkeypatch.setattr(hub_app, "poller", poller)
    monkeypatch.setattr(hub_app, "get_feature_flags", lambda *_: {"bluelink_remote_controls": True})
    c = hub_app.app.test_client()

    assert c.post("/api/remote/command", json={"action": "start_engine", "confirmed": True, "override_stale_12v": "bad"}).status_code == 400
    r1 = c.post("/api/remote/command", json={"action": "start_engine", "confirmed": True})
    assert r1.status_code == 409
    assert r1.get_json()["needs_stale_12v_override"] is True
    assert mock_client.execute_remote_command.call_count == 0

    r2 = c.post("/api/remote/command", json={"action": "start_engine", "confirmed": True, "override_stale_12v": True})
    assert r2.status_code == 200
    assert mock_client.execute_remote_command.call_count == 1


def test_disc_001_external_api_cache_created_by_migrations(tmp_path):
    from db_manager import DatabaseManager
    db_path = tmp_path / "mig.db"
    mgr = DatabaseManager(db_path)
    with mgr.connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='external_api_cache'"
        ).fetchone()
    assert row is not None
