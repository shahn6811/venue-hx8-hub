"""
Proactive Car Companion Notifier (zero extra pip deps, zero extra car wakes).

Supports:
- NOTIFY_WEBHOOK_URL (ntfy.sh topic URL, Discord webhook, or generic JSON webhook)
- TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID

Secrets are read solely from environment variables or Windows User registry
(HKCU\\Environment) — never stored in SQLite or logged.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import os
import re
from typing import Any, Callable, Dict, List, Optional
import urllib.parse
import urllib.request

try:
    import winreg  # type: ignore[import-not-found]
except ImportError:
    winreg = None

from time_utils import IST
logger = logging.getLogger("venue_hub")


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


_EXPO_TOKEN_RE = re.compile(r"^Expo(?:nent)?PushToken\[[A-Za-z0-9_-]{10,128}\]$")


def is_valid_expo_token(token: str) -> bool:
    return bool(isinstance(token, str) and _EXPO_TOKEN_RE.fullmatch(token.strip()))


def is_configured(expo_tokens: Optional[List[str]] = None) -> bool:
    return bool(
        _read_secret("NOTIFY_WEBHOOK_URL")
        or (_read_secret("TELEGRAM_BOT_TOKEN") and _read_secret("TELEGRAM_CHAT_ID"))
        or (expo_tokens and any(is_valid_expo_token(t) for t in expo_tokens))
    )


def _in_quiet_hours(now: datetime, start_h: int = 22, end_h: int = 7) -> bool:
    h = now.hour
    if start_h > end_h:
        return h >= start_h or h < end_h
    return start_h <= h < end_h


def send_notification(
    title: str,
    body: str,
    priority: str = "default",
    *,
    expo_tokens: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Dispatch notification via Telegram Bot API, Webhook (ntfy / Discord / JSON), and/or Expo Push."""
    sent_via: List[str] = []
    errors: List[str] = []

    tg_token = _read_secret("TELEGRAM_BOT_TOKEN")
    tg_chat = _read_secret("TELEGRAM_CHAT_ID")
    if tg_token and tg_chat:
        try:
            url = f"https://api.telegram.org/bot{tg_token}/sendMessage"
            payload = urllib.parse.urlencode({
                "chat_id": tg_chat,
                "text": f"{title}\n{body}",
                "disable_notification": "true" if priority == "low" else "false",
            }).encode("utf-8")
            req = urllib.request.Request(url, data=payload, method="POST")
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                if 200 <= resp.status < 300:
                    sent_via.append("telegram")
        except Exception as exc:
            errors.append(f"telegram: {type(exc).__name__}")
            logger.warning("Telegram alert delivery failed: %s", type(exc).__name__)

    hook = _read_secret("NOTIFY_WEBHOOK_URL")
    if hook:
        try:
            low_hook = hook.lower()
            if "ntfy" in low_hook:
                headers = {
                    "Title": title,
                    "Priority": "urgent" if priority == "critical" else ("high" if priority == "warning" else "default"),
                }
                req = urllib.request.Request(hook, data=body.encode("utf-8"), headers=headers, method="POST")
            elif "discord.com/api/webhooks" in low_hook:
                data = json.dumps({"content": f"**{title}**\n{body}"}).encode("utf-8")
                req = urllib.request.Request(hook, data=data, headers={"Content-Type": "application/json"}, method="POST")
            else:
                data = json.dumps({"title": title, "body": body, "priority": priority, "source": "venue_hx8_hub"}).encode("utf-8")
                req = urllib.request.Request(hook, data=data, headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                if 200 <= resp.status < 300:
                    sent_via.append("webhook")
        except Exception as exc:
            errors.append(f"webhook: {type(exc).__name__}")
            logger.warning("Webhook alert delivery failed: %s", type(exc).__name__)

    valid_expo = [t.strip() for t in (expo_tokens or []) if is_valid_expo_token(t)]
    if valid_expo:
        try:
            messages = [
                {
                    "to": tok,
                    "title": title,
                    "body": body,
                    "sound": None if priority == "low" else "default",
                    "priority": "high" if priority in ("critical", "warning") else "default",
                }
                for tok in valid_expo[:10]
            ]
            req = urllib.request.Request(
                "https://exp.host/--/api/v2/push/send",
                data=json.dumps(messages).encode("utf-8"),
                headers={"Content-Type": "application/json", "Accept": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                if 200 <= resp.status < 300:
                    sent_via.append("expo_push")
        except Exception as exc:
            errors.append(f"expo_push: {type(exc).__name__}")
            logger.warning("Expo Push delivery failed: %s", type(exc).__name__)

    return {"ok": bool(sent_via), "sent_via": sent_via, "errors": errors, "configured": is_configured(valid_expo)}


class CarAlertEvaluator:
    """Evaluates proactive car companion rules off cached telemetry (0 extra car wakes)."""

    def __init__(self, get_meta: Callable[[str, Any], Any], set_meta: Callable[[str, Any], None]) -> None:
        self._get_meta = get_meta
        self._set_meta = set_meta

    def _should_fire(self, key: str, cooldown_s: int, now: datetime) -> bool:
        prev_iso = self._get_meta(f"notify:{key}", None)
        if prev_iso:
            try:
                prev_dt = datetime.fromisoformat(str(prev_iso))
                if (now - prev_dt).total_seconds() < cooldown_s:
                    return False
            except ValueError:
                pass
        return True

    def _mark_fired(self, key: str, now: datetime) -> None:
        self._set_meta(f"notify:{key}", now.isoformat())

    def evaluate(
        self,
        latest: Optional[Dict[str, Any]],
        smart: Optional[Dict[str, Any]],
        draft_refuels: List[Dict[str, Any]],
        reminders: List[Dict[str, Any]],
        low_12v_pct: int = 75,
        quiet_hours: bool = True,
        now: Optional[datetime] = None,
        expo_tokens: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        if not is_configured(expo_tokens):
            return []
        cur_now = now or datetime.now(IST)
        quiet = quiet_hours and _in_quiet_hours(cur_now)
        sent: List[Dict[str, Any]] = []

        def emit(key: str, cooldown_s: int, title: str, body: str, priority: str) -> None:
            if priority != "critical" and quiet:
                return
            if not self._should_fire(key, cooldown_s, cur_now):
                return
            res = send_notification(title, body, priority=priority, expo_tokens=expo_tokens)
            if res["ok"]:
                self._mark_fired(key, cur_now)
                sent.append({"key": key, "title": title, "priority": priority})

        if latest:
            # 1. Unlocked / open while sleeping away from saved geofences
            parking = (smart or {}).get("parking") or {}
            away = bool(parking.get("away_from_saved"))
            insecure = (
                latest.get("all_locked") is False
                or latest.get("doors_ok") is False
                or bool(latest.get("trunk_open"))
                or bool(latest.get("hood_open"))
                or bool(latest.get("sunroof_open"))
            )
            if latest.get("sleep_mode") == 1 and insecure and (away or not parking.get("geofence")):
                emit(
                    "unlocked_away", 3600,
                    "Venue Security Alert: Unlocked / Open",
                    f"Your car appears unlocked or open while parked ({latest.get('vehicle_time')}).",
                    "critical",
                )

            # 2. 12V battery drop (re-arms once battery recovers > threshold + 5%)
            batt = latest.get("battery_12v_pct")
            if batt is not None:
                if batt <= low_12v_pct:
                    emit(
                        "low_12v", 6 * 3600,
                        f"Venue 12V Battery Low ({batt}%)",
                        f"12V battery dropped below {low_12v_pct}% threshold.",
                        "warning",
                    )
                elif batt > low_12v_pct + 5:
                    self._set_meta("notify:low_12v", "")

        # 3. Refuel predicted within <= 2 days or <= 80 km real range
        rc = (smart or {}).get("range_comparison") or {}
        d_left = rc.get("days_to_refuel")
        real_dte = rc.get("real_world_dte_km")
        if (d_left is not None and d_left <= 2.0) or (real_dte is not None and real_dte <= 80):
            emit(
                "low_range", 24 * 3600,
                "Venue Refuel Soon",
                f"Real range ~{real_dte or '?'} km (~{d_left or '?'} days to reserve).",
                "info",
            )

        # 4. Auto-detected refuel drafts awaiting 1-tap confirmation
        for dr in draft_refuels[:1]:
            emit(
                f"draft_refuel:{dr['id']}", 7 * 86400,
                "Confirm Detected Fill-Up",
                f"Fuel jumped {dr.get('fuel_before_pct')}% → {dr.get('fuel_after_pct')}% at {dr.get('odometer_km')} km. Tap to add ₹ & Liters.",
                "info",
            )

        # 5. Expiring documents / odometer-linked reminders (30d/7d/0d or 500km/0km)
        for rem in reminders:
            if rem.get("completed") or rem.get("status") not in ("overdue", "due_soon"):
                continue
            rem_d = rem.get("remaining_days")
            rem_km = rem.get("remaining_km")
            hit_date = rem_d is not None and rem_d in (30, 7, 0) or (rem_d is not None and rem_d < 0)
            hit_km = rem_km is not None and rem_km <= 500
            if hit_date or hit_km:
                bucket = "overdue" if rem["status"] == "overdue" else (f"d{rem_d}" if rem_d is not None else "km500")
                emit(
                    f"rem:{rem.get('source')}:{rem.get('title')}:{bucket}",
                    7 * 86400,
                    f"Reminder: {rem.get('title')}",
                    f"{rem.get('category')} — due in {rem_d}d" if rem_d is not None else f"{rem.get('category')} — {rem_km} km left",
                    "warning" if rem["status"] == "overdue" else "info",
                )

        return sent
