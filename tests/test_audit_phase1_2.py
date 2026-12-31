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
