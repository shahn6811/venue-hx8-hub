"""Use disposable stores, with neither desktop log imports nor real vehicle access."""
import os
import tempfile
from pathlib import Path

_test_data = tempfile.TemporaryDirectory(prefix="venue-test-", ignore_cleanup_errors=True)
os.environ["TELEMETRY_DATA_DIR"] = _test_data.name
os.environ["VENUE_DISABLE_POLLER"] = "1"
for key in list(os.environ):
    if key.startswith(("BLUELINK_", "TURSO_", "TELEGRAM_")) or key in ("NOTIFY_WEBHOOK_URL", "BACKUP_COPY_DIR"):
        os.environ.pop(key, None)

import config
config.LEGACY_JSONL_FILE = Path(_test_data.name) / "absent.jsonl"
config.LEGACY_DESKTOP_JSON_FILE = Path(_test_data.name) / "absent.json"
