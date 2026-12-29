"""
Push all tables and rows from local data/telemetry.db into Turso (libSQL).

Usage (PowerShell):
  $env:TURSO_DATABASE_URL = "libsql://your-db-org.turso.io"
  $env:TURSO_AUTH_TOKEN   = "your-token"
  python scripts/migrate_to_turso.py
"""

from __future__ import annotations

import os
from pathlib import Path
from collections import Counter
import sqlite3
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from config import TELEMETRY_DB_FILE
from turso_adapter import TursoConnection


def migrate(local_db: Path, turso_url: str, turso_token: str) -> None:
    if not local_db.exists():
        raise FileNotFoundError(f"Local DB not found: {local_db}")

    src = sqlite3.connect(local_db)
    src.row_factory = sqlite3.Row
    dst = TursoConnection(turso_url, turso_token, timeout=30.0)

    try:
        src.execute("BEGIN")
        from scripts.recovery import check, check_files
        check(src)
        check_files(src)
        if dst.execute("SELECT 1 FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' LIMIT 1").fetchone():
            raise RuntimeError("Migration requires a fresh staging database. Discard partial targets.")
        # 1. Create tables & indexes in dependency-safe order
        objs = src.execute(
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
            "ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 ELSE 2 END, name"
        ).fetchall()

        ddl_stmts = []
        for obj in objs:
            s = obj["sql"].strip()
            if obj["type"] == "table" and "IF NOT EXISTS" not in s.upper():
                s = s.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1)
            elif obj["type"] == "index" and "IF NOT EXISTS" not in s.upper():
                s = s.replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1)
                s = s.replace("CREATE UNIQUE INDEX ", "CREATE UNIQUE INDEX IF NOT EXISTS ", 1)
            ddl_stmts.append(s)

        if ddl_stmts:
            dst.executescript(";\n".join(ddl_stmts) + ";")

        # 2. Copy rows table-by-table in transactional batches & verify row counts
        raw_tables = sorted(o["name"] for o in objs if o["type"] == "table")
        deps = {t: set() for t in raw_tables}
        for t in raw_tables:
            for fk in src.execute(f'PRAGMA foreign_key_list("{t}")').fetchall():
                parent = fk["table"]
                if parent in deps and parent != t:
                    deps[t].add(parent)
        tables: list[str] = []
        remaining = set(raw_tables)
        while remaining:
            ready = sorted(t for t in remaining if not (deps[t] & remaining))
            if not ready:
                tables.extend(sorted(remaining))
                break
            tables.extend(ready)
            remaining -= set(ready)
        total_rows = 0
        for tbl in tables:
            rows = src.execute(f'SELECT * FROM "{tbl}"').fetchall()
            if not rows:
                if dst.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0]:
                    raise RuntimeError("Unexpected rows in empty table")
                continue
            cols = list(rows[0].keys())
            col_list = ", ".join(f'"{c}"' for c in cols)
            placeholders = ", ".join(["?"] * len(cols))
            sql = f'INSERT INTO "{tbl}" ({col_list}) VALUES ({placeholders})'
            step = 1 if tbl == "file_blobs" else 50
            for i in range(0, len(rows), step):
                batch = [(sql, tuple(r[c] for c in cols)) for r in rows[i:i + step]]
                if hasattr(dst, "execute_batch"):
                    dst.execute_batch(batch)
                else:
                    dst.executemany(sql, [params for _, params in batch])
            dst_count = int(dst.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0])
            if dst_count != len(rows):
                raise RuntimeError(
                    f"Migration verification failed on {tbl}: destination has {dst_count} rows, source had {len(rows)}."
                )
            expected = Counter(tuple(row) for row in rows)
            actual = Counter(tuple(row) for row in dst.execute(f'SELECT * FROM "{tbl}"').fetchall())
            if expected != actual:
                raise RuntimeError(f"Migration content mismatch in {tbl}")
            total_rows += len(rows)
            print(f"  Migrated & verified {tbl}: {len(rows)} rows (dst={dst_count})")

        if src.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'").fetchone():
            for name, seq in src.execute("SELECT name,seq FROM sqlite_sequence"):
                dst.execute_batch([("DELETE FROM sqlite_sequence WHERE name=?", (name,)),
                                   ("INSERT INTO sqlite_sequence(name,seq) VALUES(?,?)", (name, seq))])
        uv = int(src.execute("PRAGMA user_version").fetchone()[0])
        rev_row = None
        if "app_meta" in tables:
            rev_row = src.execute("SELECT value FROM app_meta WHERE key = 'db_schema_rev'").fetchone()
        if rev_row and rev_row["value"] is not None:
            dst.execute(
                "INSERT INTO app_meta (key, value) VALUES ('db_schema_rev', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(rev_row["value"]),),
            )
        print(f"Done! Migrated & verified {total_rows} total rows across {len(tables)} tables (source user_version v{uv}).")
    finally:
        src.close()
        dst.close()


if __name__ == "__main__":
    url = os.environ.get("TURSO_DATABASE_URL", "").strip()
    tok = os.environ.get("TURSO_AUTH_TOKEN", "").strip()
    if not url or not tok:
        print("Error: set TURSO_DATABASE_URL and TURSO_AUTH_TOKEN environment variables first.", file=sys.stderr)
        raise SystemExit(1)
    migrate(TELEMETRY_DB_FILE, url, tok)
