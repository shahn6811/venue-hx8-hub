"""
Adaptive cached-only background poller for Hyundai Venue HX8.

Polls Hyundai's cached server state faster while driving (to capture every
journey update without waking the car) and slows down when parked/sleeping.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import uuid
import math
import os
import threading
import time
from typing import Any, Dict, Optional

from bluelink_client import BluelinkClient
from telemetry_store import TelemetryStore, classify_activity, safe_poll_error, CLOUD_FAILURE, WAKE_UNKNOWN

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
        key = {"driving": "driving", "idle": "idle", "sleeping": "sleep"}.get(activity, "parked")
        base = max(15, int(settings.get(key + "_interval_s", 180)))
        return min(max(900, base), base * (2 ** min(self._error_streak, 4)))

    def _force_cooldown_remaining_s(self, cooldown_s: int, audit=None) -> int:
        audit = audit or self.store.wake_status(cooldown_s)
        rem = max(0, audit["remaining"] or 0)
        if self._last_force_mono > 0:
            elapsed = time.monotonic() - self._last_force_mono
            if elapsed < cooldown_s:
                rem = max(rem, math.ceil(cooldown_s - elapsed))
        last_force_str = self.store.get_runtime_meta("last_force_at")
        if last_force_str:
            try:
                from time_utils import parse_dt
                dt = parse_dt(str(last_force_str))
                if dt is not None:
                    elapsed_db = (datetime.now(IST) - dt).total_seconds()
                    if 0 <= elapsed_db < cooldown_s:
                        rem = max(rem, math.ceil(cooldown_s - elapsed_db))
            except Exception as exc:
                logger.warning("Failed parsing last_force_at cooldown meta: %s", type(exc).__name__)
        return rem

    def poll_once(self, force: bool = False, refresh_maintenance: bool = False, scheduled: bool = False) -> Dict[str, Any]:
        if any(type(v) is not bool for v in (force, scheduled, refresh_maintenance)) or (scheduled and force):
            return {"ok": False, "error": "Invalid poll mode. Scheduled polls must use cached status."}
        started = time.monotonic()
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

        owner = uuid.uuid4().hex
        leased = False
        try:
            leased = self.store.poll_lease(owner)
            if not leased:
                return {"ok": False, "error": "Another sync is in progress."}
            if force:
                if not self.store.reserve_wake(cooldown, owner):
                    return {"ok": False, "error": "Wake reservation unavailable.",
                            "cooldown_remaining_s": self._force_cooldown_remaining_s(cooldown) or cooldown}
                # Keep the reservation even on a timeout or an ambiguous acknowledgement.
                self._last_force_mono = time.monotonic()
            self._state = "polling_force" if force else "polling"
            res = self.client.fetch_telemetry(force=force, refresh_maintenance=refresh_maintenance)
            if force:
                self.store.finish_wake(owner, "acknowledged" if res.get("gps_diag", {}).get("async_ack") else "status_received")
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
            if scheduled:
                self.store.set_runtime_meta("last_scheduled_sync", datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"))
            if force:
                self._last_force_mono = time.monotonic()
                self.store.set_runtime_meta("last_force_at", datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"))

            # Safe daily SQLite backup rotation
            if not os.environ.get("VERCEL"):
                self.store.maybe_rotate_daily_backup(keep_days=30)
            self._last_heartbeat = datetime.now(IST)

            # Check official /tripinfo once per 12h so we detect if Hyundai enables it.
            now_ist = datetime.now(IST)
            tripinfo_due = not os.environ.get("VERCEL") and (time.monotonic() - self._last_tripinfo_check) > 12 * 3600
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
            if self._alert_callback is not None and os.environ.get("VERCEL") and time.monotonic() - started >= 38:
                logger.warning("Alert evaluation skipped due to cloud runtime budget")
            elif self._alert_callback is not None:
                try:
                    self._alert_callback()
                except Exception as exc:
                    logger.warning("Proactive alert evaluation failed: %s", type(exc).__name__)
            return self._last_result
        except Exception as exc:
            self._error_streak += 1
            # Provider exceptions may include personal data or request URLs.
            logger.warning("Poll failed (%s)", type(exc).__name__)
            self._last_error = WAKE_UNKNOWN if force else CLOUD_FAILURE
            try:
                self.store.set_runtime_meta("last_error", self._last_error)
            except Exception:
                logger.warning("Could not persist poll failure")
            self._last_result = {"ok": False, "error": self._last_error}
            return self._last_result
        finally:
            try:
                self._state = "idle"
                if leased:
                    self.store.poll_lease(owner, release=True)
            except Exception as exc:
                logger.warning("Poll lease expires automatically (%s)", type(exc).__name__)
            finally:
                self._poll_lock.release()

    def get_status(self) -> Dict[str, Any]:
        settings = self.store.get_settings()
        cooldown = int(settings["force_cooldown_s"])
        audit = self.store.wake_status(cooldown)
        force_cd = self._force_cooldown_remaining_s(cooldown, audit)
        cloud = bool(os.environ.get("VERCEL"))
        running = bool(self._thread and self._thread.is_alive())
        scheduler = "cloud" if cloud else "adaptive" if running else "manual"
        next_in = None
        if scheduler == "adaptive" and self._next_poll_at and settings.get("auto_poll_enabled"):
            next_in = max(0, int(round((self._next_poll_at - datetime.now(IST)).total_seconds())))
        last_err = self._last_error
        if cloud or (not last_err and self._last_heartbeat is None):
            last_err = safe_poll_error(self.store.get_runtime_meta("last_error", ""))
        return {
            "wake_attempts_24h": audit["today"],
            "wake_attempts_total": audit["total"],
            "last_attempt": audit["last_attempt"],
            "scheduler": scheduler,
            "scheduled_at": self.store.get_runtime_meta("last_scheduled_sync"),
            "state": "idle" if self._state == "starting" and not running else self._state,
            "activity": self._last_activity,
            "auto_poll_enabled": bool(settings.get("auto_poll_enabled")),
            "interval_s": self._next_interval_s(self._last_activity, settings) if scheduler == "adaptive" else None,
            "next_poll_in_s": next_in,
            "force_cooldown_remaining_s": force_cd,
            "error_streak": self._error_streak,
            "last_error": last_err,
            "last_heartbeat": self.store.get_runtime_meta("last_poll_at"),
            "last_result": self._last_result,
        }

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._run_cycles()
            except Exception as exc:
                logger.warning("Automatic sync interrupted (%s)", type(exc).__name__)
                self._stop_event.wait(30)

    def _run_cycles(self) -> None:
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
