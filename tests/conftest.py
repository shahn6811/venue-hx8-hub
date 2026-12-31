"""Use disposable stores, with neither desktop log imports nor real vehicle/network access."""
import ipaddress
import os
import socket
import tempfile
from pathlib import Path

_test_data = tempfile.TemporaryDirectory(prefix="venue-test-", ignore_cleanup_errors=True)
os.environ["TELEMETRY_DATA_DIR"] = _test_data.name
os.environ["VENUE_DISABLE_POLLER"] = "1"
os.environ["VENUE_DISABLE_WINREG"] = "1"
os.environ["VENUE_DISABLE_LIVE_VEHICLE"] = "1"
_STRIP_PREFIXES = (
    "BLUELINK_", "TURSO_", "TELEGRAM_", "NTFY_", "GEMINI_", "OCR_",
    "ORS_", "GEOAPIFY_", "LOCATIONIQ_", "CARTO_", "SENTRY_",
    "NOTIFY_", "BACKUP_", "EXTERNAL_",
)
for key in list(os.environ):
    if key.startswith(_STRIP_PREFIXES) or key in ("VERCEL", "VENUE_PASSCODE", "VENUE_API_TOKEN", "FLASK_SECRET_KEY"):
        os.environ.pop(key, None)


def _is_loopback(host) -> bool:
    if host is None:
        return False
    h = str(host).strip().lower().strip("[]")
    if h in ("localhost", "127.0.0.1", "::1", ""):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


_orig_connect = socket.socket.connect
_orig_connect_ex = socket.socket.connect_ex
_orig_create_conn = socket.create_connection


def _block_external(address) -> None:
    host = address[0] if isinstance(address, tuple) and address else address
    if not _is_loopback(host):
        raise RuntimeError(f"TEST_ISOLATION_BLOCKED_OUTBOUND:{type(host).__name__}")


socket.socket.connect = lambda self, addr: (_block_external(addr), _orig_connect(self, addr))[1]
socket.socket.connect_ex = lambda self, addr: (_block_external(addr), _orig_connect_ex(self, addr))[1]
socket.create_connection = lambda addr, *a, **kw: (_block_external(addr), _orig_create_conn(addr, *a, **kw))[1]

import config
config.LEGACY_JSONL_FILE = Path(_test_data.name) / "absent.jsonl"
config.LEGACY_DESKTOP_JSON_FILE = Path(_test_data.name) / "absent.json"
