"""Offline recovery primitives. The caller must quiesce writers during publication."""
from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3


def tables(db):
    return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def check(db):
    if db.execute("PRAGMA quick_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("Database integrity check failed")


def check_files(db, directory=None, embed=False):
    available = tables(db)
    for table, folder, kind in (("documents", "documents", "document"), ("attachments", "uploads", "upload")):
        if table not in available:
            continue
        for name, in db.execute(f"SELECT DISTINCT filename FROM {table} WHERE COALESCE(filename,'')<>''"):
            if name != Path(name).name:
                raise ValueError("Invalid attachment name")
            if "file_blobs" in available and db.execute(
                    "SELECT 1 FROM file_blobs WHERE filename=?", (name,)).fetchone():
                continue
            path = directory / folder / name if directory else None
            if not path or not path.is_file() or path.is_symlink():
                raise ValueError("Missing referenced attachment")
            if embed:
                data = path.read_bytes()
                db.execute("INSERT INTO file_blobs(filename,kind,size_bytes,sha256,data,created_at) "
                           "VALUES(?,?,?,?,?,datetime('now'))",
                           (name, kind, len(data), hashlib.sha256(data).hexdigest(), data))
    if "file_blobs" in available:
        for data, size, digest in db.execute("SELECT data,size_bytes,sha256 FROM file_blobs"):
            if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
                raise ValueError("Damaged attachment")


def publish(stage, target):
    # SQLite backup commits the destination in one transaction, including WAL databases.
    # Fold current protection state into the staged image before touching the target.
    with closing(sqlite3.connect(stage)) as src, closing(sqlite3.connect(target)) as dst:
        old, new = tables(dst), tables(src)
        with src:
            for table, columns in (("wake_attempts", "id,reserved_at,protected_until,outcome"),
                                   ("revoked_tokens", "jti,exp")):
                if table in old:
                    if table not in new:
                        raise ValueError("Restore would discard operational protections")
                    marks = ",".join("?" for _ in columns.split(","))
                    src.executemany(f"INSERT OR REPLACE INTO {table} ({columns}) VALUES ({marks})",
                                    dst.execute(f"SELECT {columns} FROM {table}"))
            if "app_meta" in new:
                # Revoke-all is represented by a monotonically increasing epoch.
                # A fresh target has no current revocation history to consult.
                def epoch(db):
                    row = db.execute("SELECT value FROM app_meta WHERE key='auth_token_epoch'").fetchone()
                    return int(row[0]) if row else 0

                if "app_meta" in old and "wake_attempts" in old:
                    generation = max(epoch(src), epoch(dst))
                else:
                    import time
                    generation = max(epoch(src) + 1, time.time_ns())
                    src.execute("INSERT OR REPLACE INTO app_meta(key,value) VALUES "
                                "('recovery_until',datetime('now','+330 minutes','+900 seconds'))")
                src.execute("INSERT OR REPLACE INTO app_meta(key,value) VALUES ('auth_token_epoch',?)",
                            (str(generation),))
            if "app_meta" in old:
                src.executemany("INSERT OR REPLACE INTO app_meta(key,value) VALUES(?,?)",
                                dst.execute("SELECT key,value FROM app_meta WHERE key IN "
                                            "('recovery_until','setting:force_cooldown_s','fastag_webhook_key')"))
                last = dst.execute("SELECT value FROM app_meta WHERE key='last_force_at'").fetchone()
                if last:
                    src.execute("INSERT INTO app_meta VALUES ('last_force_at',?) ON CONFLICT(key) "
                                "DO UPDATE SET value=max(value,excluded.value)", last)
        check(src)
        src.backup(dst)


def digest_json(obj):
    import json
    digest = hashlib.sha256()
    for part in json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=False).iterencode(obj):
        digest.update(part.encode())
    return digest.hexdigest()
