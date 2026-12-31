"""
Centralized SQLite manager:
- PRAGMA WAL + busy_timeout + foreign_keys
- Startup PRAGMA quick_check integrity audit
- Versioned schema migrations (PRAGMA user_version) with pre-migration backups
- Soft-delete columns (deleted_at) + Trash/Restore across all user-editable tables
- Targeted performance indexes + ANALYZE
- Multi-tier backups: daily SQLite online backup (30d) + weekly full ZIP w/ SHA-256 manifest (12w)
- Verified full ZIP export & safe atomic restore
- New v3 tables: documents (glovebox vault), tyre_logs, obd_samples, geocode_cache
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from contextlib import closing
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
import zipfile

from config import (
    APP_VERSION,
    SCHEMA_VERSION,
)

from time_utils import IST
from scripts.recovery import publish, check_files, tables, digest_json
logger = logging.getLogger("venue_hub")

SOFT_DELETE_TABLES = {
    "refuel_events": "event_time",
    "costs": "event_time",
    "external_trips": "start_time",
    "reminders": "created_at",
    "fav_stations": "created_at",
    "geofences": "created_at",
    "documents": "created_at",
    "tyre_logs": "event_time",
    "attachments": "created_at",
}

SOFT_DELETE_LABELS = {
    "refuel_events": "title_or_station",
    "costs": "title",
    "external_trips": "title",
    "reminders": "title",
    "fav_stations": "name",
    "geofences": "name",
    "documents": "title",
    "tyre_logs": "event_type",
    "attachments": "original_name",
}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _ensure_column(conn: sqlite3.Connection, table: str, col: str, ddl: str) -> None:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
        return
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if col not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


_DB_LOCKS_GUARD = threading.Lock()
_DB_LOCKS: Dict[Path, threading.RLock] = {}


def get_db_lock(db_path: Path) -> threading.RLock:
    key = db_path.resolve()
    with _DB_LOCKS_GUARD:
        if key not in _DB_LOCKS:
            _DB_LOCKS[key] = threading.RLock()
        return _DB_LOCKS[key]


def is_turso_enabled() -> bool:
    return bool(
        os.environ.get("TURSO_DATABASE_URL", "").strip()
        and os.environ.get("TURSO_AUTH_TOKEN", "").strip()
    )


def write_once(conn, operation, sql, params, *, attachment=None, target_id=None):
    """A unique receipt and the mutation commit together, even on lost replies."""
    statements = [(sql, params)]
    if operation:
        key, path, fingerprint = operation
        statements.append((
            """INSERT INTO idempotency_keys(key, method, path, status_code, response_json, created_at)
               SELECT ?, ?, ?, 201, json_object('fingerprint', ?, 'id', COALESCE(?, last_insert_rowid())), ?
               WHERE changes() = 1""",
            (key, 'PATCH' if target_id and not path.endswith('/confirm') else 'POST',
             path, fingerprint, target_id, time.time()),
        ))
    if attachment:
        # A receipt insert changes last_insert_rowid, so resolve the target via its key.
        ref = "(SELECT json_extract(response_json,'$.id') FROM idempotency_keys WHERE key=?)" if operation else "COALESCE(?,last_insert_rowid())"
        statements.append((
            f"""INSERT INTO attachments (target_type,target_id,filename,original_name,mime_type,created_at)
                SELECT 'refuel',{ref},?,?,?,? WHERE changes()=1""",
            (operation[0] if operation else target_id, *attachment),
        ))
    if hasattr(conn, "execute_batch") and len(statements) > 1:
        result = conn.execute_batch(statements)[0]
        return SimpleNamespace(lastrowid=target_id or int(result["last_insert_rowid"]), rowcount=result["affected_row_count"])
    cursor = conn.execute(sql, params)
    for stmt, args in statements[1:]:
        conn.execute(stmt, args)
    return cursor


class _ClosingSQLiteConnection(sqlite3.Connection):
    """sqlite3.Connection subclass that closes the file handle on context exit."""

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            return super().__exit__(exc_type, exc_val, exc_tb)
        finally:
            self.close()


def preflight(path):
    """Run before either store can initialize or import data."""
    if os.environ.get("VERCEL") and not is_turso_enabled():
        raise RuntimeError("Persistent Turso storage is required on Vercel")
    if is_turso_enabled():
        with connect_sqlite(path) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='app_meta'").fetchone():
                row = db.execute("SELECT value FROM app_meta WHERE key='db_schema_rev'").fetchone()
                if row and int(str(row[0]).strip('"').split('.')[0]) > SCHEMA_VERSION:
                    raise RuntimeError("Unsupported future cloud schema")
        return
    if not path.exists() or not path.stat().st_size:
        return
    with closing(sqlite3.connect(path)) as db:
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise RuntimeError("Database integrity check failed")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError("Unsupported future database version")
        if version < SCHEMA_VERSION:
            target = path.parent / "backups" / "pre_migration" / f"startup_{time.time_ns()}.db"
            online_sqlite_backup(path, target)
            with closing(sqlite3.connect(target)) as backup:
                if backup.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise RuntimeError("Invalid pre-migration copy")


def connect_sqlite(db_path: Path, timeout: float = 20.0):
    if is_turso_enabled() and Path(db_path).name == "telemetry.db":
        from turso_adapter import TursoConnection
        return TursoConnection(
            os.environ["TURSO_DATABASE_URL"],
            os.environ["TURSO_AUTH_TOKEN"],
            timeout=timeout,
        )
    conn = sqlite3.connect(db_path, timeout=timeout, factory=_ClosingSQLiteConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def online_sqlite_backup(src_path: Path, dst_path: Path) -> None:
    if is_turso_enabled() and Path(src_path).name == "telemetry.db":
        return
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    with get_db_lock(src_path):
        src = sqlite3.connect(src_path, timeout=20.0)
        dst = sqlite3.connect(dst_path, timeout=20.0)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()


class DatabaseManager:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.data_dir = db_path.parent
        self.uploads_dir = self.data_dir / "uploads"
        self.documents_dir = self.data_dir / "documents"
        self.backups_daily_dir = self.data_dir / "backups" / "daily"
        self.backups_weekly_dir = self.data_dir / "backups" / "weekly"
        self.backups_premig_dir = self.data_dir / "backups" / "pre_migration"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        for d in (self.uploads_dir, self.documents_dir, self.backups_daily_dir, self.backups_weekly_dir, self.backups_premig_dir):
            d.mkdir(parents=True, exist_ok=True)
        self._lock = get_db_lock(self.db_path)
        self.integrity_status = "unknown"
        self.schema_version = 0
        self.run_integrity_and_migrations()

    def connect(self, timeout: float = 20.0) -> sqlite3.Connection:
        return connect_sqlite(self.db_path, timeout=timeout)

    def run_integrity_and_migrations(self) -> Dict[str, Any]:
        migrations_ddl = """
                    CREATE TABLE IF NOT EXISTS app_meta (
                        key TEXT PRIMARY KEY,
                        value TEXT
                    );

                    CREATE TABLE IF NOT EXISTS file_blobs (
                        filename TEXT PRIMARY KEY,
                        kind TEXT NOT NULL,
                        mime_type TEXT,
                        original_name TEXT,
                        size_bytes INTEGER NOT NULL,
                        sha256 TEXT NOT NULL,
                        data BLOB NOT NULL,
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS auth_lockouts (
                        ip TEXT PRIMARY KEY,
                        fails INTEGER NOT NULL DEFAULT 0,
                        locked_until REAL NOT NULL DEFAULT 0,
                        last_fail REAL NOT NULL DEFAULT 0
                    );

                    CREATE TABLE IF NOT EXISTS revoked_tokens (
                        jti TEXT PRIMARY KEY,
                        exp INTEGER NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS idempotency_keys (
                        key TEXT PRIMARY KEY,
                        method TEXT NOT NULL,
                        path TEXT NOT NULL,
                        status_code INTEGER NOT NULL,
                        response_json TEXT NOT NULL,
                        created_at REAL NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS documents (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        vehicle_id INTEGER DEFAULT 1,
                        title TEXT NOT NULL,
                        doc_type TEXT NOT NULL DEFAULT 'Other',
                        doc_number TEXT,
                        issue_date TEXT,
                        expiry_date TEXT,
                        filename TEXT,
                        original_name TEXT,
                        mime_type TEXT,
                        notes TEXT,
                        created_at TEXT,
                        deleted_at TEXT
                    );

                    CREATE TABLE IF NOT EXISTS tyre_logs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        vehicle_id INTEGER DEFAULT 1,
                        event_time TEXT NOT NULL,
                        odometer_km REAL,
                        event_type TEXT NOT NULL DEFAULT 'inspection',
                        fl_psi REAL, fr_psi REAL, rl_psi REAL, rr_psi REAL, spare_psi REAL,
                        fl_tread_mm REAL, fr_tread_mm REAL, rl_tread_mm REAL, rr_tread_mm REAL,
                        notes TEXT,
                        deleted_at TEXT
                    );

                    CREATE TABLE IF NOT EXISTS obd_samples (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        vehicle_id INTEGER DEFAULT 1,
                        recorded_at TEXT NOT NULL,
                        rpm REAL,
                        speed_kmh REAL,
                        coolant_c REAL,
                        throttle_pct REAL,
                        engine_load_pct REAL,
                        intake_c REAL,
                        voltage_v REAL,
                        fuel_trim_pct REAL,
                        maf_gs REAL,
                        raw_json TEXT
                    );

                    CREATE TABLE IF NOT EXISTS geocode_cache (
                        lat_key TEXT NOT NULL,
                        lon_key TEXT NOT NULL,
                        place_name TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (lat_key, lon_key)
                    );

                    CREATE TABLE IF NOT EXISTS external_api_cache (
                        cache_key TEXT PRIMARY KEY,
                        expires_at REAL NOT NULL,
                        payload_json TEXT NOT NULL
                    );
                    """
        idx_statements = [
            ("telemetry_snapshots", "idx_snap_vtime", "CREATE INDEX IF NOT EXISTS idx_snap_vtime ON telemetry_snapshots(vehicle_time)"),
            ("telemetry_snapshots", "idx_snap_source", "CREATE INDEX IF NOT EXISTS idx_snap_source ON telemetry_snapshots(source, vehicle_time)"),
            ("location_points", "idx_loc_time", "CREATE INDEX IF NOT EXISTS idx_loc_time ON location_points(location_time)"),
            ("location_points", "idx_loc_jid", "CREATE INDEX IF NOT EXISTS idx_loc_jid ON location_points(journey_id)"),
            ("journeys", "idx_journeys_start", "CREATE INDEX IF NOT EXISTS idx_journeys_start ON journeys(start_time)"),
            ("external_trips", "idx_ext_trips_vd", "CREATE INDEX IF NOT EXISTS idx_ext_trips_vd ON external_trips(vehicle_id, deleted_at, start_time)"),
            ("refuel_events", "idx_refuels_vd", "CREATE INDEX IF NOT EXISTS idx_refuels_vd ON refuel_events(vehicle_id, deleted_at, event_time)"),
            ("costs", "idx_costs_vd", "CREATE INDEX IF NOT EXISTS idx_costs_vd ON costs(vehicle_id, deleted_at, event_time)"),
            ("reminders", "idx_rem_vd", "CREATE INDEX IF NOT EXISTS idx_rem_vd ON reminders(vehicle_id, deleted_at)"),
            ("documents", "idx_docs_vd", "CREATE INDEX IF NOT EXISTS idx_docs_vd ON documents(vehicle_id, deleted_at, expiry_date)"),
            ("tyre_logs", "idx_tyres_vd", "CREATE INDEX IF NOT EXISTS idx_tyres_vd ON tyre_logs(vehicle_id, deleted_at, event_time)"),
            ("obd_samples", "idx_obd_time", "CREATE INDEX IF NOT EXISTS idx_obd_time ON obd_samples(recorded_at)"),
            ("events_log", "idx_events_time", "CREATE INDEX IF NOT EXISTS idx_events_time ON events_log(event_time)"),
            ("attachments", "idx_att_target", "CREATE INDEX IF NOT EXISTS idx_att_target ON attachments(target_type, target_id, deleted_at)"),
            ("fav_stations", "idx_fav_del", "CREATE INDEX IF NOT EXISTS idx_fav_del ON fav_stations(deleted_at)"),
            ("geofences", "idx_gf_del", "CREATE INDEX IF NOT EXISTS idx_gf_del ON geofences(deleted_at)"),
            ("refuel_events", "idx_refuels_status", "CREATE INDEX IF NOT EXISTS idx_refuels_status ON refuel_events(status, deleted_at)"),
        ]
        rev_hash = hashlib.sha256(
            ("edit_revision_v1" + migrations_ddl + json.dumps(idx_statements) + json.dumps(sorted(SOFT_DELETE_TABLES))).encode("utf-8")
        ).hexdigest()[:8]
        target_rev = f"{SCHEMA_VERSION}.{rev_hash}"
        with self._lock:
            if is_turso_enabled():
                try:
                    with self.connect() as conn:
                        conn.execute(
                            "CREATE TABLE IF NOT EXISTS app_meta (key TEXT PRIMARY KEY, value TEXT)"
                        )
                        rev_row = conn.execute(
                            "SELECT value FROM app_meta WHERE key = 'db_schema_rev'"
                        ).fetchone()
                        if rev_row and str(rev_row["value"]).strip('"') == target_rev:
                            self.integrity_status = "turso-managed"
                            self.schema_version = SCHEMA_VERSION
                            return {"integrity": self.integrity_status, "schema_version": self.schema_version}
                except Exception as exc:
                    logger.warning("Turso fast schema check failed; running full migration check (%s)", type(exc).__name__)

            with self.connect() as conn:
                if is_turso_enabled():
                    self.integrity_status = "turso-managed"
                    current_v = 0
                else:
                    qc = conn.execute("PRAGMA quick_check").fetchone()
                    self.integrity_status = str(qc[0]) if qc else "error"
                    current_v = int(conn.execute("PRAGMA user_version").fetchone()[0])

            if self.integrity_status not in ("ok", "turso-managed"):
                raise RuntimeError("Database integrity check failed")
            if current_v > SCHEMA_VERSION:
                raise RuntimeError("Unsupported future database version")

            if not is_turso_enabled() and current_v < SCHEMA_VERSION and self.db_path.exists() and self.db_path.stat().st_size > 0:
                ts = datetime.now(IST).strftime("%Y%m%d_%H%M%S")
                pre_bak = self.backups_premig_dir / f"telemetry_v{current_v}_to_v{SCHEMA_VERSION}_{ts}.db"
                try:
                    online_sqlite_backup(self.db_path, pre_bak)
                    logger.info("Pre-migration backup saved: %s", pre_bak.name)
                except Exception as exc:
                    raise RuntimeError("Pre-migration backup failed") from exc

            with self.connect() as conn:
                # New v3/v4 tables (idempotent)
                conn.executescript(migrations_ddl)

                # Soft-delete support across all user-editable tables
                for tbl in SOFT_DELETE_TABLES:
                    _ensure_column(conn, tbl, "deleted_at", "TEXT")

                # v3.3 Auto-Refuel draft isolation & DTE capture columns
                _ensure_column(conn, "refuel_events", "status", "TEXT DEFAULT 'confirmed'")
                _ensure_column(conn, "refuel_events", "range_before_km", "INTEGER")
                _ensure_column(conn, "refuel_events", "range_after_km", "INTEGER")
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='refuel_events'").fetchone():
                    conn.execute("UPDATE refuel_events SET status = 'confirmed' WHERE status IS NULL")

                for table in ("costs", "refuel_events"):
                    _ensure_column(conn, table, "edit_revision", "INTEGER NOT NULL DEFAULT 0")

                # Additional performance indexes (idempotent)
                for tbl, _, ddl in idx_statements:
                    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)).fetchone():
                        conn.execute(ddl)

                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                conn.execute(
                    "INSERT INTO app_meta (key, value) VALUES ('db_schema_rev', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (target_rev,),
                )
                if not is_turso_enabled():
                    conn.execute("ANALYZE")
                self.schema_version = SCHEMA_VERSION

        return {"integrity": self.integrity_status, "schema_version": self.schema_version}

    # ------------------------------------------------------------------
    # Durable Binary File Storage (survives ephemeral Vercel /tmp wipes)
    # ------------------------------------------------------------------
    MAX_BLOB_BYTES = 4 * 1024 * 1024  # 4 MB per stored receipt/document blob

    def put_file_blob(self, filename: str, kind: str, raw_bytes: bytes, mime_type: str, original_name: str) -> None:
        if len(raw_bytes) > self.MAX_BLOB_BYTES:
            raise ValueError("File exceeds 4 MB durable cloud storage limit — compress or resize before uploading.")
        digest = hashlib.sha256(raw_bytes).hexdigest()
        now_s = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
        with self._lock, self.connect() as conn:
            conn.execute(
                "INSERT INTO file_blobs (filename, kind, mime_type, original_name, size_bytes, sha256, data, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(filename) DO UPDATE SET data=excluded.data, size_bytes=excluded.size_bytes, sha256=excluded.sha256",
                (Path(filename).name, kind, mime_type, original_name, len(raw_bytes), digest, raw_bytes, now_s),
            )

    def get_file_blob(self, filename: str) -> Optional[Dict[str, Any]]:
        safe = Path(filename).name
        with self._lock, self.connect() as conn:
            row = conn.execute(
                "SELECT filename, kind, mime_type, original_name, size_bytes, sha256, data FROM file_blobs WHERE filename = ?",
                (safe,),
            ).fetchone()
            return dict(row) if row else None

    def list_file_blobs(self, limit: int = 50, offset: int = 0) -> Dict[str, Any]:
        import base64
        lim = max(1, min(100, int(limit)))
        off = max(0, int(offset))
        with self._lock, self.connect() as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM file_blobs").fetchone()[0])
            rows = conn.execute(
                "SELECT filename, kind, mime_type, original_name, size_bytes, sha256, data, created_at "
                "FROM file_blobs ORDER BY created_at ASC, filename ASC LIMIT ? OFFSET ?",
                (lim, off),
            ).fetchall()
        items = []
        for r in rows:
            d = dict(r)
            raw = bytes(d.pop("data") or b"")
            d["data_b64"] = base64.b64encode(raw).decode("ascii")
            items.append(d)
        return {"total": total, "offset": off, "limit": lim, "items": items}

    def delete_file_blob(self, filename: str) -> bool:
        safe = Path(filename).name
        with self._lock, self.connect() as conn:
            return conn.execute("DELETE FROM file_blobs WHERE filename = ?", (safe,)).rowcount > 0

    def discard_unlinked_upload(self, name, folder):
        # UUID names are never reused. On uncertain commits, leave bytes alone
        # until both metadata tables confirm there is no owner (including Trash).
        with self._lock, self.connect() as conn:
            unused = ("NOT EXISTS(SELECT 1 FROM documents WHERE filename=?) AND "
                      "NOT EXISTS(SELECT 1 FROM attachments WHERE filename=?)")
            if conn.execute("SELECT " + unused, (name, name)).fetchone()[0]:
                conn.execute("DELETE FROM file_blobs WHERE filename=? AND " + unused, (name, name, name))
                (folder / name).unlink(missing_ok=True)

    def is_file_active(self, kind: str, filename: str) -> bool:
        safe = Path(filename).name
        with self._lock, self.connect() as conn:
            if kind == "document":
                row = conn.execute(
                    "SELECT 1 FROM documents WHERE filename = ? AND deleted_at IS NULL LIMIT 1",
                    (safe,),
                ).fetchone()
                return row is not None
            row = conn.execute(
                "SELECT 1 FROM attachments a WHERE a.filename = ? AND a.deleted_at IS NULL "
                "AND (a.target_type != 'refuel' OR EXISTS (SELECT 1 FROM refuel_events r WHERE r.id = a.target_id AND r.deleted_at IS NULL)) "
                "AND (a.target_type != 'cost' OR EXISTS (SELECT 1 FROM costs c WHERE c.id = a.target_id AND c.deleted_at IS NULL)) "
                "LIMIT 1",
                (safe,),
            ).fetchone()
            return row is not None

    # ------------------------------------------------------------------
    # Soft-Delete Trash & Undo Restore
    # ------------------------------------------------------------------
    def count_trash(self) -> int:
        with self._lock, self.connect() as conn:
            placeholders = ",".join("?" for _ in SOFT_DELETE_TABLES)
            existing = [
                r[0] for r in conn.execute(
                    f"SELECT name FROM sqlite_master WHERE type='table' AND name IN ({placeholders})",
                    tuple(SOFT_DELETE_TABLES),
                ).fetchall()
            ]
            if not existing:
                return 0
            union_sql = " UNION ALL ".join(
                f"SELECT COUNT(*) AS c FROM {tbl} WHERE deleted_at IS NOT NULL" for tbl in existing
            )
            row = conn.execute(f"SELECT COALESCE(SUM(c), 0) FROM ({union_sql})").fetchone()
            return int(row[0] or 0) if row else 0

    def list_trash_summary(self, per_table_limit: int = 100, offset: int = 0) -> Dict[str, Any]:
        lim = max(1, min(500, int(per_table_limit)))
        items: List[Dict[str, Any]] = []
        total = 0
        truncated = False
        with self._lock, self.connect() as conn:
            placeholders = ",".join("?" for _ in SOFT_DELETE_TABLES)
            existing = {
                r[0] for r in conn.execute(
                    f"SELECT name FROM sqlite_master WHERE type='table' AND name IN ({placeholders})",
                    tuple(SOFT_DELETE_TABLES),
                ).fetchall()
            }
            for tbl in SOFT_DELETE_TABLES:
                if tbl not in existing:
                    continue
                cnt = int(conn.execute(f"SELECT COUNT(*) FROM {tbl} WHERE deleted_at IS NOT NULL").fetchone()[0])
                total += cnt
                if cnt > lim + offset:
                    truncated = True
                rows = conn.execute(
                    f"SELECT * FROM {tbl} WHERE deleted_at IS NOT NULL ORDER BY deleted_at DESC, id DESC LIMIT ? OFFSET ?",
                    (lim, offset),
                ).fetchall()
                for r in rows:
                    d = dict(r)
                    label = (
                        d.get("title") or d.get("name") or d.get("station")
                        or d.get("original_name") or d.get("event_type")
                        or f"{tbl} #{d['id']}"
                    )
                    items.append({
                        "table": tbl,
                        "id": d["id"],
                        "label": str(label),
                        "deleted_at": d.get("deleted_at"),
                        "summary": d.get("event_time") or d.get("start_time") or d.get("created_at") or "",
                    })
        items.sort(key=lambda x: x.get("deleted_at") or "", reverse=True)
        return {"items": items, "total": total, "truncated": truncated}

    def list_trash(self) -> List[Dict[str, Any]]:
        return self.list_trash_summary()["items"]

    def restore_item(self, table: str, item_id: int) -> bool:
        if table not in SOFT_DELETE_TABLES:
            raise ValueError("Invalid table.")
        with self._lock, self.connect() as conn:
            bump = ", edit_revision=edit_revision+1" if table in ("costs", "refuel_events") else ""
            cur = conn.execute(f"UPDATE {table} SET deleted_at = NULL{bump} WHERE id = ? AND deleted_at IS NOT NULL", (item_id,))
            return cur.rowcount > 0

    def purge_trash_item(self, table: str, item_id: int) -> bool:
        if table not in SOFT_DELETE_TABLES:
            raise ValueError("Invalid table.")
        fnames_to_unlink: List[str] = []
        unused = ("NOT EXISTS(SELECT 1 FROM documents WHERE filename=?) AND "
                  "NOT EXISTS(SELECT 1 FROM attachments WHERE filename=?)")
        with self._lock, self.connect() as conn:
            if table in ("documents", "attachments"):
                r = conn.execute(
                    f"SELECT filename FROM {table} WHERE id = ? AND deleted_at IS NOT NULL",
                    (item_id,),
                ).fetchone()
                fname = r["filename"] if r else None
                if fname:
                    name = Path(fname).name
                    remove = (f"DELETE FROM {table} WHERE id=? AND filename=? AND deleted_at IS NOT NULL", (item_id, fname))
                    blob = ("DELETE FROM file_blobs WHERE filename=? AND " + unused, (name, name, name))
                    if hasattr(conn, "execute_batch"):
                        deleted = conn.execute_batch([remove, blob])[0]["affected_row_count"] > 0
                    else:
                        deleted = conn.execute(*remove).rowcount > 0
                        if deleted:
                            conn.execute(*blob)
                    if deleted and bool(conn.execute("SELECT " + unused, (name, name)).fetchone()[0]):
                        fnames_to_unlink.append(name)
                else:
                    deleted = conn.execute(f"DELETE FROM {table} WHERE id = ? AND deleted_at IS NOT NULL", (item_id,)).rowcount > 0
            elif table in ("refuel_events", "costs"):
                target_type = "refuel" if table == "refuel_events" else "cost"
                att_rows = conn.execute(
                    "SELECT filename FROM attachments WHERE target_type=? AND target_id=?",
                    (target_type, item_id),
                ).fetchall() if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='attachments'").fetchone() else []
                att_names = [Path(ar["filename"]).name for ar in att_rows if ar["filename"]]
                stmts = [
                    (f"DELETE FROM {table} WHERE id=? AND deleted_at IS NOT NULL", (item_id,)),
                ]
                if att_rows:
                    # A zero-row parent DELETE is successful SQL on Turso. Guard the
                    # next statement inside the batch, before any other mutation.
                    stmts.append(("DELETE FROM attachments WHERE changes()=1 AND target_type=? AND target_id=?", (target_type, item_id)))
                for name in dict.fromkeys(att_names):
                    stmts.append((f"DELETE FROM file_blobs WHERE filename=? AND {unused} "
                                  f"AND NOT EXISTS (SELECT 1 FROM {table} WHERE id=?)",
                                  (name, name, name, item_id)))
                if hasattr(conn, "execute_batch") and len(stmts) > 1:
                    deleted = conn.execute_batch(stmts)[0]["affected_row_count"] > 0
                else:
                    deleted = conn.execute(*stmts[0]).rowcount > 0
                    if deleted:
                        for st in stmts[1:]:
                            conn.execute(*st)
                if deleted:
                    for name in dict.fromkeys(att_names):
                        if bool(conn.execute("SELECT " + unused, (name, name)).fetchone()[0]):
                            fnames_to_unlink.append(name)
            else:
                deleted = conn.execute(f"DELETE FROM {table} WHERE id = ? AND deleted_at IS NOT NULL", (item_id,)).rowcount > 0
        if deleted and fnames_to_unlink:
            target_dir = self.documents_dir if table == "documents" else self.uploads_dir
            for name in fnames_to_unlink:
                try:
                    (target_dir / name).unlink(missing_ok=True)
                except OSError:
                    pass
        return deleted

    # ------------------------------------------------------------------
    # Multi-tier Backups & Verified Restore
    # ------------------------------------------------------------------
    def _copy_off_machine(self, src_file: Path) -> None:
        raw_dir = os.environ.get("BACKUP_COPY_DIR", "").strip()
        if not raw_dir:
            return
        try:
            dst_dir = Path(raw_dir)
            if not dst_dir.is_dir():
                raise OSError("Backup destination unavailable")
            destination = dst_dir / src_file.name
            digest = _sha256_file(src_file)
            if destination.exists() and _sha256_file(destination) == digest:
                return
            with tempfile.TemporaryDirectory(dir=dst_dir) as tmp:
                stage = Path(tmp) / src_file.name
                shutil.copy2(src_file, stage)
                if _sha256_file(stage) != digest:
                    raise IOError("Backup copy mismatch")
                stage.replace(destination)
        except OSError:
            logger.warning("Off-machine backup copy failed. Will retry.")

    @staticmethod
    def _valid_backup(path):
        try:
            if not path.exists() or not path.stat().st_size:
                return False
            if path.suffix == ".zip":
                with zipfile.ZipFile(path) as archive:
                    return "manifest.json" in archive.namelist() and "telemetry.db" in archive.namelist() and archive.testzip() is None
            with closing(sqlite3.connect(path.resolve().as_uri() + "?immutable=1", uri=True)) as db:
                return "app_meta" in tables(db) and db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        except (sqlite3.Error, OSError, zipfile.BadZipFile):
            return False

    def _rotate(self, target, pattern, keep, build):
        with self._lock:
            try:
                created = not self._valid_backup(target)
                if created:
                    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
                        stage = Path(tmp) / target.name
                        build(stage)
                        if not self._valid_backup(stage):
                            raise ValueError("Backup validation failed")
                        stage.replace(target)
                copies = sorted(target.parent.glob(pattern), reverse=True)
                for path in copies[:max(keep, 1)]:
                    self._copy_off_machine(path)
                for old in copies[max(keep, 1):]:
                    old.unlink(missing_ok=True)
                return str(target) if created else None
            except Exception as exc:
                logger.warning("Backup failed (%s). Will retry.", type(exc).__name__)
                return None

    def maybe_daily_backup(self, keep_days: int = 30) -> Optional[str]:
        if is_turso_enabled():
            return None
        self.backups_daily_dir.mkdir(parents=True, exist_ok=True)
        target = self.backups_daily_dir / f"telemetry_{datetime.now(IST).strftime('%Y-%m-%d')}.db"
        return self._rotate(target, "telemetry_*.db", keep_days,
                            lambda dest: online_sqlite_backup(self.db_path, dest))

    def maybe_weekly_zip_backup(self, keep_weeks: int = 12) -> Optional[str]:
        if is_turso_enabled():
            return None
        self.backups_weekly_dir.mkdir(parents=True, exist_ok=True)
        now = datetime.now(IST)
        y, w, _ = now.isocalendar()
        target = self.backups_weekly_dir / f"venue_full_{y}-W{w:02d}.zip"
        return self._rotate(target, "venue_full_*.zip", keep_weeks, self.build_full_zip_backup)

    def build_full_zip_backup(self, dest_zip: Path) -> Path:
        dest_zip.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, tempfile.TemporaryDirectory() as tmpdir:
            tmp_db = Path(tmpdir) / "telemetry.db"
            online_sqlite_backup(self.db_path, tmp_db)
            with closing(sqlite3.connect(tmp_db)) as snapshot:
                check_files(snapshot, self.data_dir)
            checksums: Dict[str, str] = {"telemetry.db": _sha256_file(tmp_db)}
            with zipfile.ZipFile(dest_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.write(tmp_db, arcname="telemetry.db")
                for folder, prefix in ((self.uploads_dir, "uploads"), (self.documents_dir, "documents")):
                    if not folder.exists():
                        continue
                    for fp in folder.iterdir():
                        if fp.is_file() and not fp.is_symlink():
                            arc = f"{prefix}/{fp.name}"
                            zf.write(fp, arcname=arc)
                            checksums[arc] = _sha256_file(fp)
                manifest = {
                    "app": "Venue HX8 Hub",
                    "app_version": APP_VERSION,
                    "schema_version": self.schema_version,
                    "created_at": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"),
                    "sha256": checksums,
                }
                zf.writestr("manifest.json", json.dumps(manifest, indent=2))
            with zipfile.ZipFile(dest_zip) as archive:
                sizes = [item.file_size for item in archive.infolist()]
                if max(sizes) > 200 * 1024**2 or sum(sizes) > 500 * 1024**2 or dest_zip.stat().st_size > 510 * 1024**2:
                    raise ValueError("Backup exceeds ZIP limits. Use the full JSON export.")
        return dest_zip

    def verify_and_restore_zip(self, zip_path: Path, require_manifest: bool = True) -> Dict[str, Any]:
        with tempfile.TemporaryDirectory() as tmpdir:
            extract_dir = Path(tmpdir).resolve()
            with zipfile.ZipFile(zip_path, "r") as zf:
                total_size = 0
                for info in zf.infolist():
                    if stat.S_ISLNK(info.external_attr >> 16):
                        raise ValueError(f"Unsafe symlink in archive: {info.filename}")
                    if info.file_size > 200 * 1024 * 1024:
                        raise ValueError(f"Archive member too large: {info.filename}")
                    total_size += max(0, info.file_size)
                    if total_size > 500 * 1024 * 1024:
                        raise ValueError("Archive exceeds maximum uncompressed size (500 MB).")
                    target_p = (extract_dir / info.filename).resolve()
                    if not target_p.is_relative_to(extract_dir):
                        raise ValueError("Unsafe archive path detected.")
                zf.extractall(extract_dir)

            manifest_p = extract_dir / "manifest.json"
            restored_db = extract_dir / "telemetry.db"
            if not restored_db.exists():
                raise ValueError("Backup archive missing telemetry.db.")

            if require_manifest and not manifest_p.exists():
                raise ValueError("Backup archive missing required manifest.json.")

            if manifest_p.exists():
                manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
                checksums = manifest.get("sha256")
                if not isinstance(checksums, dict) or "telemetry.db" not in checksums:
                    raise ValueError("Backup manifest missing telemetry.db SHA-256 entry.")
                for rel_path, expected_hash in checksums.items():
                    file_p = (extract_dir / rel_path).resolve()
                    if not file_p.is_relative_to(extract_dir) or not file_p.is_file():
                        raise ValueError(f"Manifest entry missing or invalid: {rel_path}")
                    actual_hash = _sha256_file(file_p)
                    if not hmac.compare_digest(actual_hash, str(expected_hash).lower()):
                        raise ValueError(f"Checksum mismatch on {rel_path} inside backup ZIP.")
                manifested = {(extract_dir / rel).resolve() for rel in checksums} | {manifest_p.resolve()}
                for extracted_p in extract_dir.rglob("*"):
                    if extracted_p.is_file() and extracted_p.resolve() not in manifested:
                        raise ValueError(f"Unmanifested file inside backup ZIP: {extracted_p.relative_to(extract_dir).as_posix()}")

            # Validate SQLite integrity & foreign keys before touching live DB
            chk_conn = sqlite3.connect(restored_db)
            try:
                res = chk_conn.execute("PRAGMA quick_check").fetchone()[0]
                if res != "ok":
                    raise ValueError(f"Backup database failed integrity check: {res}")
                fk_errs = chk_conn.execute("PRAGMA foreign_key_check").fetchall()
                if fk_errs:
                    raise ValueError(f"Backup database failed foreign key check ({len(fk_errs)} violation(s)).")
            finally:
                chk_conn.close()

            if manifest_p.exists() and (manifest.get("app") != "Venue HX8 Hub" or not (
                    0 < int(manifest.get("schema_version", 0)) <= SCHEMA_VERSION)):
                raise ValueError("Incompatible backup manifest")
            with closing(sqlite3.connect(restored_db)) as check_db:
                if not {"telemetry_snapshots", "refuel_events"} <= tables(check_db):
                    raise ValueError("Missing required Venue tables")
            preflight(restored_db)

            # Migrate and rebuild away from live data. Put the files inside
            # the SQLite image so one transactional backup publishes both.
            from telemetry_store import TelemetryStore
            from fuelio_store import FuelioStore
            staged_store = TelemetryStore(restored_db, recovery=True)
            FuelioStore(restored_db)
            staged = DatabaseManager(restored_db)
            with staged.connect() as db:
                check_files(db, extract_dir, embed=True)
            staged_store.rebuild_journeys()
            ts = datetime.now(IST).strftime("%Y%m%d_%H%M%S_%f")
            safety = self.backups_premig_dir / f"telemetry_before_restore_{ts}.db"
            with self._lock:
                online_sqlite_backup(self.db_path, safety)
                publish(restored_db, self.db_path)
            logger.info("Backup restored successfully; safety backup at %s", safety.name)
            return {"ok": True, "safety_backup": safety.name}

    def export_full_backup_json(self) -> Dict[str, Any]:
        """Capture metadata and records in one transaction. Files are addressed by digest."""
        tables_data, row_counts = {}, {}
        catalog = ("SELECT type,name,sql FROM sqlite_master WHERE sql IS NOT NULL "
                   "AND name NOT LIKE 'sqlite_%' ORDER BY type DESC,name")
        with self._lock, self.connect(timeout=60.0) as conn:
            remote = hasattr(conn, "execute_batch")
            if not remote:
                conn.execute("BEGIN")
            ddl = [dict(row) for row in conn.execute(catalog).fetchall()]
            names = [o["name"] for o in ddl if o["type"] == "table" and o["name"] != "file_blobs"]
            queries = [catalog, "SELECT name,seq FROM sqlite_sequence",
                       "SELECT filename,kind,mime_type,original_name,size_bytes,sha256,created_at "
                       "FROM file_blobs ORDER BY filename"]
            queries += ['SELECT * FROM "' + t.replace('"', '""') + '"' for t in names]
            if remote:
                results = conn.execute_batch([(q, ()) for q in queries], read_only=True)
                def cursors():
                    for result in results:
                        cursor = conn.cursor()
                        cursor._populate(result)
                        yield cursor
                batch = cursors()
            else:
                batch = (conn.execute(q) for q in queries)
            if [dict(row) for row in next(batch).fetchall()] != ddl:
                raise ValueError("Schema changed during backup. Retry.")
            sequences = {r[0]: r[1] for r in next(batch).fetchall()}
            inventory = [dict(r) for r in next(batch).fetchall()]
            for tbl, cursor in zip(names, batch):
                cols = [d[0] for d in cursor.description]
                rows = cursor.fetchall()
                serial_rows = []
                for r in rows:
                    vals = []
                    for c in cols:
                        v = r[c]
                        if isinstance(v, (bytes, bytearray, memoryview)):
                            import base64
                            vals.append({"__blob_b64__": base64.b64encode(bytes(v)).decode("ascii")})
                        else:
                            vals.append(v)
                    serial_rows.append(vals)
                tables_data[tbl] = {"columns": cols, "rows": serial_rows}
                row_counts[tbl] = len(serial_rows)
            indexed = {item["filename"]: item for item in inventory}
            for table, kind, folder in (("documents", "document", self.documents_dir),
                                        ("attachments", "upload", self.uploads_dir)):
                group = tables_data.get(table)
                if not group:
                    continue
                for row in group["rows"]:
                    record = dict(zip(group["columns"], row))
                    name = record.get("filename")
                    if not name or name in indexed:
                        continue
                    path = folder / name
                    if remote or Path(name).name != name or not path.is_file() or path.is_symlink():
                        raise ValueError("Missing attachment")
                    indexed[name] = dict(filename=name, kind=kind, original_name=record.get("original_name"),
                                         mime_type=record.get("mime_type"), size_bytes=path.stat().st_size,
                                         sha256=_sha256_file(path), created_at=record.get("created_at", ""))
            inventory = sorted(indexed.values(), key=lambda item: item["filename"])
            row_counts["file_blobs"] = len(inventory)
        meta = tables_data.get("app_meta", {})
        schema_rev = next((str(r[1]).strip('"') for r in meta.get("rows", []) if r[0] == "db_schema_rev"),
                          str(self.schema_version))
        payload = {
            "files": inventory,
            "sequences": sequences,
            "format": "venue-hx8-full-backup-v1",
            "app": "Venue HX8 Hub",
            "app_version": APP_VERSION,
            "schema_version": self.schema_version,
            "schema_rev": schema_rev,
            "created_at": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"),
            "storage": "turso" if is_turso_enabled() else "sqlite",
            "sha256_tables": digest_json(tables_data),
            "row_counts": row_counts,
            "ddl": ddl,
            "tables": tables_data,
        }

        payload["manifest_sha256"] = digest_json(payload)
        return payload

    def stream_backup(self, payload):
        """A missing or changed file aborts the stream before the JSON closing delimiter."""
        import base64
        yield b'{"backup":'
        buffer = bytearray()
        for part in json.JSONEncoder(ensure_ascii=False).iterencode(payload):
            buffer.extend(part.encode())
            if len(buffer) >= 65536:
                yield bytes(buffer)
                buffer.clear()
        yield bytes(buffer)
        yield b',"items":['
        chunk = 192 * 1024  # multiple of three for concatenated base64
        for index, item in enumerate(payload["files"]):
            name, size = item["filename"], item["size_bytes"]
            if index:
                yield b','
            yield json.dumps(item).encode()[:-1] + b',"data_b64":"'
            digest = hashlib.sha256()
            with self.connect() as conn:
                for offset in range(0, size, chunk):
                    row = conn.execute("SELECT substr(data,?,?) FROM file_blobs WHERE filename=? AND sha256=?",
                                       (offset + 1, chunk, name, item["sha256"])).fetchone()
                    if row:
                        data = bytes(row[0])
                    elif not is_turso_enabled() and Path(name).name == name:
                        folder = self.documents_dir if item["kind"] == "document" else self.uploads_dir
                        with (folder / name).open("rb") as fh:
                            fh.seek(offset)
                            data = fh.read(chunk)
                    else:
                        raise ValueError("File changed during backup")
                    if len(data) != min(size - offset, chunk):
                        raise ValueError("File size changed during backup")
                    digest.update(data)
                    yield base64.b64encode(data)
            if digest.hexdigest() != item["sha256"]:
                raise ValueError("File digest changed during backup")
            yield b'"}'
        yield b']}'

    def _verified_at(self):
        with self.connect() as db:
            row = db.execute("SELECT value FROM app_meta WHERE key='backup_verified_at'").fetchone()
            return row[0] if row else None

    def get_backup_summary(self) -> Dict[str, Any]:
        if is_turso_enabled():
            return {
                "storage": "turso",
                "verified_at": self._verified_at(),
                "daily_count": 0,
                "latest_daily": None,
                "weekly_count": 0,
                "latest_weekly": None,
                "db_size_bytes": 0,
                "integrity": "turso-managed",
                "schema_version": self.schema_version,
            }
        daily = sorted(self.backups_daily_dir.glob("telemetry_*.db"), reverse=True)
        weekly = sorted(self.backups_weekly_dir.glob("venue_full_*.zip"), reverse=True)
        return {
            "storage": "sqlite",
            "daily_count": len(daily),
            "latest_daily": daily[0].name if daily else None,
            "weekly_count": len(weekly),
            "latest_weekly": weekly[0].name if weekly else None,
            "db_size_bytes": self.db_path.stat().st_size if self.db_path.exists() else 0,
            "integrity": self.integrity_status,
            "schema_version": self.schema_version,
        }
