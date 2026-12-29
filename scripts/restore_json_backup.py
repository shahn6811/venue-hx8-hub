"""
Restore a manifest-bound full JSON backup with inline or matching external files
into an empty/isolated SQLite database and verify SHA-256 and row counts.

Usage:
  python scripts/restore_json_backup.py backup.json target.db
"""

from __future__ import annotations

import argparse
import tempfile
if __package__:
    from .recovery import publish, check_files, digest_json
else:
    from recovery import publish, check_files, digest_json
import base64
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Dict, Optional


def _decode_val(val: Any) -> Any:
    if isinstance(val, dict) and set(val.keys()) == {"__blob_b64__"}:
        return base64.b64decode(val["__blob_b64__"])
    return val


def restore_json_backup(
    backup_json_path: Path,
    target_db_path: Path,
    blobs_json_path: Optional[Path] = None,
    overwrite: bool = False,
) -> Dict[str, Any]:
    if target_db_path.exists() and target_db_path.stat().st_size > 0 and not overwrite:
        raise FileExistsError(
            f"Refusing to overwrite non-empty database: {target_db_path}. Pass --overwrite explicitly."
        )

    target_db_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target_db_path.parent) as tmp:
        stage = Path(tmp) / "verified.db"
        result = _restore(backup_json_path, stage, blobs_json_path)
        publish(stage, target_db_path)
        return result


def _restore(backup_json_path, target_db_path, blobs_json_path):
    payload = json.loads(backup_json_path.read_text(encoding="utf-8"))
    inline = payload.get("items") if "backup" in payload else None
    payload = payload.get("backup", payload)
    if payload.get("format") != "venue-hx8-full-backup-v1":
        raise ValueError(f"Unsupported backup format: {payload.get('format')!r}")

    tables = payload.get("tables")
    expected_counts = payload.get("row_counts") or {}
    ddl = payload.get("ddl") or []
    if not isinstance(tables, dict) or not isinstance(ddl, list):
        raise ValueError("Invalid backup payload: missing tables or ddl.")

    actual_sha = digest_json(tables)
    if actual_sha != payload.get("sha256_tables"):
        raise ValueError("Backup tables SHA-256 verification failed.")

    manifest = payload.pop("manifest_sha256", None)
    if not manifest or digest_json(payload) != manifest:
        raise ValueError("Backup manifest SHA-256 missing or invalid")
    if payload.get("app") != "Venue HX8 Hub" or not {"app_meta", "telemetry_snapshots", "refuel_events"} <= tables.keys():
        raise ValueError("Missing required Venue tables")
    inventory = {item["filename"]: item for item in payload["files"]}
    if len(inventory) != expected_counts["file_blobs"] or len(inventory) != len(payload["files"]):
        raise ValueError("Invalid file inventory")
    if inventory and inline is None and not blobs_json_path:
        raise ValueError("Missing backup attachments")
    conn = sqlite3.connect(target_db_path)
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        # 1. Recreate tables first, then indexes
        for obj in sorted(ddl, key=lambda o: 0 if o.get("type") == "table" else 1):
            sql = str(obj.get("sql") or "").strip()
            if not sql:
                continue
            if obj.get("type") == "table" and "IF NOT EXISTS" not in sql.upper():
                sql = sql.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1)
            elif obj.get("type") == "index" and "IF NOT EXISTS" not in sql.upper():
                sql = sql.replace("CREATE UNIQUE INDEX ", "CREATE UNIQUE INDEX IF NOT EXISTS ", 1)
                sql = sql.replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1)
            conn.execute(sql)

        # 2. Restore rows inside a single transaction
        restored_counts: Dict[str, int] = {}
        with conn:
            for tbl, tdata in tables.items():
                cols = tdata.get("columns") or []
                rows = tdata.get("rows") or []
                if rows and cols:
                    col_sql = ", ".join(f'"{c}"' for c in cols)
                    ph = ", ".join(["?"] * len(cols))
                    conn.executemany(
                        f'INSERT OR REPLACE INTO "{tbl}" ({col_sql}) VALUES ({ph})',
                        [[_decode_val(v) for v in row] for row in rows],
                    )
                restored_counts[tbl] = int(conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0])
                exp = expected_counts.get(tbl)
                if exp is not None and restored_counts[tbl] != int(exp):
                    raise ValueError(f"Row count mismatch on {tbl}: got {restored_counts[tbl]}, expected {exp}.")

            if blobs_json_path is not None or inline is not None:
                blob_payload = ({"items": inline, "total": len(inventory)} if inline is not None
                                else json.loads(blobs_json_path.read_text(encoding="utf-8")))
                items = blob_payload.get("items") or []
                if len(items) != len(inventory):
                    raise ValueError("Incomplete backup attachments")
                for item in items:
                    expected = inventory.pop(item["filename"], None)
                    if expected != {k: v for k, v in item.items() if k != "data_b64"}:
                        raise ValueError("Wrong attachment set")
                    raw = base64.b64decode(item["data_b64"], validate=True)
                    if len(raw) != item["size_bytes"]:
                        raise ValueError("Wrong file size")
                    digest = hashlib.sha256(raw).hexdigest()
                    if item.get("sha256") and digest != str(item["sha256"]).lower():
                        raise ValueError(f"Blob SHA-256 mismatch for {item.get('filename')}")
                    conn.execute(
                        "INSERT OR REPLACE INTO file_blobs "
                        "(filename, kind, mime_type, original_name, size_bytes, sha256, data, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            item["filename"],
                            item.get("kind") or "upload",
                            item.get("mime_type"),
                            item.get("original_name"),
                            len(raw),
                            digest,
                            raw,
                            item.get("created_at") or "",
                        ),
                    )
                restored_counts["file_blobs"] = int(conn.execute("SELECT COUNT(*) FROM file_blobs").fetchone()[0])
                if "total" in blob_payload and restored_counts["file_blobs"] != int(blob_payload["total"]):
                    raise ValueError("Restored file_blobs count does not match blob backup total.")

            for name, seq in payload["sequences"].items():
                conn.execute("DELETE FROM sqlite_sequence WHERE name=?", (name,))
                conn.execute("INSERT INTO sqlite_sequence(name,seq) VALUES(?,?)", (name, seq))
            check_files(conn)
        conn.execute("PRAGMA foreign_keys=ON")
        qc = conn.execute("PRAGMA quick_check").fetchone()[0]
        if qc != "ok":
            raise ValueError(f"Restored DB failed quick_check: {qc}")
        fk = conn.execute("PRAGMA foreign_key_check").fetchall()
        if fk:
            raise ValueError(f"Restored DB failed foreign_key_check ({len(fk)} violation(s)).")
        if payload.get("schema_version") is not None:
            conn.execute(f"PRAGMA user_version = {int(payload['schema_version'])}")
        conn.commit()
    finally:
        conn.close()

    return {
        "ok": True,
        "schema_version": payload.get("schema_version"),
        "schema_rev": payload.get("schema_rev"),
        "tables": len(tables),
        "row_counts": restored_counts,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Restore Venue HX8 full JSON backup into an isolated SQLite DB.")
    parser.add_argument("backup_json", type=Path)
    parser.add_argument("target_db", type=Path)
    parser.add_argument("--blobs", type=Path, default=None)
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()
    res = restore_json_backup(args.backup_json, args.target_db, args.blobs, overwrite=args.overwrite)
    print(f"Restore verified: {res['tables']} tables, schema v{res['schema_version']} ({res['schema_rev']}).")

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        raise SystemExit(f"Restore rejected ({type(exc).__name__})") from None
