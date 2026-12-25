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

        # 2. Copy rows table-by-table
        tables = [o["name"] for o in objs if o["type"] == "table"]
        total_rows = 0
        for tbl in tables:
            rows = src.execute(f'SELECT * FROM "{tbl}"').fetchall()
            if not rows:
                continue
            cols = list(rows[0].keys())
            col_list = ", ".join(f'"{c}"' for c in cols)
            placeholders = ", ".join(["?"] * len(cols))
            sql = f'INSERT OR REPLACE INTO "{tbl}" ({col_list}) VALUES ({placeholders})'
            for i in range(0, len(rows), 50):
                batch = [tuple(r[c] for c in cols) for r in rows[i:i + 50]]
                dst.executemany(sql, batch)
            total_rows += len(rows)
            print(f"  Migrated {tbl}: {len(rows)} rows")

        uv = int(src.execute("PRAGMA user_version").fetchone()[0])
        dst.execute(f"PRAGMA user_version = {uv}")
        print(f"Done! Migrated {total_rows} total rows across {len(tables)} tables (schema v{uv}).")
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
