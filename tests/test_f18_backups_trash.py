"""Comprehensive F-18 Backups, CSV Import, Trash/Undo & ZIP Restore tests."""

import app as hub_app
from db_manager import DatabaseManager
from fuelio_store import FuelioStore
from telemetry_store import TelemetryStore
from vault_store import CarSuperAppStore


def test_f18_trash_restore_only_deleted_and_zip_roundtrip_fresh_dir(tmp_path, monkeypatch):
    import telemetry_store as ts_mod
    monkeypatch.setattr(ts_mod, "LEGACY_DESKTOP_JSON_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(ts_mod, "LEGACY_JSONL_FILE", tmp_path / "missing.jsonl")
    db_path = tmp_path / "f18.db"
    ts = TelemetryStore(db_path)
    fs = FuelioStore(db_path)
    dm = DatabaseManager(db_path)
    vs = CarSuperAppStore(dm)
    monkeypatch.setattr(hub_app, "store", ts)
    monkeypatch.setattr(hub_app, "fuelio", fs)
    monkeypatch.setattr(hub_app, "db_mgr", dm)
    monkeypatch.setattr(hub_app, "vault", vs)
    client = hub_app.app.test_client()

    # Non-dict JSON body on CSV import returns 400 (not 500)
    assert client.post("/api/fuelio/import", json=["bad"]).status_code == 400

    # Active (non-deleted) item cannot be "restored" (must return 404)
    c = fs.save_cost({"title": "Active Wash", "amount": 300})
    assert client.post("/api/trash/restore", json={"table": "costs", "id": c["id"]}).status_code == 404

    # Delete -> Restore -> Delete -> Purge cycle
    assert fs.delete_cost(c["id"]) is True
    assert client.post("/api/trash/restore", json={"table": "costs", "id": c["id"]}).status_code == 200
    assert fs.delete_cost(c["id"]) is True
    assert client.post("/api/trash/purge", json={"table": "costs", "id": c["id"]}).status_code == 200
    assert client.post("/api/trash/purge", json={"table": "costs", "id": c["id"]}).status_code == 404

    # Full ZIP backup & restore even when backups_premig_dir does not exist yet
    zip_out = tmp_path / "full.zip"
    dm.build_full_zip_backup(zip_out)
    import shutil
    if dm.backups_premig_dir.exists():
        shutil.rmtree(dm.backups_premig_dir)
    res = dm.verify_and_restore_zip(zip_out)
    assert res["ok"] is True
    assert (dm.backups_premig_dir / res["safety_backup"]).exists()
