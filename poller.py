"""
Adaptive cached-only background poller for Hyundai Venue HX8.

Polls Hyundai's cached server state faster while driving (to capture every
journey update without waking the car) and slows down when parked/sleeping.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import threading
import time
from typing import Any, Dict, Optional

from bluelink_client import BluelinkClient
from telemetry_store import TelemetryStore, classify_activity

from time_utils import IST

logger = logging.getLogger("venue_hub")


class AdaptivePoller:
    def __init__(self, client: BluelinkClient, store: TelemetryStore) -> None:
        self.client = client
        self.store = store
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._poll_lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None

        self._state = "starting"
        self._last_activity = "unknown"
        self._next_poll_at: Optional[datetime] = None
        self._error_streak = 0
        self._last_error = ""
        self._last_result: Optional[Dict[str, Any]] = None
        self._last_force_mono = 0.0
        self._last_tripinfo_check = 0.0
        self._post_drive_settle_pending = False
        self._last_heartbeat: Optional[datetime] = None
        self._alert_callback = None

    def set_alert_callback(self, cb) -> None:
        self._alert_callback = cb

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="venue-adaptive-poller", daemon=True)
        self._thread.start()

    def stop(self, join_timeout: float = 0.0) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if join_timeout > 0 and self._thread and self._thread.is_alive():
            self._thread.join(timeout=join_timeout)

    def reset_runtime_state(self) -> None:
        self._last_activity = "unknown"
        self._post_drive_settle_pending = False
        self._error_streak = 0
        self._last_error = ""
        self._last_result = None
        self._next_poll_at = None

    def trigger_wake(self) -> None:
        self._wake_event.set()

    def _next_interval_s(self, activity: str, settings: Dict[str, Any]) -> int:
        if activity in ("driving", "idle"):
            base = int(settings["driving_interval_s"])
        elif activity == "sleeping":
            base = int(settings["sleep_interval_s"])
        else:
            base = int(settings["idle_interval_s"])
        if self._error_streak > 0:
            return min(900, base * (2 ** min(self._error_streak, 4)))
        return max(15, base)

    def _force_cooldown_remaining_s(self, cooldown_s: int) -> int:
        rem = 0
        if self._last_force_mono > 0:
            elapsed = time.monotonic() - self._last_force_mono
            if elapsed < cooldown_s:
                rem = max(rem, int(round(cooldown_s - elapsed)))
        last_force_str = self.store.get_runtime_meta("last_force_at")
        if last_force_str:
            try:
                from time_utils import parse_dt
                dt = parse_dt(str(last_force_str))
                if dt is not None:
                    elapsed_db = (datetime.now(IST) - dt).total_seconds()
                    if 0 <= elapsed_db < cooldown_s:
                        rem = max(rem, int(round(cooldown_s - elapsed_db)))
            except Exception as exc:
                logger.warning("Failed parsing last_force_at cooldown meta: %s", type(exc).__name__)
        return rem

    def poll_once(self, force: bool = False, refresh_maintenance: bool = False, scheduled: bool = False) -> Dict[str, Any]:
        if type(force) is not bool or type(scheduled) is not bool or (scheduled and force):
            return {"ok": False, "error": "Invalid poll mode. Scheduled polls must use cached status."}
        settings = self.store.get_settings()
        if scheduled and not force and not settings.get("auto_poll_enabled", True):
            return {
                "ok": True,
                "skipped": True,
                "mode": "cached",
                "reason": "Auto-poll is paused in settings.",
            }
        if force:
            cooldown = int(settings["force_cooldown_s"])
            remaining = self._force_cooldown_remaining_s(cooldown)
            if remaining > 0:
                return {
                    "ok": False,
                    "error": f"Force refresh cooldown active ({remaining}s left) to protect 12V battery.",
                    "cooldown_remaining_s": remaining,
                }

        if not self._poll_lock.acquire(blocking=False):
            return {"ok": False, "error": "A poll is already in progress. Try again in a few seconds."}

        try:
            if force:
                if not self.store.reserve_wake(cooldown):
                    return {"ok": False, "error": "Wake reservation unavailable.",
                            "cooldown_remaining_s": self._force_cooldown_remaining_s(cooldown) or cooldown}
                # Keep the reservation even on a timeout or an ambiguous acknowledgement.
                self._last_force_mono = time.monotonic()
            self._state = "polling_force" if force else "polling"
            res = self.client.fetch_telemetry(force=force, refresh_maintenance=refresh_maintenance)
            if res.get("vehicle_meta"):
                self.store.set_runtime_meta("vehicle_meta", res["vehicle_meta"])
            recorded = self.store.record_snapshot(res["snapshot"], maintenance=res.get("maintenance"))
            prev_act = self._last_activity
            self._last_activity = recorded["activity"]
            # If vehicle just transitioned from driving/idle -> parked/sleeping,
            # trigger a follow-up cached poll ~90s later to capture the fresh parking GPS pin!
            if prev_act in ("driving", "idle") and self._last_activity in ("parked", "sleeping"):
                self._post_drive_settle_pending = True
            self._error_streak = 0
            self._last_error = ""
            self.store.set_runtime_meta("last_error", "")
            if force:
                self._last_force_mono = time.monotonic()
                self.store.set_runtime_meta("last_force_at", datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"))

            # Safe daily SQLite backup rotation
            self.store.maybe_rotate_daily_backup(keep_days=30)
            self._last_heartbeat = datetime.now(IST)

           # Check official /tripinfo once per 12h so we detect if Hyundai enables it.
            now_ist = datetime.now(IST)
            tripinfo_due = (time.monotonic() - self._last_tripinfo_check) > 12 * 3600
            if tripinfo_due:
                last_ti_str = self.store.get_runtime_meta("last_tripinfo_check_at")
                if last_ti_str:
                    try:
                        from time_utils import parse_dt
                        last_ti_dt = parse_dt(str(last_ti_str))
                        if last_ti_dt is not None and (now_ist - last_ti_dt).total_seconds() < 12 * 3600:
                            tripinfo_due = False
                            self._last_tripinfo_check = time.monotonic()
                    except Exception as exc:
                        logger.warning("Failed parsing last_tripinfo_check_at meta: %s", type(exc).__name__)
            if tripinfo_due:
                self._last_tripinfo_check = time.monotonic()
                self.store.set_runtime_meta("last_tripinfo_check_at", now_ist.strftime("%Y-%m-%d %H:%M:%S"))
                try:
                    tinfo = self.client.fetch_official_trips()
                    self.store.set_runtime_meta("tripinfo_available", bool(tinfo.get("available")))
                except Exception as exc:
                    logger.warning("Official /tripinfo probe failed: %s", type(exc).__name__)

            self._last_result = {
                "ok": True,
                "mode": "force" if force else "cached",
                **recorded,
            }
            if res.get("gps_diag"):
                self._last_result["gps_diag"] = res["gps_diag"]
            if self._alert_callback is not None:
                try:
                    self._alert_callback()
                except Exception as exc:
                    logger.warning("Proactive alert evaluation failed: %s", type(exc).__name__)
            return self._last_result
        except Exception as exc:
            self._error_streak += 1
            raw_msg = str(exc)
            low = raw_msg.lower()
            if any(k in low for k in ("connection aborted", "connectionreseterror", "remotedisconnected", "timed out", "max retries")):
                self._last_error = "Cloud connection dropped briefly — showing cached data and retrying automatically."
            else:
                self._last_error = raw_msg
            self.store.set_runtime_meta("last_error", self._last_error)
            self._last_result = {"ok": False, "error": self._last_error}
            if force and any(k in low for k in ("not auto-retrying", "incomplete response", "connection dropped")):
                self._last_force_mono = time.monotonic()
                self.store.set_runtime_meta("last_force_at", datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"))
            return self._last_result
        finally:
            self._state = "idle"
            interval = self._next_interval_s(self._last_activity, self.store.get_settings())
            self._next_poll_at = datetime.now(IST) + timedelta(seconds=interval)
            self._poll_lock.release()

    def get_status(self) -> Dict[str, Any]:
        settings = self.store.get_settings()
        cooldown = int(settings["force_cooldown_s"])
        force_cd = self._force_cooldown_remaining_s(cooldown)
        next_in = None
        if self._next_poll_at and settings.get("auto_poll_enabled"):
            next_in = max(0, int(round((self._next_poll_at - datetime.now(IST)).total_seconds())))
        last_err = self._last_error
        if not last_err and self._last_heartbeat is None:
            last_err = str(self.store.get_runtime_meta("last_error", "") or "")
        return {
            "state": self._state,
            "activity": self._last_activity,
            "auto_poll_enabled": bool(settings.get("auto_poll_enabled")),
            "interval_s": self._next_interval_s(self._last_activity, settings),
            "next_poll_in_s": next_in,
            "force_cooldown_remaining_s": force_cd,
            "error_streak": self._error_streak,
            "last_error": last_err,
            "last_heartbeat": self._last_heartbeat.strftime("%Y-%m-%d %H:%M:%S") if self._last_heartbeat else self.store.get_runtime_meta("last_poll_at"),
            "last_result": self._last_result,
        }

    def _run_loop(self) -> None:
        initial_settings = self.store.get_settings()
        if initial_settings.get("auto_poll_enabled"):
            self.poll_once(force=False, refresh_maintenance=True)
        else:
            self._state = "paused"
        while not self._stop_event.is_set():
            settings = self.store.get_settings()
            if not settings.get("auto_poll_enabled"):
                self._state = "paused"
                self._next_poll_at = None
                self._wake_event.wait(timeout=30)
                self._wake_event.clear()
                continue
            if self._post_drive_settle_pending:
                interval = 90
                self._post_drive_settle_pending = False
            else:
                interval = self._next_interval_s(self._last_activity, settings)
            self._next_poll_at = datetime.now(IST) + timedelta(seconds=interval)
            self._wake_event.wait(timeout=interval)
            self._wake_event.clear()
            if self._stop_event.is_set():
                break
            settings = self.store.get_settings()
            if settings.get("auto_poll_enabled"):
                self.poll_once(force=False)
