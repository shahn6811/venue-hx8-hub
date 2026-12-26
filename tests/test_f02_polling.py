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
    mock_client = MagicMock()
    # Simulate a previous wake performed by a DIFFERENT serverless container 10s ago
    store.set_runtime_meta("last_force_at", datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"))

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
