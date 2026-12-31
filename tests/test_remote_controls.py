"""Unit tests for PIN-protected, cooldown-gated Bluelink Remote Controls (100% mocked)."""

from types import SimpleNamespace
from unittest.mock import Mock

import app as hub_app
import bluelink_client as bc


def _enable_flag(monkeypatch, enabled=True):
    monkeypatch.setattr(
        hub_app,
        "get_feature_flags",
        lambda *_: {"bluelink_remote_controls": enabled},
    )


def test_remote_endpoint_flag_validation_confirmation_and_cooldown(monkeypatch):
    c = hub_app.app.test_client()
    # 1. Off by default -> 403
    _enable_flag(monkeypatch, False)
    assert c.post("/api/remote/command", json={"action": "lock"}).status_code == 403

    # 2. On -> validation & explicit confirmation enforced
    _enable_flag(monkeypatch, True)
    assert c.post("/api/remote/command", json={"action": "eject"}).status_code == 400
    assert c.post("/api/remote/command", json={"action": "unlock"}).status_code == 400
    assert c.post("/api/remote/command", json={"action": "start_engine"}).status_code == 400
    assert c.post("/api/remote/command", json={"action": "lock", "pin": "12"}).status_code == 400
    assert c.post("/api/remote/command", json={"action": "start_engine", "confirmed": True, "ac_mode": "turbo"}).status_code == 400

    # Seed a fresh >=65% 12V reading so start_engine passes the safety floor check
    from datetime import datetime
    from time_utils import IST
    now_s = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    hub_app.store.record_snapshot({"vehicle_time": now_s, "fetched_at": now_s, "source": "cached", "battery_12v_pct": 85})

    # Reset persisted cooldown
    hub_app.store.set_runtime_meta("last_remote_at", "")
    called = []

    def fake_exec(action, **kwargs):
        called.append((action, kwargs))
        return {"ok": True, "action": action, "outcome": "sent", "summary": f"{action} sent."}

    monkeypatch.setattr(hub_app.poller.client, "execute_remote_command", fake_exec)
    ok = c.post(
        "/api/remote/command",
        json={
            "action": "start_engine",
            "confirmed": True,
            "temp_c": 25.0,
            "duration_min": 10,
            "ac_mode": "on",
            "defrost": True,
            "rear_heat": True,
            "pin": "4321",
        },
    )
    assert ok.status_code == 200
    data = ok.get_json()
    assert data["ok"] is True
    assert "4321" not in ok.get_data(as_text=True)
    assert len(called) == 1
    assert called[0][0] == "start_engine"
    assert called[0][1]["defrost"] is True
    assert called[0][1]["rear_heat"] is True

    # 3. Immediate second command hits 30s cooldown -> 429 (never double-fires!)
    cd = c.post("/api/remote/command", json={"action": "lock"})
    assert cd.status_code == 429
    assert cd.get_json()["cooldown_remaining_s"] > 0
    assert len(called) == 1

    # 4. Audit log contains zero PIN digits
    events = hub_app.store.get_recent_events("remote_control", limit=5)
    assert events and "start_engine" in events[0]["message"]
    assert all("4321" not in e["message"] for e in events)


def test_remote_client_swaps_and_restores_transient_pin(monkeypatch):
    client = bc.BluelinkClient()
    token = SimpleNamespace(pin="0000", control_token="old", control_token_expiry=9999999999)
    seen_pins = []

    vm = Mock()
    vm.token = token
    vm.vehicles = {"vid1": SimpleNamespace(id="vid1")}
    vm.lock.side_effect = lambda vid: seen_pins.append(token.pin) or "msg1"
    monkeypatch.setattr(client, "_ensure_vm", lambda: vm)
    monkeypatch.setattr(client, "_check_circuit_breaker", lambda: None)

    res = client.execute_remote_command("lock", pin_override="1234")
    assert res["outcome"] == "sent"
    assert seen_pins == ["1234"]
    # Original token state restored immediately after call (never persisted!)
    assert token.pin == "0000"
    assert token.control_token == "old"

    # Invalid action or invalid PIN raises ValueError before calling VM
    try:
        client.execute_remote_command("lock", pin_override="abcd")
        assert False, "expected ValueError"
    except ValueError:
        pass
    assert vm.lock.call_count == 1
