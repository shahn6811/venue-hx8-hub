"""
Structured rotating file logger with automatic secret/VIN redaction.
Never logs credentials, access/refresh tokens, PINs, or VIN numbers.
"""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re

try:
    import winreg  # type: ignore[import-not-found]
except ImportError:
    winreg = None

_SECRET_ENV_NAMES = (
    "BLUELINK_PASSWORD",
    "BLUELINK_PIN",
    "BLUELINK_USERNAME",
    "VENUE_API_TOKEN",
    "VENUE_PASSCODE",
    "FLASK_SECRET_KEY",
    "TURSO_AUTH_TOKEN",
    "TELEGRAM_BOT_TOKEN",
    "NOTIFY_WEBHOOK_URL",
    "FASTAG_WEBHOOK_KEY",
)
_REDACT_PATTERNS = [
    re.compile(r"\b[A-HJ-NPR-Z0-9]{17}\b"),
    re.compile(r"((?:password|passwd|token|access_token|refresh_token|authorization|bearer|cookie|pin|x-fastag-key|fastag_key|api_key|passcode|secret)\s*[:=]\s*['\"]?)([^'\",\s}]+)", re.IGNORECASE),
]


def _read_secret(name: str) -> str:
    if winreg is not None:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as key:
                val, _ = winreg.QueryValueEx(key, name)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        except OSError:
            pass
    return os.environ.get(name, "").strip()


class _SecretRedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        for name in _SECRET_ENV_NAMES:
            secret = _read_secret(name)
            if secret and len(secret) >= 4 and secret in msg:
                msg = msg.replace(secret, "[REDACTED]")
        msg = _REDACT_PATTERNS[1].sub(r"\1[REDACTED]", msg)
        msg = _REDACT_PATTERNS[0].sub(
            lambda m: "[VIN-REDACTED]" if (any(c.isalpha() for c in m.group(0)) and any(c.isdigit() for c in m.group(0))) else m.group(0),
            msg,
        )
        record.msg = msg
        record.args = ()
        return True


def setup_logger(logs_dir: Path, name: str = "venue_hub") -> logging.Logger:
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger

    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s | %(levelname)-7s | %(name)s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    redactor = _SecretRedactionFilter()

    if os.environ.get("VERCEL"):
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        sh.addFilter(redactor)
        logger.addHandler(sh)
    else:
        try:
            logs_dir.mkdir(parents=True, exist_ok=True)
            fh: logging.Handler = RotatingFileHandler(logs_dir / "app.log", maxBytes=2 * 1024 * 1024, backupCount=5, encoding="utf-8")
        except OSError:
            fh = logging.StreamHandler()
        fh.setFormatter(fmt)
        fh.addFilter(redactor)
        logger.addHandler(fh)
    logger.propagate = False
    return logger
