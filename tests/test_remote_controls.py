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


def test_remote_client_classifies_request_timeout_and_api_error_diagnostics(monkeypatch):
    from datetime import datetime
    from hyundai_kia_connect_api.exceptions import APIError, RequestTimeoutError
    from time_utils import IST

    client = bc.BluelinkClient()
    vm = Mock()
    vm.token = SimpleNamespace(pin="1234", control_token="c", control_token_expiry=9999999999)
    vm.vehicles = {"vid1": SimpleNamespace(id="vid1")}
    client._vm = vm
    monkeypatch.setattr(client, "_ensure_vm", lambda: vm)
    monkeypatch.setattr(client, "_check_circuit_breaker", lambda: None)

    # RequestTimeoutError must become TimeoutError (504 outcome unknown) and clear cached session.
    vm.start_climate.side_effect = RequestTimeoutError("timeout secret")
    try:
        client.execute_remote_command("start_engine", temp_c=24.0, duration_min=5)
        assert False, "expected TimeoutError"
    except TimeoutError as exc:
        assert "RequestTimeoutError" in str(exc) and "secret" not in str(exc)
    assert client._vm is None

    # APIError carries sanitized exc_type + numeric res_code only (zero upstream text leaked).
    vm.start_climate.side_effect = APIError("Server returned: '4005' 'SECRET_PAYLOAD_TEXT'")
    try:
        client.execute_remote_command("start_engine", temp_c=24.0, duration_min=5)
        assert False, "expected RemoteCommandRejectedError"
    except bc.RemoteCommandRejectedError as exc:
        assert exc.exc_type == "APIError" and exc.res_code == "4005"
        assert "SECRET_PAYLOAD_TEXT" not in str(exc)

    # Route surfaces sanitized details in events_log and response JSON.
    _enable_flag(monkeypatch, True)
    now_s = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    hub_app.store.record_snapshot({"vehicle_time": now_s, "fetched_at": now_s, "source": "cached", "battery_12v_pct": 85})
    hub_app.store.set_runtime_meta("last_remote_at", "")
    monkeypatch.setattr(
        hub_app.poller.client,
        "execute_remote_command",
        lambda *a, **kw: (_ for _ in ()).throw(
            bc.RemoteCommandRejectedError("Hyundai Bluelink rejected the remote command (APIError, code 4005).", exc_type="APIError", res_code="4005")
        ),
    )
    c = hub_app.app.test_client()
    r = c.post("/api/remote/command", json={"action": "start_engine", "confirmed": True})
    assert r.status_code == 502 and "4005" in r.get_json()["error"]
    ev = hub_app.store.get_recent_events("remote_control", limit=1)
    assert ev and "APIError, resCode=4005" in ev[0]["message"]
