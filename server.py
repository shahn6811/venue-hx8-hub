"""
Production Waitress WSGI entrypoint for Venue HX8 Hub.
Prevents duplicate listeners, handles graceful shutdown, and logs startup cleanly.
"""

from __future__ import annotations

import atexit
import signal
import socket
import sys

from waitress import serve

from app import app, logger, poller, start_background_services
from config import APP_VERSION, HOST, PORT

_shutting_down = False


def _port_in_use(host: str, port: int) -> bool:
    probe = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((probe, port)) == 0


def _shutdown(*_args) -> None:
    global _shutting_down
    if _shutting_down:
        return
    _shutting_down = True
    logger.info("Shutting down Venue HX8 Hub gracefully...")
    poller.stop(join_timeout=5.0)


def main() -> int:
    if _port_in_use(HOST, PORT):
        msg = f"Port {PORT} on {HOST} is already in use — Venue HX8 Hub may already be running at http://{HOST}:{PORT}"
        print(msg, file=sys.stderr)
        logger.warning(msg)
        return 1

    start_background_services()
    atexit.register(_shutdown)
    signal.signal(signal.SIGTERM, lambda s, f: (_shutdown(), sys.exit(0)))
    signal.signal(signal.SIGINT, lambda s, f: (_shutdown(), sys.exit(0)))

    logger.info("Starting Waitress WSGI server at http://%s:%d (threads=8)", HOST, PORT)
    print(f"Venue HX8 Hub v{APP_VERSION} (Waitress) running at http://{HOST}:{PORT}")
    serve(app, host=HOST, port=PORT, threads=8, channel_timeout=60)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
