"""Comprehensive F-15 Feature Flags Registry tests."""

import app as hub_app
from db_manager import DatabaseManager
from features import FEATURE_REGISTRY, normalize_flags
from fuelio_store import FuelioStore
from telemetry_store import TelemetryStore
from vault_store import CarSuperAppStore


def test_f15_feature_flags_strict_bool_unknown_key_and_sync(tmp_path, monkeypatch):
    import telemetry_store as ts_mod
    monkeypatch.setattr(ts_mod, "LEGACY_DESKTOP_JSON_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(ts_mod, "LEGACY_JSONL_FILE", tmp_path / "missing.jsonl")
    db_path = tmp_path / "f15.db"
    ts = TelemetryStore(db_path)
    fs = FuelioStore(db_path)
    dm = DatabaseManager(db_path)
    vs = CarSuperAppStore(dm)
    monkeypatch.setattr(hub_app, "store", ts)
    monkeypatch.setattr(hub_app, "fuelio", fs)
    monkeypatch.setattr(hub_app, "db_mgr", dm)
    monkeypatch.setattr(hub_app, "vault", vs)
    client = hub_app.app.test_client()

    # Registry has 18 unique keys
    assert len(FEATURE_REGISTRY) == 18
    assert len({x["key"] for x in FEATURE_REGISTRY}) == 18

    # String "false" must NOT be coerced to True via bool("false")
    assert normalize_flags({"smart_insights": "false"})["smart_insights"] is True
    assert client.post("/api/features", json={"key": "smart_insights", "enabled": "false"}).status_code == 400
    assert client.post("/api/features", json={"flags": {"smart_insights": "false"}}).status_code == 400
    assert client.post("/api/features", json={"key": "nonexistent_flag", "enabled": False}).status_code == 400

    # Valid toggle persists across GET /api/features and /api/dashboard
    r_off = client.post("/api/features", json={"key": "smart_insights", "enabled": False})
    assert r_off.status_code == 200
    assert r_off.get_json()["flags"]["smart_insights"] is False
    assert client.get("/api/features").get_json()["flags"]["smart_insights"] is False
    assert client.get("/api/dashboard").get_json()["feature_flags"]["smart_insights"] is False

    # Re-enable via batch flags dict
    r_on = client.post("/api/features", json={"flags": {"smart_insights": True}})
    assert r_on.status_code == 200
    assert r_on.get_json()["flags"]["smart_insights"] is True
