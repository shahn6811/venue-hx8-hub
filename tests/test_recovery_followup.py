"""Phase 4 fault injection. Only local stores and cached test data."""
from contextlib import closing, contextmanager
import io
import json
import sqlite3
import zipfile
from unittest.mock import Mock

import pytest

import app as hub
from db_manager import DatabaseManager, preflight
from fuelio_store import FuelioStore
from scripts.restore_json_backup import restore_json_backup
from telemetry_store import TelemetryStore
from vault_store import CarSuperAppStore


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "fixture.db"
    store = TelemetryStore(path, recovery=True)
    fuel = FuelioStore(path)
    manager = DatabaseManager(path)
    for key, obj in dict(store=store, fuelio=fuel, db_mgr=manager, vault=CarSuperAppStore(manager)).items():
        monkeypatch.setattr(hub, key, obj)
    monkeypatch.setattr(hub.poller, "store", store)
    monkeypatch.setattr(hub.client, "fetch_telemetry", Mock(side_effect=AssertionError("No vehicle")))
    yield manager
    hub.client.fetch_telemetry.assert_not_called()


def test_stale_purge_in_batch_keeps_active_receipt(db, monkeypatch):
    with db.connect() as conn:
        rid = conn.execute("INSERT INTO refuel_events(vehicle_id,event_time,odometer_km,liters_actual,cost_inr)"
                           " VALUES(1,'2026-01-01',10,1,100)").lastrowid
        conn.execute("INSERT INTO attachments(target_type,target_id,filename,created_at) VALUES('refuel',?,'r.jpg','2026-01-01')", (rid,))
    db.put_file_blob("r.jpg", "upload", b"fixture", "image/jpeg", "r.jpg")
    original = db.connect

    @contextmanager
    def remote():
        with original() as conn:
            conn.execute_batch = lambda batch: [
                {"affected_row_count": conn.execute(sql, args).rowcount} for sql, args in batch]
            yield conn

    monkeypatch.setattr(db, "connect", remote)
    assert not db.purge_trash_item("refuel_events", rid)
    with original() as conn:
        assert conn.execute("SELECT count(*) FROM attachments").fetchone()[0] == 1
    assert db.get_file_blob("r.jpg")


def test_full_download_restore_and_rollback(db, tmp_path):
    for i in range(101):
        db.put_file_blob(f"{i}.pdf", "document", b"x" * (210000 if i == 0 else 1), "application/pdf", "fixture.pdf")
    with db.connect() as conn:
        conn.execute("INSERT INTO geofences(name,lat,lon,radius_m,created_at) VALUES('deleted',20,70,80,'2026-01-01')")
        conn.execute("DELETE FROM geofences")
    client = hub.app.test_client()
    path = tmp_path / "download.json"
    target = tmp_path / "restore.db"
    path.write_bytes(client.get("/api/export/json", headers={"Accept-Encoding": "gzip"}).data)
    result = restore_json_backup(path, target)
    assert result["row_counts"]["file_blobs"] == 101
    assert TelemetryStore(target, recovery=True).wake_status(60)["remaining"] > 0
    with closing(sqlite3.connect(target)) as conn:
        assert conn.execute("INSERT INTO geofences(name,lat,lon,radius_m,created_at) VALUES('next',20,70,80,'2026-01-01')").lastrowid > 1
        conn.execute("CREATE TABLE marker(id INTEGER)")
        conn.commit()
    bundle = json.loads(path.read_bytes())
    bundle["items"][-1]["data_b64"] = "YQ=="
    for bad in [bundle, bundle["backup"], dict(bundle, items=bundle["items"][:-1])]:
        path.write_text(json.dumps(bad), encoding="utf-8")
        with pytest.raises(ValueError):
            restore_json_backup(path, target, overwrite=True)
        with closing(sqlite3.connect(target)) as conn:
            conn.execute("SELECT * FROM marker")


def test_windows_downloads_and_protected_restore(db, tmp_path):
    client = hub.app.test_client()
    with client.get("/api/export/db") as response:
        assert response.status_code == 200 and response.data.startswith(b"SQLite format")
    path = tmp_path / "restore.zip"
    with client.get("/api/backup/zip") as response:
        assert response.status_code == 200
        path.write_bytes(response.data)
    assert zipfile.is_zipfile(path)
    with db.connect() as conn:
        conn.execute("INSERT INTO wake_attempts(id,reserved_at,protected_until) VALUES ('fixture',datetime('now'),datetime('now','+1 day'))")
        conn.execute("INSERT OR REPLACE INTO app_meta VALUES('auth_token_epoch','9')")
    db.verify_and_restore_zip(path)
    assert hub.store.wake_status(60)["remaining"] > 0
    assert hub.store.get_runtime_meta("auth_token_epoch") == 9


def test_document_commit_survives_response_failure(db, monkeypatch):
    monkeypatch.setattr(hub, "_build_dashboard", Mock(side_effect=RuntimeError()))
    monkeypatch.setitem(hub.app.config, "PROPAGATE_EXCEPTIONS", False)
    client = hub.app.test_client()
    result = client.post("/api/documents", data={"title":"Fixture", "doc_type":"Other",
                         "file":(io.BytesIO(b"%PDF-1.4 fixture"), "doc.pdf")})
    assert result.status_code == 500
    with db.connect() as conn:
        name = conn.execute("SELECT filename FROM documents").fetchone()[0]
    assert client.get("/api/documents/file/" + name).data == b"%PDF-1.4 fixture"


def test_preflight_refuses_future_and_ephemeral(db, monkeypatch):
    with db.connect() as conn:
        conn.execute("PRAGMA user_version=999")
    with pytest.raises(RuntimeError):
        preflight(db.db_path)
    with pytest.raises(RuntimeError):
        db.run_integrity_and_migrations()
    monkeypatch.setenv("VERCEL", "1")
    with pytest.raises(RuntimeError):
        preflight(db.db_path.parent / "empty.db")


def test_retry_in_autocommit_finishes_derived_work(db, monkeypatch):
    @contextmanager
    def autocommit():
        with db.connect() as conn:
            conn.isolation_level = None
            yield conn
    snap = dict(vehicle_time="2026-03-12 10:00:00", fetched_at="2026-03-12 10:00:00",
                source="cached", odometer_km=555, sleep_mode=1)
    monkeypatch.setattr(hub.store, "_connect", autocommit)
    rebuild = Mock(side_effect=[RuntimeError(), 1])
    monkeypatch.setattr(hub.store, "_rebuild_journeys_locked", rebuild)
    with pytest.raises(RuntimeError):
        hub.store.record_snapshot(snap)
    assert not hub.store.record_snapshot(snap)["inserted"]
    assert rebuild.call_count == 2
    assert not hub.store.get_runtime_meta("pending_derivation")


def test_retry_partial_zip_and_missing_file(db, tmp_path, monkeypatch):
    original = db.build_full_zip_backup
    def fail(path):
        path.write_bytes(b"")
        raise OSError()
    monkeypatch.setattr(db, "build_full_zip_backup", fail)
    assert db.maybe_weekly_zip_backup() is None
    monkeypatch.setattr(db, "build_full_zip_backup", original)
    assert zipfile.is_zipfile(db.maybe_weekly_zip_backup())
    hub.vault.save_document({"title": "Missing", "filename": "missing.pdf"})
    with pytest.raises(ValueError, match="Missing"):
        db.build_full_zip_backup(tmp_path / "bad.zip")


def test_load_more_has_no_duplicates_on_equal_times(db):
    with db.connect() as conn:
        conn.executemany("INSERT INTO geofences(name,lat,lon,radius_m,created_at,deleted_at) "
                         "VALUES(?,20,70,100,'2026-01-01','2026-01-02')", [(str(i),) for i in range(105)])
    client = hub.app.test_client()
    pages = [client.get(f"/api/trash?offset={off}").get_json() for off in (0,100)]
    assert pages[0]["truncated"] and not pages[1]["truncated"]
    assert len({r["id"] for page in pages for r in page["items"]}) == 105


def test_cloud_snapshot_and_changed_blob(db, monkeypatch, tmp_path):
    """Run snapshot SQL in one transaction, emulating Hrana result columns."""
    from turso_adapter import TursoCursor, _encode_arg
    db.put_file_blob("a.pdf", "document", b"old", "application/pdf", "a.pdf")
    original = db.connect

    seen = {}

    @contextmanager
    def remote(timeout=20.0):
        seen["timeout"] = timeout
        with original() as conn:
            def batch(statements, *, read_only=False):
                seen["read_only"] = read_only
                conn.execute("BEGIN")
                results = []
                for sql, params in statements:
                    cursor = conn.execute(sql, params)
                    results.append({"cols": [{"name": c[0]} for c in cursor.description],
                                    "rows": [[_encode_arg(v) for v in r] for r in cursor.fetchall()]})
                return results
            conn.execute_batch = batch
            yield Mock(execute=conn.execute, cursor=lambda: TursoCursor(conn), execute_batch=batch)

    with monkeypatch.context() as context:
        context.setattr(db, "connect", remote)
        payload = db.export_full_backup_json()
    assert seen == {"timeout": 60.0, "read_only": True}
    export = tmp_path / "backup.json"
    export.write_bytes(b"".join(db.stream_backup(payload)))
    assert restore_json_backup(export, tmp_path / "new.db")["row_counts"]["file_blobs"] == 1
    db.put_file_blob("a.pdf", "document", b"changed", "application/pdf", "a.pdf")
    with pytest.raises((OSError, ValueError)):
        b"".join(db.stream_backup(payload))


def test_interrupted_zip_and_embedded_bytes(db, monkeypatch, tmp_path):
    hub.vault.save_document({"title": "Fixture", "filename": "old.pdf"})
    document = db.documents_dir / "old.pdf"
    document.write_bytes(b"before")
    path = tmp_path / "archive.zip"
    db.build_full_zip_backup(path)
    document.write_bytes(b"after")
    hub.store.set_runtime_meta("marker", "after")
    with monkeypatch.context() as context:
        context.setattr(TelemetryStore, "rebuild_journeys", Mock(side_effect=OSError()))
        with pytest.raises(OSError):
            db.verify_and_restore_zip(path)
    assert hub.store.get_runtime_meta("marker") == "after"
    assert document.read_bytes() == b"after"
    db.verify_and_restore_zip(path)
    assert not hub.store.get_runtime_meta("marker")
    assert hub.app.test_client().get("/api/documents/file/old.pdf").data == b"before"


def test_bad_migration_backup_and_nonempty_destination(db, monkeypatch, tmp_path):
    from scripts import migrate_to_turso
    with db.connect() as conn:
        conn.execute("PRAGMA user_version=1")
    monkeypatch.setattr("db_manager.online_sqlite_backup", Mock(side_effect=OSError()))
    with pytest.raises(RuntimeError):
        db.run_integrity_and_migrations()
    dest = tmp_path / "dst.db"
    with closing(sqlite3.connect(dest)) as conn:
        conn.execute("CREATE TABLE marker(id INTEGER)")
    monkeypatch.setattr(migrate_to_turso, "TursoConnection", lambda *a, **kw: sqlite3.connect(dest))
    with pytest.raises(RuntimeError, match="fresh staging"):
        migrate_to_turso.migrate(db.db_path, None, None)


def test_is_file_active_respects_parent_soft_delete(db):
    with db.connect() as conn:
        rid = conn.execute(
            "INSERT INTO refuel_events(vehicle_id,event_time,odometer_km,liters_actual,cost_inr)"
            " VALUES(1,'2026-01-01',10,1,100)"
        ).lastrowid
        conn.execute(
            "INSERT INTO attachments(target_type,target_id,filename,created_at)"
            " VALUES('refuel',?,'r.jpg','2026-01-01')",
            (rid,),
        )
    assert db.is_file_active("upload", "r.jpg") is True
    with db.connect() as conn:
        conn.execute("UPDATE refuel_events SET deleted_at='2026-01-02' WHERE id=?", (rid,))
    assert db.is_file_active("upload", "r.jpg") is False
    hub.vault.save_document({"title": "RC", "filename": "rc.pdf"})
    assert db.is_file_active("document", "rc.pdf") is True


def test_verify_and_restore_zip_require_manifest_false(db, tmp_path):
    src_zip = tmp_path / "full.zip"
    no_man = tmp_path / "no_manifest.zip"
    db.build_full_zip_backup(src_zip)
    with zipfile.ZipFile(src_zip, "r") as zin, zipfile.ZipFile(no_man, "w") as zout:
        for info in zin.infolist():
            if info.filename != "manifest.json":
                zout.writestr(info, zin.read(info.filename))
    with pytest.raises(ValueError, match="manifest"):
        db.verify_and_restore_zip(no_man, require_manifest=True)
    assert db.verify_and_restore_zip(no_man, require_manifest=False)["ok"] is True


def test_turso_adapter_resilience_and_read_only_batch(monkeypatch):
    from turso_adapter import TursoConnection, _split_sql_statements

    assert _split_sql_statements("/* a; b */ SELECT 1; -- c; d\nSELECT 2;") == ["SELECT 1", "SELECT 2"]

    conn = TursoConnection("libsql://example.invalid", "tok")
    sent = []

    class FakeResp:
        def __init__(self, status_code, body=None, text=""):
            self.status_code = status_code
            self.ok = 200 <= status_code < 300
            self._body = body
            self.text = text

        def json(self):
            if self._body is None:
                raise ValueError("not json")
            return self._body

    def fake_batch_post(url, json, timeout):
        sent.append(json["requests"][0]["batch"]["steps"][0]["stmt"]["sql"])
        return FakeResp(200, {
            "results": [{
                "type": "ok",
                "response": {
                    "type": "batch",
                    "result": {
                        "step_errors": [None, None, None, None],
                        "step_results": [{}, {"cols": [], "rows": []}, {}, None],
                    },
                },
            }]
        })

    monkeypatch.setattr(conn._session, "post", fake_batch_post)
    conn.execute_batch([("SELECT 1", ())], read_only=True)
    conn.execute_batch([("SELECT 1", ())])
    assert sent == ["BEGIN", "BEGIN IMMEDIATE"]

    calls = []

    def fake_retry_post(url, json, timeout):
        calls.append(1)
        if len(calls) == 1:
            return FakeResp(429, None, "rate limited")
        return FakeResp(200, {"results": [{"type": "ok", "response": {"type": "execute", "result": {"cols": [], "rows": []}}}]})

    monkeypatch.setattr("turso_adapter.time.sleep", lambda _: None)
    monkeypatch.setattr(conn._session, "post", fake_retry_post)
    conn.execute("SELECT 1")
    assert len(calls) == 2

    monkeypatch.setattr(conn._session, "post", lambda *a, **kw: FakeResp(200, None, "<html>oops</html>"))
    with pytest.raises(sqlite3.OperationalError, match="non-JSON"):
        conn.execute("SELECT 1")
