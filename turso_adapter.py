"""
Drop-in sqlite3-compatible HTTP adapter for Turso (libSQL Hrana v2 /v2/pipeline).

Uses `requests` only (zero native/Rust C-extension build dependencies), so it
runs identically on Windows Python 3.14 and Render Linux Python 3.13.
"""

from __future__ import annotations

import base64
import re
import sqlite3
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
import requests

_THREAD_LOCAL = threading.local()


def _get_shared_session(endpoint: str, auth_token: str) -> requests.Session:
    key = (endpoint, auth_token.strip())
    sessions = getattr(_THREAD_LOCAL, "sessions", None)
    if sessions is None:
        sessions = {}
        _THREAD_LOCAL.sessions = sessions
    sess = sessions.get(key)
    if sess is None:
        sess = requests.Session()
        sess.headers.update({
            "Authorization": f"Bearer {key[1]}",
            "Content-Type": "application/json",
        })
        sessions[key] = sess
    return sess


_READ_ONLY_SQL_RE = re.compile(r"^\s*(?:SELECT|WITH)\b", re.IGNORECASE)
_MUTATING_SQL_RE = re.compile(r"\b(?:INSERT|UPDATE|DELETE|REPLACE|ALTER|DROP|CREATE|VACUUM|REINDEX|ATTACH|DETACH)\b", re.IGNORECASE)


def _is_retryable_read(sql: str) -> bool:
    return bool(_READ_ONLY_SQL_RE.match(sql) and not _MUTATING_SQL_RE.search(sql))


def _normalize_turso_url(raw_url: str) -> str:
    url = raw_url.strip().rstrip("/")
    if url.startswith("libsql://"):
        url = "https://" + url[len("libsql://"):]
    elif url.startswith("ws://"):
        url = "http://" + url[len("ws://"):]
    elif url.startswith("wss://"):
        url = "https://" + url[len("wss://"):]
    return f"{url}/v2/pipeline"


def _encode_arg(val: Any) -> Dict[str, Any]:
    if val is None:
        return {"type": "null"}
    if isinstance(val, bool):
        return {"type": "integer", "value": "1" if val else "0"}
    if isinstance(val, int):
        return {"type": "integer", "value": str(val)}
    if isinstance(val, float):
        return {"type": "float", "value": val}
    if isinstance(val, (bytes, bytearray, memoryview)):
        return {"type": "blob", "base64": base64.b64encode(bytes(val)).decode("ascii")}
    return {"type": "text", "value": str(val)}


def _decode_cell(cell: Dict[str, Any]) -> Any:
    ctype = cell.get("type")
    if ctype == "null" or ctype is None:
        return None
    val = cell.get("value")
    if ctype == "integer":
        return int(val)
    if ctype == "float":
        return float(val)
    if ctype == "blob":
        b64 = cell.get("base64") or ""
        return base64.b64decode(b64)
    return val


def _split_sql_statements(script: str) -> List[str]:
    """Split a SQL script on ';' outside single/double quotes and comments."""
    stmts: List[str] = []
    buf: List[str] = []
    in_sq = False
    in_dq = False
    in_line_comment = False
    in_block_comment = False
    i = 0
    n = len(script)
    while i < n:
        ch = script[i]
        nxt = script[i + 1] if i + 1 < n else ""
        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
                buf.append(ch)
            i += 1
            continue
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue
        if not in_sq and not in_dq and ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if not in_sq and not in_dq and ch == "-" and nxt == "-":
            in_line_comment = True
            i += 2
            continue
        if ch == "'" and not in_dq:
            if in_sq and nxt == "'":
                buf.append("''")
                i += 2
                continue
            in_sq = not in_sq
            buf.append(ch)
        elif ch == '"' and not in_sq:
            in_dq = not in_dq
            buf.append(ch)
        elif ch == ";" and not in_sq and not in_dq:
            s = "".join(buf).strip()
            if s:
                stmts.append(s)
            buf = []
        else:
            buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        stmts.append(tail)
    return stmts


_SKIP_PRAGMA_RE = re.compile(r"^\s*PRAGMA\s+(?:journal_mode|synchronous|busy_timeout|foreign_keys)\b|^\s*PRAGMA\s+user_version\s*=", re.IGNORECASE)


class TursoRow:
    """sqlite3.Row-compatible mapping + positional tuple accessor."""

    __slots__ = ("_cols", "_vals", "_map")

    def __init__(self, cols: Sequence[str], vals: Sequence[Any]) -> None:
        self._cols = tuple(cols)
        self._vals = tuple(vals)
        self._map = {c: v for c, v in zip(self._cols, self._vals)}

    def keys(self) -> Tuple[str, ...]:
        return self._cols

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, (int, slice)):
            return self._vals[key]
        return self._map[key]

    def __contains__(self, key: object) -> bool:
        return key in self._map

    def __iter__(self):
        return iter(self._vals)

    def __len__(self) -> int:
        return len(self._vals)

    def get(self, key: str, default: Any = None) -> Any:
        return self._map.get(key, default)

    def __repr__(self) -> str:
        return f"TursoRow({self._map!r})"


class TursoCursor:
    def __init__(self, conn: "TursoConnection") -> None:
        self._conn = conn
        self._rows: List[TursoRow] = []
        self._idx = 0
        self.lastrowid: Optional[int] = None
        self.rowcount: int = -1
        self.description: Optional[Tuple[Tuple[str, None, None, None, None, None, None], ...]] = None

    def execute(self, sql: str, params: Sequence[Any] = ()) -> "TursoCursor":
        if _SKIP_PRAGMA_RE.match(sql):
            if "busy_timeout" in sql.lower():
                self._rows = [TursoRow(["timeout"], [20000])]
            elif "synchronous" in sql.lower():
                self._rows = [TursoRow(["synchronous"], [1])]
            else:
                self._rows = []
            self._idx = 0
            self.rowcount = 0
            return self
        res = self._conn._pipeline([{"type": "execute", "stmt": {"sql": sql, "args": [_encode_arg(p) for p in params]}}])[0]
        self._populate(res)
        return self

    def executemany(self, sql: str, seq_of_params: Iterable[Sequence[Any]]) -> "TursoCursor":
        reqs = [
            {"type": "execute", "stmt": {"sql": sql, "args": [_encode_arg(p) for p in params]}}
            for params in seq_of_params
        ]
        if not reqs:
            self.rowcount = 0
            return self
        results = self._conn._pipeline(reqs)
        total = 0
        for r in results:
            total += int(r.get("affected_row_count") or 0)
        self.rowcount = total
        self._rows = []
        self._idx = 0
        return self

    def _populate(self, res: Dict[str, Any]) -> None:
        cols = [c["name"] for c in (res.get("cols") or [])]
        raw_rows = res.get("rows") or []
        self._rows = [TursoRow(cols, [_decode_cell(c) for c in row]) for row in raw_rows]
        self._idx = 0
        self.description = tuple((c, None, None, None, None, None, None) for c in cols) if cols else None
        lid = res.get("last_insert_rowid")
        self.lastrowid = int(lid) if lid is not None else None
        self.rowcount = int(res.get("affected_row_count") or 0)

    def fetchone(self) -> Optional[TursoRow]:
        if self._idx >= len(self._rows):
            return None
        row = self._rows[self._idx]
        self._idx += 1
        return row

    def fetchall(self) -> List[TursoRow]:
        rem = self._rows[self._idx:]
        self._idx = len(self._rows)
        return rem

    def __iter__(self):
        return iter(self.fetchall())


class TursoConnection:
    """Thread-safe stateless Hrana v2 connection matching sqlite3.Connection API."""

    def __init__(self, db_url: str, auth_token: str, timeout: float = 20.0) -> None:
        self.endpoint = _normalize_turso_url(db_url)
        self.timeout = timeout
        self.row_factory: Any = TursoRow
        self._session = _get_shared_session(self.endpoint, auth_token)

    def _pipeline(self, requests_list: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        payload = {"baton": None, "requests": [*requests_list, {"type": "close"}]}
        resp = None
        retry_read = all(r.get("type") == "execute" and
                         _is_retryable_read(r["stmt"]["sql"])
                         for r in requests_list)
        last_exc: Optional[Exception] = None
        for attempt in range(2 if retry_read else 1):
            try:
                resp = self._session.post(self.endpoint, json=payload, timeout=self.timeout)
            except requests.RequestException as exc:
                last_exc = exc
                if attempt == 0 and retry_read:
                    time.sleep(0.35)
                    continue
                raise sqlite3.OperationalError(f"Turso request failed: {type(exc).__name__}: {exc}") from exc
            if resp.status_code in (429, 502, 503, 504) and attempt == 0 and retry_read:
                time.sleep(0.35)
                continue
            break
        if resp is None:
            raise sqlite3.OperationalError(f"Turso request failed: {last_exc}")
        if resp.status_code in (401, 403):
            raise sqlite3.OperationalError(f"Turso auth failed (HTTP {resp.status_code}) — check TURSO_AUTH_TOKEN.")
        if not resp.ok:
            raise sqlite3.OperationalError(f"Turso HTTP {resp.status_code}: {resp.text[:200]}")
        try:
            body = resp.json()
        except ValueError as exc:
            raise sqlite3.OperationalError(f"Turso returned non-JSON response: {resp.text[:200]}") from exc
        out: List[Dict[str, Any]] = []
        for item in body.get("results") or []:
            if item.get("type") == "error":
                msg = str((item.get("error") or {}).get("message") or "Turso SQL error")
                low = msg.lower()
                if "constraint" in low or "unique" in low or "foreign key" in low:
                    raise sqlite3.IntegrityError(msg)
                raise sqlite3.OperationalError(msg)
            inner = (item.get("response") or {})
            if inner.get("type") == "batch":
                batch = inner["result"]
                for error in batch["step_errors"]:
                    if error:
                        msg = str(error.get("message", "batch failed"))
                        low = msg.lower()
                        if "constraint" in low or "unique" in low or "foreign key" in low:
                            raise sqlite3.IntegrityError(msg)
                        raise sqlite3.OperationalError(msg)
                out.extend(batch["step_results"][:-1])  # omit skipped rollback
            if inner.get("type") == "execute":
                out.append(inner.get("result") or {})
        return out

    def cursor(self) -> TursoCursor:
        return TursoCursor(self)

    def execute(self, sql: str, params: Sequence[Any] = ()) -> TursoCursor:
        cur = self.cursor()
        cur.execute(sql, params)
        return cur

    def executemany(self, sql: str, seq_of_params: Iterable[Sequence[Any]]) -> TursoCursor:
        cur = self.cursor()
        cur.executemany(sql, seq_of_params)
        return cur

    def executescript(self, script: str) -> None:
        stmts = [s for s in _split_sql_statements(script) if not _SKIP_PRAGMA_RE.match(s)]
        if not stmts:
            return
        # Batch up to 40 statements per pipeline request
        for i in range(0, len(stmts), 40):
            batch = [{"type": "execute", "stmt": {"sql": s, "args": []}} for s in stmts[i:i + 40]]
            self._pipeline(batch)

    def execute_batch(self, statements: Sequence[Tuple[str, Sequence[Any]]], *, read_only: bool = False) -> List[Dict[str, Any]]:
        """One stream, conditional statements and explicit rollback on a failed step."""
        if not statements:
            return []
        steps = [{"stmt": {"sql": "BEGIN" if read_only else "BEGIN IMMEDIATE"}}]
        for sql, params in [*statements, ("COMMIT", ())]:
            steps.append({"condition": {"type": "ok", "step": len(steps) - 1},
                          "stmt": {"sql": sql, "args": [_encode_arg(p) for p in params]}})
        steps.append({"condition": {"type": "not", "cond": {"type": "ok", "step": len(steps) - 1}},
                      "stmt": {"sql": "ROLLBACK"}})
        results = self._pipeline([{"type": "batch", "batch": {"steps": steps}}])
        if len(results) != len(statements) + 2 or any(r is None for r in results):
            raise sqlite3.OperationalError("Incomplete transaction response")
        return results[1:-1]

    def commit(self) -> None:
        """No-op: Hrana v2 stateless pipeline auto-commits each request. Use execute_batch() for multi-step atomicity."""
        pass

    def rollback(self) -> None:
        """No-op: Hrana v2 stateless pipeline cannot roll back prior HTTP requests. Use execute_batch() instead."""
        pass

    def close(self) -> None:
        # Keep shared HTTPS connection pool alive across queries for low latency.
        pass

    def __enter__(self) -> "TursoConnection":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()
