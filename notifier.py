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
    if winreg is not None and os.environ.get("VENUE_DISABLE_WINREG") != "1":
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


def channel_status(expo_tokens: Optional[List[str]] = None) -> Dict[str, Any]:
    """Boolean readiness per delivery channel — never exposes secret values."""
    hook = _read_secret("NOTIFY_WEBHOOK_URL")
    low_hook = hook.lower()
    hook_kind: Optional[str] = None
    if hook:
        if "ntfy" in low_hook:
            hook_kind = "ntfy"
        elif "discord.com/api/webhooks" in low_hook:
            hook_kind = "discord"
        else:
            hook_kind = "generic"
    return {
        "telegram": bool(_read_secret("TELEGRAM_BOT_TOKEN") and _read_secret("TELEGRAM_CHAT_ID")),
        "webhook": bool(hook),
        "webhook_kind": hook_kind,
        "expo_push": bool(expo_tokens and any(is_valid_expo_token(t) for t in expo_tokens)),
    }


def _ascii_header(text: str) -> str:
    """HTTP headers require latin-1; replace common Unicode punctuation so ntfy never throws UnicodeEncodeError."""
    cleaned = (
        str(text or "")
        .replace("\u2014", "-")
        .replace("\u2013", "-")
        .replace("\u2192", "->")
        .replace("\u20b9", "Rs.")
        .replace("\u2022", "-")
    )
    return cleaned.encode("latin-1", "replace").decode("latin-1").strip()


TEST_ALERT_TEMPLATES: Dict[str, Dict[str, str]] = {
    "test": {
        "label": "Basic Connectivity Test",
        "title": "Venue HX8 Hub - Test Alert",
        "body": "Proactive notifications are wired and working (0 extra car wakes).",
        "priority": "default",
    },
    "unlocked_away": {
        "label": "Security: Unlocked Away (Critical)",
        "title": "Venue Security Alert: Unlocked / Open",
        "body": "[TEST] Your car appears unlocked or open while parked. Bypasses quiet hours.",
        "priority": "critical",
    },
    "window_open": {
        "label": "Security: Window / Boot Open (Critical)",
        "title": "Venue Security Alert: Window open",
        "body": "[TEST] Parked car is not safe: Front Right window open. Bypasses quiet hours.",
        "priority": "critical",
    },
    "valet_geofence": {
        "label": "Valet Geofence Exit (Critical)",
        "title": "Valet geofence exit (650 m)",
        "body": "[TEST] Vehicle moved outside the 500 m valet boundary. Bypasses quiet hours.",
        "priority": "critical",
    },
    "low_12v": {
        "label": "12V Battery Low (Warning)",
        "title": "Venue 12V Battery Low (68%)",
        "body": "[TEST] 12V auxiliary battery dropped below your configured warning threshold.",
        "priority": "warning",
    },
    "tpms_low": {
        "label": "Tyre Pressure Low (Warning)",
        "title": "Venue Tyre Pressure Low",
        "body": "[TEST] TPMS warning reported on cached telemetry. Check cold pressures (33/32 PSI).",
        "priority": "warning",
    },
    "high_dust": {
        "label": "Cabin PM2.5 High (Warning)",
        "title": "Venue Cabin PM2.5 High (145)",
        "body": "[TEST] Cabin fine dust exceeded your configured PM2.5 threshold.",
        "priority": "warning",
    },
    "low_range": {
        "label": "Refuel Soon (Info)",
        "title": "Venue Refuel Soon",
        "body": "[TEST] Real range ~68 km (~1.5 days to reserve).",
        "priority": "info",
    },
    "draft_refuel": {
        "label": "Confirm Detected Fill-Up (Info)",
        "title": "Confirm Detected Fill-Up",
        "body": "[TEST] Fuel jumped 28% -> 88% at 4,210 km. Open Fuel Log to add Rs. & Liters.",
        "priority": "info",
    },
    "reminder": {
        "label": "Service / PUC Reminder (Warning)",
        "title": "Reminder: PUC Renewal",
        "body": "[TEST] Compliance — due in 7d (muted during quiet hours unless critical).",
        "priority": "warning",
    },
}


def get_alert_types() -> List[Dict[str, str]]:
    return [
        {"key": k, "label": v["label"], "priority": v["priority"]}
        for k, v in TEST_ALERT_TEMPLATES.items()
    ]


def build_test_alert(alert_type: str = "test") -> Optional[Dict[str, str]]:
    key = str(alert_type or "test").strip().lower()
    tpl = TEST_ALERT_TEMPLATES.get(key)
    if not tpl:
        return None
    return {"key": key, **tpl}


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
                    "Title": _ascii_header(title),
                    "Priority": "urgent" if priority == "critical" else ("high" if priority == "warning" else ("low" if priority == "low" else "default")),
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
                    "channelId": "security-critical" if priority == "critical" else "vehicle-alerts",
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
                    raw = json.loads(resp.read(65536).decode("utf-8") or "{}")
                    tickets = raw.get("data")
                    if isinstance(tickets, list) and tickets:
                        ok_tickets = [t for t in tickets if isinstance(t, dict) and t.get("status") == "ok"]
                        err_tickets = [t for t in tickets if isinstance(t, dict) and t.get("status") == "error"]
                        if ok_tickets:
                            sent_via.append("expo_push")
                        for et in err_tickets[:3]:
                            detail = (et.get("details") or {}).get("error") or et.get("message") or "ticket_error"
                            errors.append(f"expo_push: {detail}")
                    else:
                        sent_via.append("expo_push")
        except Exception as exc:
            errors.append(f"expo_push: {type(exc).__name__}")
            logger.warning("Expo Push delivery failed: %s", type(exc).__name__)

    return {"ok": bool(sent_via), "sent_via": sent_via, "errors": errors, "configured": is_configured(valid_expo)}


_WINDOW_LABELS = {
    "front_right": "Front Right window",
    "front_left": "Front Left window",
    "rear_left": "Rear Left window",
    "rear_right": "Rear Right window",
}
_DOOR_LABELS = {
    "front_right": "Front Right door",
    "front_left": "Front Left door",
    "rear_left": "Rear Left door",
    "rear_right": "Rear Right door",
}


def describe_security_issues(latest: Optional[Dict[str, Any]]) -> List[str]:
    """List every unsafe parked condition (unlocked, open doors, windows, hood, boot, sunroof, hazards)."""
    if not latest:
        return []
    issues: List[str] = []
    if latest.get("all_locked") is False:
        issues.append("Doors unlocked")
    doors = latest.get("doors") if isinstance(latest.get("doors"), dict) else {}
    named_doors = [
        f"{lbl} open"
        for k, lbl in _DOOR_LABELS.items()
        if isinstance(doors.get(k), dict) and doors[k].get("open") is True
    ]
    if named_doors:
        issues.extend(named_doors)
    elif latest.get("doors_ok") is False:
        issues.append("Door open")
    windows = latest.get("windows") if isinstance(latest.get("windows"), dict) else {}
    named_wins = [
        f"{lbl} open"
        for k, lbl in _WINDOW_LABELS.items()
        if isinstance(windows.get(k), dict) and (windows[k].get("open") is True or (windows[k].get("level") or 0) > 0)
    ]
    if named_wins:
        issues.extend(named_wins)
    elif latest.get("any_window_open"):
        issues.append("Window open")
    if latest.get("hood_open"):
        issues.append("Hood open")
    if latest.get("trunk_open"):
        issues.append("Boot open")
    if latest.get("sunroof_open"):
        issues.append("Sunroof open")
    lamps = latest.get("lamp_warnings") if isinstance(latest.get("lamp_warnings"), dict) else {}
    if lamps.get("hazard_alert") is True:
        issues.append("Hazard lights on")
    return issues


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
        high_dust_alert: int = 100,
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
            # 1. Instant critical security alert whenever car is parked/sleeping and NOT safe
            #    (unlocked, open door, ANY open window, hood, boot, sunroof, or hazard lights left on).
            #    Fires at Home too (no geofence suppression), bypasses quiet hours, re-fires immediately
            #    for any new unsafe condition, and re-arms the instant the car is secured again.
            is_parked_or_sleep = (
                latest.get("sleep_mode") == 1
                or str(latest.get("activity") or "").lower() in ("parked", "sleeping")
            ) and latest.get("driving_ready") is not True
            sec_issues = describe_security_issues(latest)
            if is_parked_or_sleep:
                if sec_issues:
                    sig = "|".join(sorted(sec_issues))
                    prev_sig = str(self._get_meta("notify:unlocked_away:sig", "") or "")
                    if sig != prev_sig:
                        self._set_meta("notify:unlocked_away", "")
                    summary = ", ".join(sec_issues[:2]) + (f" +{len(sec_issues) - 2}" if len(sec_issues) > 2 else "")
                    parking = (smart or {}).get("parking") or {}
                    where = f" at {parking['geofence']}" if parking.get("geofence") else ""
                    prev_sent_len = len(sent)
                    emit(
                        "unlocked_away", 3600,
                        f"Venue Security Alert: {summary}",
                        f"Car is not safe while parked{where}: {', '.join(sec_issues)} ({latest.get('vehicle_time') or 'latest'}).",
                        "critical",
                    )
                    if len(sent) > prev_sent_len:
                        self._set_meta("notify:unlocked_away:sig", sig)
                else:
                    # Confirmed parked & secured — re-arm so the next unsafe event notifies immediately
                    all_safe = (
                        latest.get("all_locked") is True
                        and latest.get("doors_ok") is not False
                        and not latest.get("any_window_open")
                        and not latest.get("trunk_open")
                        and not latest.get("hood_open")
                        and not latest.get("sunroof_open")
                    )
                    if all_safe:
                        self._set_meta("notify:unlocked_away", "")
                        self._set_meta("notify:unlocked_away:sig", "")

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

            # 2b. TPMS low warning
            if latest.get("tire_pressure_low"):
                emit(
                    "tpms_low", 6 * 3600,
                    "Venue Tyre Pressure Low",
                    "TPMS warning active on cached telemetry. Check cold pressures (33/32 PSI).",
                    "warning",
                )

            # 2c. Cabin fine dust / PM2.5 warning (uses configured high_dust_alert setting)
            dust = latest.get("fine_dust_pm")
            if dust is not None and high_dust_alert > 0 and float(dust) >= high_dust_alert:
                emit(
                    "high_dust", 4 * 3600,
                    f"Venue Cabin PM2.5 High ({dust})",
                    f"Cabin fine dust reached {dust} (threshold {high_dust_alert}).",
                    "warning",
                )

            # 2d. Critical fluid warnings
            if latest.get("brake_fluid_warning"):
                emit(
                    "brake_fluid", 6 * 3600,
                    "Venue Brake Fluid Warning",
                    "Brake fluid warning active on cached telemetry. Inspect before driving.",
                    "critical",
                )
            if latest.get("oil_level_warning"):
                emit(
                    "oil_level", 6 * 3600,
                    "Venue Engine Oil Warning",
                    "Engine oil level warning active on cached telemetry.",
                    "warning",
                )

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

        # 5. Expiring documents / odometer-linked reminders (bucketed windows so missed polls never skip alerts)
        for rem in reminders:
            if rem.get("completed") or rem.get("status") not in ("overdue", "due_soon"):
                continue
            rem_d = rem.get("remaining_days")
            rem_km = rem.get("remaining_km")
            hit_date = rem_d is not None and rem_d <= 30
            hit_km = rem_km is not None and rem_km <= 500
            if hit_date or hit_km:
                if rem["status"] == "overdue" or (rem_d is not None and rem_d < 0):
                    bucket = "overdue"
                elif rem_d is not None and rem_d <= 0:
                    bucket = "d0"
                elif rem_d is not None and rem_d <= 7:
                    bucket = "d7"
                elif rem_d is not None and rem_d <= 30:
                    bucket = "d30"
                else:
                    bucket = "km500"
                emit(
                    f"rem:{rem.get('source')}:{rem.get('title')}:{bucket}",
                    7 * 86400,
                    f"Reminder: {rem.get('title')}",
                    f"{rem.get('category')} — due in {rem_d}d" if rem_d is not None else f"{rem.get('category')} — {rem_km} km left",
                    "warning" if rem["status"] == "overdue" else "info",
                )

        return sent
