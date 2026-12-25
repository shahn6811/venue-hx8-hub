"""Shared IST timezone and timestamp parsing utilities (single source of truth)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

IST = timezone(timedelta(hours=5, minutes=30))
FMT = "%Y-%m-%d %H:%M:%S"

_DT_PATTERNS = (
    (FMT, 19),
    ("%Y-%m-%dT%H:%M:%S", 19),
    ("%Y-%m-%d %H:%M", 16),
    ("%Y-%m-%dT%H:%M", 16),
    ("%Y-%m-%d", 10),
)


def now_ist() -> datetime:
    """Current timezone-aware datetime in IST (UTC+05:30)."""
    return datetime.now(IST)


def now_ist_str() -> str:
    """Current IST timestamp formatted as YYYY-MM-DD HH:MM:SS."""
    return now_ist().strftime(FMT)


def parse_dt(ts: Optional[str]) -> Optional[datetime]:
    """Parse common ISO / SQLite timestamp strings into IST-aware datetime."""
    if not ts:
        return None
    s = str(ts).strip()
    if not s:
        return None
    for fmt, ln in _DT_PATTERNS:
        if len(s) >= ln:
            try:
                return datetime.strptime(s[:ln], fmt).replace(tzinfo=IST)
            except ValueError:
                continue
    return None
