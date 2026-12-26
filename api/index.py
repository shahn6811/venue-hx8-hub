"""Vercel Serverless WSGI entrypoint for Venue HX8 Hub (Python 3.13 + Turso)."""

from __future__ import annotations

import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Vercel's bundle directory is read-only; /tmp is writable for logs/temp files.
os.environ.setdefault("TELEMETRY_DATA_DIR", "/tmp/venue_data")
# Serverless functions don't run background polling threads — GitHub Actions calls /api/poll.
os.environ.setdefault("VENUE_DISABLE_POLLER", "1")

from app import app  # noqa: E402, F401
