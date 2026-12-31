"""Comprehensive F-02 tests for Bluelink Polling & 12V Battery Safety."""

from datetime import datetime
from unittest.mock import MagicMock

import app as hub_app
from poller import AdaptivePoller
from telemetry_store import TelemetryStore
from time_utils import IST


def test_f02_api_poll_rejects_string_false_and_non_booleans():
    client = hub_app.app.test_client()
    # Critical 12V guard: Python bool("false") is True — endpoint must reject string booleans with 400!
    r1 = client.post("/api/poll", json={"force": "false"})
    assert r1.status_code == 400
    r2 = client.post("/api/poll", json={"force": 1})
    assert r2.status_code == 400
    r3 = client.post("/api/poll", json={"scheduled": "true"})
    assert r3.status_code == 400
    r4 = client.post("/api/poll", json=["not-an-object"])
    assert r4.status_code == 400


def test_f02_persistent_force_cooldown_survives_cold_start(tmp_path):
    store = TelemetryStore(tmp_path / "telemetry.db")
    now_s = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    store.record_snapshot({"vehicle_time": now_s, "fetched_at": now_s, "source": "cached", "battery_12v_pct": 85})
    mock_client = MagicMock()
    # Simulate a previous wake performed by a DIFFERENT serverless container 10s ago
    store.set_runtime_meta("last_force_at", now_s)

    # Fresh AdaptivePoller has _last_force_mono == 0.0 (cold start!)
    fresh_poller = AdaptivePoller(mock_client, store)
    res = fresh_poller.poll_once(force=True)
    assert res["ok"] is False
    assert res["cooldown_remaining_s"] > 0
    assert not mock_client.fetch_telemetry.called


def test_f02_scheduled_poll_honors_auto_poll_disabled(tmp_path):
    store = TelemetryStore(tmp_path / "telemetry.db")
    store.update_settings({"auto_poll_enabled": False})
    mock_client = MagicMock()
    poller = AdaptivePoller(mock_client, store)

    res = poller.poll_once(force=False, scheduled=True)
    assert res["ok"] is True
    assert res["skipped"] is True
    assert not mock_client.fetch_telemetry.called


def test_f02_cold_start_status_preserves_persisted_error(tmp_path):
    store = TelemetryStore(tmp_path / "telemetry.db")
    store.set_runtime_meta("last_error", "Transient upstream error")
    fresh_poller = AdaptivePoller(MagicMock(), store)
    st = fresh_poller.get_status()
    assert st["last_error"] == "Transient upstream error"


def test_no_scheduled_wake_at_either_boundary(tmp_path):
    client = MagicMock()
    assert not AdaptivePoller(client, TelemetryStore(tmp_path/'test.db')).poll_once(force=True, scheduled=True)['ok']
    assert hub_app.app.test_client().post('/api/poll', json={'force': True, 'scheduled': True}).status_code == 400
    client.fetch_telemetry.assert_not_called()


def test_wake_race_and_lost_response(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    db_path = tmp_path / 'race.db'
    seed = TelemetryStore(db_path)
    now_s = datetime.now(IST).strftime('%Y-%m-%d %H:%M:%S')
    seed.record_snapshot({'vehicle_time': now_s, 'fetched_at': now_s, 'source': 'cached', 'battery_12v_pct': 85})
    clients = [MagicMock(), MagicMock()]
    workers = [AdaptivePoller(c, TelemetryStore(db_path)) for c in clients]
    barrier = Barrier(2)
    def run(worker):
        worker.client.fetch_telemetry.side_effect = TimeoutError('synthetic timeout')
        barrier.wait()
        return worker.poll_once(force=True)
    with ThreadPoolExecutor(2) as pool:
        assert not any(x['ok'] for x in pool.map(run, workers))
    assert sum(c.fetch_telemetry.call_count for c in clients) == 1
    assert not TelemetryStore(tmp_path/'race.db').reserve_wake(120)


def test_lock_requires_complete_evidence():
    from types import SimpleNamespace
    from bluelink_client import _extract_snapshot
    door = {}
    v = SimpleNamespace(data={'state': {'Vehicle': {'Cabin': {'Door': door}}}})
    def state():
        return _extract_snapshot(v, mode='cached')
    assert state()['all_locked'] is None and state()['doors_ok'] is None
    door['Row1'] = {'Driver': {'Lock': 0, 'Open': 0}}
    assert state()['all_locked'] is None
    door['Row1']['Passenger'] = {'Lock': 1, 'Open': 1}
    assert state()['all_locked'] is False and state()['doors_ok'] is False
    door['Row1']['Passenger'] = {'Lock': 0, 'Open': 0}
    door['Row2'] = {k: {'Lock': 0, 'Open': 0} for k in ['Left', 'Right']}
    assert state()['all_locked'] is True and state()['doors_ok'] is True
