"""Phase 4 regression tests: DB integrity, Turso adapter, backups, restore, and trash purge."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import zipfile

import pytest

from db_manager import DatabaseManager, connect_sqlite
from fuelio_store import FuelioStore
from scripts.migrate_to_turso import migrate
from scripts.restore_json_backup import restore_json_backup
from telemetry_store import TelemetryStore
import turso_adapter as ta


def test_p4_06_turso_retry_read_and_thread_local_session():
    # Multi-line SELECT and read-only WITH CTEs are retryable
    assert ta._is_retryable_read("SELECT\n  id FROM telemetry_snapshots") is True
    assert ta._is_retryable_read("  WITH cte AS (SELECT 1) SELECT * FROM cte") is True
    # Mutating statements must never retry
    assert ta._is_retryable_read("INSERT INTO costs (title) VALUES ('x')") is False
    assert ta._is_retryable_read("UPDATE costs SET title='y'") is False
    assert ta._is_retryable_read("DELETE FROM costs") is False
    assert ta._is_retryable_read("WITH d AS (SELECT 1) DELETE FROM costs") is False

    # Thread-local sessions isolate concurrent threads
    s_main = ta._get_shared_session("https://example.invalid/v2/pipeline", "tok")
    other = []

    def worker():
        other.append(ta._get_shared_session("https://example.invalid/v2/pipeline", "tok"))

    t = threading.Thread(target=worker)
    t.start()
    t.join()
    assert len(other) == 1
    assert other[0] is not s_main


def test_p4_08_connect_sqlite_closes_handle_on_exit(tmp_path: Path):
    dbp = tmp_path / "close_test.db"
    conn = connect_sqlite(dbp)
    with conn:
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    # Connection is closed immediately after exiting `with conn:`
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


def test_p4_04_purge_refuel_cascades_attachments_and_blobs(tmp_path: Path):
    dbp = tmp_path / "purge.db"
    TelemetryStore(dbp)
    FuelioStore(dbp)
    dm = DatabaseManager(dbp)

    with dm.connect() as conn:
        conn.execute(
            "INSERT INTO refuel_events (vehicle_id, event_time, odometer_km, liters_actual, cost_inr, status, deleted_at) "
            "VALUES (1, '2026-12-01 10:00:00', 100, 10, 1000, 'confirmed', '2026-12-02 10:00:00')"
        )
        rid = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO attachments (target_type, target_id, filename, original_name, mime_type, created_at) "
            "VALUES ('refuel', ?, 'unique_r1.jpg', 'unique_r1.jpg', 'image/jpeg', '2026-12-01 10:00:00')",
            (rid,),
        )
        conn.execute(
            "INSERT INTO attachments (target_type, target_id, filename, original_name, mime_type, created_at) "
            "VALUES ('refuel', ?, 'shared.jpg', 'shared.jpg', 'image/jpeg', '2026-12-01 10:00:00')",
            (rid,),
        )
        # Another active record references shared.jpg
        conn.execute(
            "INSERT INTO attachments (target_type, target_id, filename, original_name, mime_type, created_at) "
            "VALUES ('cost', 999, 'shared.jpg', 'shared.jpg', 'image/jpeg', '2026-12-01 10:00:00')"
        )
    dm.put_file_blob("unique_r1.jpg", "upload", b"jpeg1", "image/jpeg", "unique_r1.jpg")
    dm.put_file_blob("shared.jpg", "upload", b"jpeg2", "image/jpeg", "shared.jpg")
    (dm.uploads_dir / "unique_r1.jpg").write_bytes(b"jpeg1")
    (dm.uploads_dir / "shared.jpg").write_bytes(b"jpeg2")

    assert dm.purge_trash_item("refuel_events", rid) is True

    with dm.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM attachments WHERE target_type='refuel' AND target_id=?", (rid,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM file_blobs WHERE filename='unique_r1.jpg'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM file_blobs WHERE filename='shared.jpg'").fetchone()[0] == 1
    assert not (dm.uploads_dir / "unique_r1.jpg").exists()
    assert (dm.uploads_dir / "shared.jpg").exists()


def test_p4_07_list_trash_summary_reports_truncation(tmp_path: Path):
    dbp = tmp_path / "trash.db"
    TelemetryStore(dbp)
    FuelioStore(dbp)
    dm = DatabaseManager(dbp)
    with dm.connect() as conn:
        for i in range(5):
            conn.execute(
                "INSERT INTO costs (vehicle_id, event_time, title, amount, deleted_at) "
                "VALUES (1, '2026-12-01 10:00:00', ?, 100, ?)",
                (f"Cost {i}", f"2026-12-0{i + 1} 10:00:00"),
            )
    summary = dm.list_trash_summary(per_table_limit=3)
    assert summary["total"] == 5
    assert summary["truncated"] is True
    assert len(summary["items"]) == 3


def test_p4_03_zip_restore_rejects_unmanifested_files(tmp_path: Path):
    dbp = tmp_path / "zip_test.db"
    TelemetryStore(dbp)
    FuelioStore(dbp)
    dm = DatabaseManager(dbp)
    zpath = tmp_path / "backup.zip"
    dm.build_full_zip_backup(zpath)

    with zipfile.ZipFile(zpath, "a") as zf:
        zf.writestr("uploads/unmanifested.txt", "injected")

    with pytest.raises(ValueError, match="Unmanifested file"):
        dm.verify_and_restore_zip(zpath)
    assert not (dm.uploads_dir / "unmanifested.txt").exists()


def test_p4_01_lossless_json_backup_and_restore_roundtrip(tmp_path: Path):
    src_db = tmp_path / "src.db"
    TelemetryStore(src_db)
    FuelioStore(src_db)
    dm = DatabaseManager(src_db)

    with dm.connect() as conn:
        # Exceed dashboard truncation limits (events > 120, locations > 200, obd > 30)
        conn.executemany(
            "INSERT INTO events_log (event_time, event_type, severity, message) VALUES (?, 'test', 'info', ?)",
            [(f"2026-12-01 10:{i // 60:02d}:{i % 60:02d}", f"msg-{i}") for i in range(130)],
        )
        conn.executemany(
            "INSERT INTO location_points (location_time, lat, lon, point_source) VALUES (?, 25.5, 83.8, 'vehicle')",
            [(f"2026-12-01 11:{i // 60:02d}:{i % 60:02d}",) for i in range(210)],
        )
        conn.executemany(
            "INSERT INTO obd_samples (recorded_at, rpm) VALUES (?, ?)",
            [(f"2026-12-01 12:00:{i:02d}", 800 + i) for i in range(40)],
        )
        conn.execute(
            "INSERT INTO refuel_events (vehicle_id, event_time, odometer_km, liters_actual, cost_inr, status, deleted_at) "
            "VALUES (1, '2026-12-01 09:00:00', 100, 10, 1000, 'confirmed', '2026-12-02 09:00:00')"
        )
    dm.put_file_blob("rc.pdf", "document", b"%PDF-1.4 sample", "application/pdf", "rc.pdf")

    backup_json = tmp_path / "full_backup.json"
    blobs_json = tmp_path / "blobs.json"
    backup_json.write_text(json.dumps(dm.export_full_backup_json(), ensure_ascii=False), encoding="utf-8")
    blobs_json.write_text(json.dumps(dm.list_file_blobs(limit=100, offset=0)), encoding="utf-8")

    dst_db = tmp_path / "restored.db"
    res = restore_json_backup(backup_json, dst_db, blobs_json)
    assert res["ok"] is True
    assert res["row_counts"]["events_log"] == 130
    assert res["row_counts"]["location_points"] == 210
    assert res["row_counts"]["obd_samples"] == 40
    assert res["row_counts"]["refuel_events"] == 1
    assert res["row_counts"]["file_blobs"] == 1

    # Tampering with backup JSON fails SHA-256 verification
    tampered = json.loads(backup_json.read_text(encoding="utf-8"))
    tampered["tables"]["events_log"]["rows"][0][4] = "tampered"
    tampered_path = tmp_path / "tampered.json"
    tampered_path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(ValueError, match="SHA-256"):
        restore_json_backup(tampered_path, tmp_path / "should_not_exist.db")


def test_p4_02_migrate_to_turso_uses_batches_and_persists_schema_rev(tmp_path: Path, monkeypatch):
    src_db = tmp_path / "src.db"
    TelemetryStore(src_db)
    FuelioStore(src_db)
    DatabaseManager(src_db)

    dst_db = tmp_path / "dst.db"

    class FakeTurso:
        def __init__(self, url, tok, timeout=30.0):
            self.conn = sqlite3.connect(dst_db)
            self.conn.row_factory = sqlite3.Row
            self.batch_calls = 0

        def executescript(self, script):
            self.conn.executescript(script)

        def execute_batch(self, statements):
            self.batch_calls += 1
            with self.conn:
                for sql, params in statements:
                    self.conn.execute(sql, params)
            return [{} for _ in statements]

        def execute(self, sql, params=()):
            assert "PRAGMA user_version" not in sql, "Must write app_meta.db_schema_rev instead of swallowed PRAGMA"
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return cur

        def close(self):
            self.conn.close()

    holder = []

    def factory(url, tok, timeout=30.0):
        obj = FakeTurso(url, tok, timeout)
        holder.append(obj)
        return obj

    monkeypatch.setattr("scripts.migrate_to_turso.TursoConnection", factory)
    migrate(src_db, "libsql://fake.turso.io", "fake-token")
    assert holder and holder[0].batch_calls >= 1

    with sqlite3.connect(dst_db) as check:
        rev = check.execute("SELECT value FROM app_meta WHERE key='db_schema_rev'").fetchone()
        assert rev is not None and rev[0]
