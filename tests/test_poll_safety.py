"""No provider calls. Tests use disposable storage and explicit cached-mode doubles."""
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import app
from bluelink_client import BluelinkClient, _parse_vehicle_timestamp
from poller import AdaptivePoller
from telemetry_store import TelemetryStore


@pytest.fixture
def store(tmp_path):
    return TelemetryStore(tmp_path / "sync.db")


@pytest.mark.parametrize("data", ["null", "{}", '{"scheduled":', '{"force":false,"scheduld":true}'])
def test_bad_request_never_runs_poll(monkeypatch, data):
    poll = MagicMock()
    monkeypatch.setattr(app.poller, "poll_once", poll)
    assert app.app.test_client().post("/api/poll", data=data, content_type="application/json").status_code == 400
    poll.assert_not_called()


@pytest.mark.parametrize("success", [True, False])
def test_scheduled_response_minimal(monkeypatch, success):
    monkeypatch.setattr(app.poller, "poll_once", MagicMock(return_value={"ok": success, "error": "internal"}))
    monkeypatch.setattr(app, "_build_dashboard", lambda: pytest.fail("No dashboard response"))
    r = app.app.test_client().post("/api/poll", json={"force": False, "scheduled": True})
    assert r.status_code == (200 if success else 502)
    assert r.get_json() == {"mode": "cached", "ok": success, "skipped": False}


def test_missing_time_is_not_now():
    assert _parse_vehicle_timestamp({}, {}) is None
    assert _parse_vehicle_timestamp({"Date": "not-a-vehicle-date"}, {}) is None
    assert _parse_vehicle_timestamp({}, {"lastUpdateTime": 1700000000000}) == "2023-11-15 03:43:20"


def test_preserve_original_wake_window(store):
    assert store.reserve_wake(120, "attempt")
    with store._connect() as conn:
        conn.execute("""UPDATE wake_attempts SET reserved_at=datetime('now','+330 minutes','-40 seconds'),
                        protected_until=datetime('now','+330 minutes','+80 seconds')""")
    store.update_settings({"force_cooldown_s": 30})
    audit = store.wake_status(30)
    assert audit["today"] == 1 and 75 <= audit["remaining"] <= 80
    assert not store.reserve_wake(30)
    store.finish_wake("attempt", "status_received")
    assert store.wake_status(30)["today"] == 1


def test_cross_worker_and_stale_release(store):
    other = TelemetryStore(store.db_path)
    assert store.poll_lease("first")
    assert not other.poll_lease("second")
    other.poll_lease("second", release=True)
    assert not other.poll_lease("third")
    store.poll_lease("first", release=True)
    assert other.poll_lease("second")


def test_lock_cleanup_and_sanitization(store, monkeypatch):
    client = MagicMock()
    client.fetch_telemetry.side_effect = RuntimeError("private diagnostic")
    poll = AdaptivePoller(client, store)
    original = store.poll_lease

    def lease(owner, release=False):
        if release:
            raise RuntimeError("storage down")
        return original(owner)

    monkeypatch.setattr(store, "poll_lease", lease)
    result = poll.poll_once()
    assert not result["ok"] and not poll._poll_lock.locked()
    assert "private diagnostic" not in str(result) + store.get_runtime_meta("last_error")


def test_strict_settings_and_adaptive_cycles(store):
    poll = AdaptivePoller(MagicMock(), store)
    for changes in [{"auto_poll_enabled": "false"}, {"force_cooldown_s": 0}, {"idle_interval_s": 5500}]:
        with pytest.raises(ValueError):
            store.update_settings(changes)
    settings = store.update_settings({"parked_interval_s": 500, "sleep_interval_s": 7200})
    assert [poll._next_interval_s(a, settings) for a in ("driving", "idle", "parked", "sleeping")] == [25, 180, 500, 7200]
    poll._error_streak = 1
    assert poll._next_interval_s("sleeping", settings) >= 7200


def test_cloud_status_settles(store, monkeypatch):
    monkeypatch.setenv("VERCEL", "1")
    client = MagicMock()
    client.fetch_telemetry.return_value = {"snapshot": {
        "vehicle_time": "2026-01-10 09:00:00", "fetched_at": "2026-01-10 09:15:00", "source": "cached"}}
    p = AdaptivePoller(client, store)
    assert p.poll_once(scheduled=True)["ok"]
    client.fetch_telemetry.assert_called_once_with(force=False, refresh_maintenance=False)
    info = AdaptivePoller(client, store).get_status()
    assert info["scheduler"] == "cloud" and info["state"] == "idle"
    assert info["next_poll_in_s"] is None and info["scheduled_at"]


def test_cold_worker_resets_shared_streak(store, monkeypatch):
    store.set_runtime_meta("bluelink_circuit", {"fail_streak": 2, "open_until": 0})
    client = BluelinkClient(store.get_runtime_meta, store.set_runtime_meta)
    vm = MagicMock()
    vm.vehicles = {"primary": SimpleNamespace(data={"state": {"Vehicle": {"Date": "20251210120000"}}})}
    monkeypatch.setattr(client, "_ensure_vm", lambda: vm)
    monkeypatch.setattr(client, "_run_fetch", MagicMock())
    monkeypatch.setattr(client, "_fetch_maintenance", MagicMock(return_value=[]))
    client.fetch_telemetry()
    assert store.get_runtime_meta("bluelink_circuit")["fail_streak"] == 0
    client._deadline = time.monotonic() - 1
    with pytest.raises(TimeoutError):
        client._timeout(15)


def test_legacy_poll_diagnostics_are_private(store):
    store.set_runtime_meta("last_error", "private diagnostic")
    error = AdaptivePoller(MagicMock(), store).get_status()["last_error"]
    assert error and "private diagnostic" not in error
