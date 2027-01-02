"""
SQLite storage, automatic journey detection, refuel tracking, smart alerts,
maintenance reminders, and export helpers for Hyundai Venue HX8 (CCS2).
"""

from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
import io
import json
import math
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid
from typing import Any, Dict, List, Optional
import xml.sax.saxutils as saxutils

from config import (
    DAILY_LOCATE_BUDGET,
    DAILY_WAKE_BUDGET,
    DEFAULT_SETTINGS,
    LEGACY_DESKTOP_JSON_FILE,
    LEGACY_JSONL_FILE,
    LOCATE_COOLDOWN_S,
    MIN_WAKE_12V_PCT,
    STALE_12V_MAX_HOURS,
)
from db_manager import connect_sqlite, get_db_lock
from scripts.recovery import digest_json

from time_utils import FMT, IST, now_ist_str as _now_ist_str, parse_dt as _parse_dt
from trip_rules import check_revision, expire_active, TripConflict

_SNAP_BASE_COLS = (
    "id, vehicle_time, fetched_at, source, odometer_km, fuel_pct, low_fuel_warning, "
    "range_km, avg_drive_kml, avg_refuel_kml, avg_accum_kml, green_avg_kml, "
    "battery_12v_pct, battery_warning_level, battery_pre_warning, power_state_alert, "
    "autocut_power_mode, fob_low_battery, sleep_mode, ignition1, accessory, "
    "driving_ready, parking_position, driving_mode, wheel_speed_kmh, "
    "oil_level_warning, brake_fluid_warning, washer_fluid_low, tire_pressure_low, "
    "doors_ok, all_locked, any_window_open, sunroof_open, trunk_open, hood_open, "
    "hvac_temp_c, hvac_blower, fine_dust_pm, fine_dust_level, air_cleaning, "
    "remote_available, ota_status, ccu_version, doors_json, windows_json, tires_json, "
    "lamps_json, lat, lon, alt_m, heading_deg, gps_speed_kmh, location_time"
)


def _extract_climate_extras(raw_veh_json: Optional[str]) -> Dict[str, Optional[bool]]:
    """Read-only defrost / AC state from latest raw_vehicle_json (None when unreported)."""
    out: Dict[str, Optional[bool]] = {"front_defrost": None, "rear_defrost": None, "ac_on": None}
    if not raw_veh_json:
        return out
    try:
        raw = json.loads(raw_veh_json)
    except (TypeError, ValueError):
        return out
    if not isinstance(raw, dict):
        return out

    def _pick(*paths):
        for path in paths:
            cur: Any = raw
            for k in path:
                if not isinstance(cur, dict) or k not in cur:
                    cur = None
                    break
                cur = cur[k]
            if cur in (0, 1, True, False):
                return bool(cur)
        return None

    out["front_defrost"] = _pick(
        ("defrost",),
        ("Cabin", "HVAC", "Defrost", "Front", "State"),
        ("Cabin", "HVAC", "FrontDefrost", "State"),
        ("Cabin", "HVAC", "Row1", "Driver", "Defrost"),
        ("Body", "Windshield", "Front", "Defog", "State"),
    )
    out["rear_defrost"] = _pick(
        ("sideBackWindowHeat",),
        ("Cabin", "HVAC", "Defrost", "Rear", "State"),
        ("Cabin", "HVAC", "RearDefrost", "State"),
        ("Cabin", "HVAC", "Vent", "RearDefog"),
        ("Body", "Windshield", "Rear", "Defog", "State"),
    )
    out["ac_on"] = _pick(
        ("airCtrlOn",),
        ("Cabin", "HVAC", "Row1", "Driver", "AirControl", "State"),
        ("Cabin", "HVAC", "Row1", "Driver", "AC", "State"),
    )
    return out


def _csv_safe(val: Any) -> Any:
    if isinstance(val, str) and val and val[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + val
    return val


def _sanitize_csv_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [{k: _csv_safe(v) for k, v in r.items()} for r in rows]



def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


CLOUD_FAILURE = "Cloud sync failed. Showing saved readings."
WAKE_UNKNOWN = "Wake outcome unknown. Wait for cooldown and check saved status."


def safe_poll_error(value):
    # Older databases can contain raw provider errors.
    if not value:
        return ""
    return value if value in (CLOUD_FAILURE, WAKE_UNKNOWN, "Transient upstream error") else CLOUD_FAILURE


def classify_activity(row: Dict[str, Any]) -> str:
    """Return 'driving' | 'idle' | 'parked' | 'sleeping'."""
    speed = row.get("wheel_speed_kmh")
    if speed is not None and speed > 0.5:
        return "driving"
    if row.get("parking_position") == 0 and (row.get("ignition1") == 1 or row.get("driving_ready")):
        return "driving"
    if row.get("ignition1") == 1 or row.get("driving_ready"):
        return "idle"
    if row.get("sleep_mode") == 1:
        return "sleeping"
    return "parked"


def same_parking_session(before, after):
    """Reject gaps over 12 hours, movement and contradictory driving signals."""
    for row in (before, after):
        if row.get("activity") in ("driving", "idle") or classify_activity(row) in ("driving", "idle"):
            return False
        if row.get("activity") not in ("parked", "sleeping") and row.get("sleep_mode") != 1:
            return False
    start, end = (_parse_dt(r.get("vehicle_time")) for r in (before, after))
    if not start or not end or not 0 <= (end - start).total_seconds() <= 43200:
        return False
    a, b = before.get("odometer_km"), after.get("odometer_km")
    return a is not None and b is not None and abs(float(b) - float(a)) <= 0.5


class _JourneyWrites:
    """Collect publication statements until the entire generation is ready."""
    def __init__(self):
        self.statements = []

    def execute(self, sql, args=()):
        self.statements.append((sql, args))

    def publish(self, conn):
        if hasattr(conn, "execute_batch"):
            conn.execute_batch(self.statements)
        else:
            # A standalone rebuild may not yet have started a SQLite transaction.
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            for sql, args in self.statements:
                conn.execute(sql, args)


def matching_fill(conn, stamp, odo, vehicle_id):
    if odo is None:
        return False
    return conn.execute("""SELECT 1 FROM refuel_events WHERE COALESCE(vehicle_id,1)=?
        AND deleted_at IS NULL AND COALESCE(status,'confirmed')='confirmed'
        AND ABS(odometer_km-?) < 0.5 AND ABS(strftime('%s',event_time)-strftime('%s',?)) <= 600
        LIMIT 1""", (vehicle_id, odo, stamp)).fetchone() is not None


class TelemetryStore:
    def __init__(self, db_path: Path, json_mirror_path: Optional[Path] = None, *, recovery=False) -> None:
        self.db_path = db_path
        self.json_mirror_path = json_mirror_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = get_db_lock(self.db_path)
        self._init_db()
        if recovery:
            return
        from db_manager import is_turso_enabled
        skip_boot_rebuild = False
        if is_turso_enabled():
            with self._lock, self._connect() as _bc:
                pending = self._get_meta(_bc, "pending_derivation")
                if pending:
                    self._finish_derivation(_bc, pending)
                skip_boot_rebuild = bool(self._get_meta(_bc, "turso_boot_done", False))
                if not skip_boot_rebuild:
                    self._set_meta(_bc, "turso_boot_done", True)
        if not skip_boot_rebuild:
            self._import_legacy_real_logs()
            with self._lock:
                self._rebuild_journeys_locked()
                self._detect_refuels_locked()
            if not is_turso_enabled():
                self._sync_json_mirror()

    def _connect(self) -> sqlite3.Connection:
        return connect_sqlite(self.db_path, timeout=20.0)

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS wake_attempts (
                    id TEXT PRIMARY KEY,
                    reserved_at TEXT NOT NULL,
                    protected_until TEXT NOT NULL,
                    outcome TEXT NOT NULL DEFAULT 'uncertain'
                );
                CREATE INDEX IF NOT EXISTS wake_attempt_time ON wake_attempts(reserved_at);
                CREATE TABLE IF NOT EXISTS locate_attempts (
                    id TEXT PRIMARY KEY,
                    reserved_at TEXT NOT NULL,
                    protected_until TEXT NOT NULL,
                    outcome TEXT NOT NULL DEFAULT 'uncertain',
                    http_status INTEGER,
                    res_code TEXT,
                    tz_detected TEXT
                );
                CREATE INDEX IF NOT EXISTS locate_attempt_time ON locate_attempts(reserved_at);
                CREATE TABLE IF NOT EXISTS telemetry_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    vehicle_time TEXT NOT NULL UNIQUE,
                    fetched_at TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'cached',
                    odometer_km REAL,
                    fuel_pct INTEGER,
                    low_fuel_warning INTEGER DEFAULT 0,
                    range_km INTEGER,
                    avg_drive_kml REAL,
                    avg_refuel_kml REAL,
                    avg_accum_kml REAL,
                    green_avg_kml REAL,
                    battery_12v_pct INTEGER,
                    battery_warning_level INTEGER,
                    battery_pre_warning INTEGER DEFAULT 0,
                    power_state_alert INTEGER DEFAULT 0,
                    autocut_power_mode INTEGER,
                    fob_low_battery INTEGER DEFAULT 0,
                    sleep_mode INTEGER DEFAULT 0,
                    ignition1 INTEGER,
                    accessory INTEGER,
                    driving_ready INTEGER,
                    parking_position INTEGER,
                    driving_mode TEXT,
                    wheel_speed_kmh REAL,
                    oil_level_warning INTEGER DEFAULT 0,
                    brake_fluid_warning INTEGER DEFAULT 0,
                    washer_fluid_low INTEGER DEFAULT 0,
                    tire_pressure_low INTEGER DEFAULT 0,
                    doors_ok INTEGER DEFAULT 1,
                    all_locked INTEGER,
                    any_window_open INTEGER DEFAULT 0,
                    sunroof_open INTEGER DEFAULT 0,
                    trunk_open INTEGER DEFAULT 0,
                    hood_open INTEGER DEFAULT 0,
                    hvac_temp_c REAL,
                    hvac_blower INTEGER,
                    fine_dust_pm INTEGER,
                    fine_dust_level INTEGER,
                    air_cleaning INTEGER DEFAULT 0,
                    remote_available INTEGER,
                    ota_status INTEGER DEFAULT 0,
                    ccu_version TEXT,
                    doors_json TEXT,
                    windows_json TEXT,
                    tires_json TEXT,
                    lamps_json TEXT,
                    lat REAL,
                    lon REAL,
                    alt_m REAL,
                    heading_deg REAL,
                    gps_speed_kmh REAL,
                    location_time TEXT,
                    raw_vehicle_json TEXT
                );

                CREATE TABLE IF NOT EXISTS location_points (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    location_time TEXT NOT NULL UNIQUE,
                    lat REAL NOT NULL,
                    lon REAL NOT NULL,
                    alt_m REAL,
                    heading_deg REAL,
                    gps_speed_kmh REAL,
                    odometer_km REAL,
                    journey_id INTEGER,
                    point_source TEXT NOT NULL DEFAULT 'unknown'
                );
                CREATE INDEX IF NOT EXISTS idx_vehicle_position ON telemetry_snapshots(location_time);

                CREATE TABLE IF NOT EXISTS legacy_phone_points (
                    location_time TEXT PRIMARY KEY, lat REAL, lon REAL, alt_m REAL,
                    heading_deg REAL, gps_speed_kmh REAL
                );
                CREATE TABLE IF NOT EXISTS phone_fixes (
                    trip TEXT NOT NULL, t INTEGER NOT NULL,
                    lat REAL NOT NULL, lon REAL NOT NULL, accuracy REAL NOT NULL,
                    speed REAL NOT NULL, ended INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (trip, t)
                );
                CREATE INDEX IF NOT EXISTS idx_phone_time ON phone_fixes(t);
                CREATE TABLE IF NOT EXISTS journey_annotations (
                    start_time TEXT PRIMARY KEY, original_id INTEGER NOT NULL,
                    label TEXT, notes TEXT, hidden INTEGER
                );
                CREATE TABLE IF NOT EXISTS journeys (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    start_time TEXT NOT NULL UNIQUE,
                    end_time TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'completed',
                    label TEXT,
                    notes TEXT,
                    start_odo_km REAL,
                    end_odo_km REAL,
                    distance_km REAL DEFAULT 0.0,
                    duration_min REAL DEFAULT 0.0,
                    start_fuel_pct INTEGER,
                    end_fuel_pct INTEGER,
                    fuel_used_pct INTEGER DEFAULT 0,
                    fuel_used_l_est REAL DEFAULT 0.0,
                    trip_avg_kml REAL,
                    avg_speed_kmh REAL,
                    max_speed_kmh REAL,
                    start_battery_pct INTEGER,
                    end_battery_pct INTEGER,
                    max_fine_dust INTEGER,
                    driving_modes_json TEXT,
                    start_lat REAL,
                    start_lon REAL,
                    end_lat REAL,
                    end_lon REAL,
                    snapshot_count INTEGER DEFAULT 0,
                    point_count INTEGER DEFAULT 0,
                    quality TEXT DEFAULT 'verified',
                    route_source TEXT DEFAULT 'none',
                    is_idle_only INTEGER DEFAULT 0,
                    phone_trip_id TEXT,
                    phone_start_time TEXT,
                    phone_end_time TEXT,
                    hidden INTEGER DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS refuel_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_time TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'auto',
                    source_snapshot_time TEXT UNIQUE,
                    odometer_km REAL,
                    fuel_before_pct INTEGER,
                    fuel_after_pct INTEGER,
                    added_pct INTEGER,
                    liters_actual REAL,
                    cost_inr REAL,
                    price_per_l REAL,
                    station TEXT,
                    notes TEXT
                );

                CREATE TABLE IF NOT EXISTS maintenance_items (
                    item_name TEXT PRIMARY KEY,
                    enabled INTEGER DEFAULT 1,
                    interval_km INTEGER DEFAULT 0,
                    interval_months INTEGER DEFAULT 0,
                    last_service_km REAL DEFAULT 0.0,
                    updated_at TEXT
                );

                CREATE TABLE IF NOT EXISTS events_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_time TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    severity TEXT NOT NULL DEFAULT 'info',
                    message TEXT NOT NULL,
                    dedupe_key TEXT UNIQUE
                );

                CREATE TABLE IF NOT EXISTS app_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            if "point_source" not in {r["name"] for r in conn.execute("PRAGMA table_info(location_points)").fetchall()}:
                try:
                    conn.execute("ALTER TABLE location_points ADD COLUMN point_source TEXT NOT NULL DEFAULT 'unknown'")
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc).lower():
                        raise
            for k, v in DEFAULT_SETTINGS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO app_meta (key, value) VALUES (?, ?)",
                    (f"setting:{k}", json.dumps(v)),
                )
            refuel_cols = {r["name"] for r in conn.execute("PRAGMA table_info(refuel_events)").fetchall()}
            for col, ddl in (
                ("deleted_at", "TEXT"),
                ("status", "TEXT DEFAULT 'confirmed'"),
                ("range_before_km", "INTEGER"),
                ("range_after_km", "INTEGER"),
            ):
                if col not in refuel_cols:
                    conn.execute(f"ALTER TABLE refuel_events ADD COLUMN {col} {ddl}")
            journey_cols = {r["name"] for r in conn.execute("PRAGMA table_info(journeys)").fetchall()}
            for col, ddl in (
                ("quality", "TEXT DEFAULT 'verified'"),
                ("route_source", "TEXT DEFAULT 'none'"),
                ("is_idle_only", "INTEGER DEFAULT 0"),
                ("phone_trip_id", "TEXT"),
                ("phone_start_time", "TEXT"),
                ("phone_end_time", "TEXT"),
                ("hidden", "INTEGER DEFAULT 0"),
            ):
                if col not in journey_cols:
                    conn.execute(f"ALTER TABLE journeys ADD COLUMN {col} {ddl}")

    def assess_12v_safety(self, *, now_dt: Optional[datetime] = None) -> Dict[str, Any]:
        """Classify latest 12V battery reading against the authoritative safety policy."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT battery_12v_pct, vehicle_time FROM telemetry_snapshots "
                "ORDER BY vehicle_time DESC, id DESC LIMIT 1"
            ).fetchone()
        batt = None
        vtime = None
        if row is not None:
            vtime = row["vehicle_time"]
            raw_batt = row["battery_12v_pct"]
            if raw_batt is not None:
                try:
                    val = float(raw_batt)
                    if math.isfinite(val):
                        batt = int(round(val)) if abs(val - round(val)) < 1e-6 else round(val, 1)
                except (TypeError, ValueError):
                    batt = None
        now = now_dt or datetime.now(IST)
        age_h: Optional[float] = None
        if vtime:
            dt = _parse_dt(str(vtime))
            if dt is not None:
                age_h = round((now - dt).total_seconds() / 3600.0, 2)
        if batt is None:
            state = "missing"
        elif age_h is None or age_h > STALE_12V_MAX_HOURS or age_h < -0.5:
            state = "stale"
        elif float(batt) < MIN_WAKE_12V_PCT:
            state = "low"
        else:
            state = "ok"
        return {
            "battery_12v_pct": batt,
            "vehicle_time": vtime,
            "age_hours": age_h,
            "min_pct": MIN_WAKE_12V_PCT,
            "max_stale_hours": STALE_12V_MAX_HOURS,
            "daily_budget": DAILY_WAKE_BUDGET,
            "state": state,
        }

    def reserve_wake(self, seconds: int, attempt=None, max_per_24h: int = DAILY_WAKE_BUDGET) -> bool:
        """Atomically reserve against DB time, cooldown, recovery window, and 24h wake budget."""
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """INSERT INTO wake_attempts(id,reserved_at,protected_until)
                   SELECT ?,datetime('now','+330 minutes'),
                          datetime('now','+330 minutes','+'||?||' seconds')
                   WHERE NOT EXISTS (
                     SELECT 1 FROM wake_attempts
                     WHERE max(protected_until,datetime(reserved_at,'+'||?||' seconds'))
                         > datetime('now','+330 minutes'))
                   AND NOT EXISTS (
                     SELECT 1 FROM app_meta WHERE key='recovery_until'
                        AND value > datetime('now','+330 minutes'))
                   AND NOT EXISTS (
                     SELECT 1 FROM app_meta WHERE key='last_force_at'
                       AND datetime(value,'+'||?||' seconds') > datetime('now','+330 minutes'))
                   AND (
                     SELECT count(*) FROM wake_attempts
                     WHERE reserved_at >= datetime('now','+330 minutes','-24 hours')
                   ) < ?""",
                (attempt or uuid.uuid4().hex, seconds, seconds, seconds, int(max_per_24h)),
            )
            return cur.rowcount == 1

    def finish_wake(self, attempt, outcome):
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE wake_attempts SET outcome=? WHERE id=?", (outcome, attempt))

    def wake_status(self, seconds, max_per_24h: int = DAILY_WAKE_BUDGET):
        with self._lock, self._connect() as conn:
            row = conn.execute("""SELECT count(*) AS total,
                count(CASE WHEN reserved_at >= datetime('now','+330 minutes','-24 hours') THEN 1 END) AS today,
                max(reserved_at) AS last_attempt,
                max(coalesce(max(strftime('%s',max(protected_until,datetime(reserved_at,'+'||?||' seconds')))
                    - strftime('%s','now','+330 minutes')),0),coalesce((
                  SELECT strftime('%s',value)-strftime('%s','now','+330 minutes')
                  FROM app_meta WHERE key='recovery_until'),0)) AS remaining
                FROM wake_attempts""", (seconds,)).fetchone()
            out = dict(row)
            out["budget_24h"] = int(max_per_24h)
            out["remaining_24h"] = max(0, int(max_per_24h) - int(out.get("today") or 0))
            return out

    def reserve_locate(
        self,
        seconds: int = LOCATE_COOLDOWN_S,
        attempt: Optional[str] = None,
        max_per_24h: int = DAILY_LOCATE_BUDGET,
    ) -> bool:
        """Atomically claim a manual live-GPS locate slot respecting cooldown, circuit breaker, and 24h cap."""
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """INSERT INTO locate_attempts(id, reserved_at, protected_until)
                   SELECT ?, datetime('now','+330 minutes'),
                          datetime('now','+330 minutes','+'||?||' seconds')
                   WHERE NOT EXISTS (
                     SELECT 1 FROM locate_attempts
                     WHERE max(protected_until, datetime(reserved_at,'+'||?||' seconds'))
                         > datetime('now','+330 minutes'))
                   AND NOT EXISTS (
                     SELECT 1 FROM app_meta WHERE key='locate_circuit_until'
                        AND value > datetime('now','+330 minutes'))
                   AND (
                     SELECT count(*) FROM locate_attempts
                     WHERE reserved_at >= datetime('now','+330 minutes','-24 hours')
                   ) < ?""",
                (attempt or uuid.uuid4().hex, int(seconds), int(seconds), int(max_per_24h)),
            )
            return cur.rowcount == 1

    def finish_locate(
        self,
        attempt: str,
        outcome: str,
        http_status: Optional[int] = None,
        res_code: str = "",
        tz_detected: str = "",
    ) -> None:
        safe_code = str(res_code or "")[:8]
        safe_tz = str(tz_detected or "")[:16]
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE locate_attempts SET outcome=?, http_status=?, res_code=?, tz_detected=? WHERE id=?",
                (str(outcome)[:40], http_status, safe_code, safe_tz, attempt),
            )

    def set_locate_circuit(self, backoff_seconds: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """INSERT INTO app_meta(key, value)
                   VALUES ('locate_circuit_until', datetime('now','+330 minutes','+'||?||' seconds'))
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                (max(0, int(backoff_seconds)),),
            )

    def locate_status(
        self,
        seconds: int = LOCATE_COOLDOWN_S,
        max_per_24h: int = DAILY_LOCATE_BUDGET,
    ) -> Dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """SELECT count(*) AS total,
                    count(CASE WHEN reserved_at >= datetime('now','+330 minutes','-24 hours') THEN 1 END) AS today,
                    max(reserved_at) AS last_attempt,
                    max(coalesce(max(strftime('%s',max(protected_until,datetime(reserved_at,'+'||?||' seconds')))
                        - strftime('%s','now','+330 minutes')),0), 0) AS cooldown_remaining_s,
                    coalesce((
                      SELECT max(0, strftime('%s',value) - strftime('%s','now','+330 minutes'))
                      FROM app_meta WHERE key='locate_circuit_until'
                    ), 0) AS circuit_remaining_s
                   FROM locate_attempts""",
                (int(seconds),),
            ).fetchone()
            last = conn.execute(
                "SELECT outcome, http_status, res_code, tz_detected, reserved_at FROM locate_attempts "
                "ORDER BY reserved_at DESC, rowid DESC LIMIT 1"
            ).fetchone()
            out = dict(row)
            out["budget_24h"] = int(max_per_24h)
            out["remaining_24h"] = max(0, int(max_per_24h) - int(out.get("today") or 0))
            out["cooldown_s"] = int(seconds)
            out["last_outcome"] = last["outcome"] if last else None
            out["last_http_status"] = last["http_status"] if last else None
            out["last_res_code"] = last["res_code"] if last else ""
            out["last_tz_detected"] = last["tz_detected"] if last else ""
            return out

    def record_location_fix(self, fix: Dict[str, Any]) -> Dict[str, Any]:
        """Persist a single dated vehicle GPS fix without fabricating status telemetry."""
        lt = fix.get("location_time")
        lat = fix.get("lat")
        lon = fix.get("lon")
        if not lt or lat is None or lon is None:
            return {"inserted": False, "updated_latest": False}
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO location_points
                   (location_time, lat, lon, alt_m, heading_deg, gps_speed_kmh, odometer_km, point_source)
                   VALUES (?, ?, ?, ?, ?, ?, (SELECT odometer_km FROM telemetry_snapshots ORDER BY vehicle_time DESC, id DESC LIMIT 1), 'vehicle')""",
                (lt, float(lat), float(lon), fix.get("alt_m"), fix.get("heading_deg"), fix.get("gps_speed_kmh")),
            )
            inserted = cur.rowcount == 1
            upd = conn.execute(
                """UPDATE telemetry_snapshots
                   SET lat=?, lon=?, alt_m=?, heading_deg=?, gps_speed_kmh=?, location_time=?
                   WHERE id = (SELECT id FROM telemetry_snapshots ORDER BY vehicle_time DESC, id DESC LIMIT 1)
                     AND (location_time IS NULL OR location_time < ?)""",
                (float(lat), float(lon), fix.get("alt_m"), fix.get("heading_deg"), fix.get("gps_speed_kmh"), lt, lt),
            )
            return {"inserted": inserted, "updated_latest": upd.rowcount == 1}

    def poll_lease(self, owner, release=False):
        with self._lock, self._connect() as conn:
            if release:
                conn.execute("DELETE FROM app_meta WHERE key='poll_lease' AND substr(value,21)=?", (owner,))
                return
            cur = conn.execute("""INSERT INTO app_meta(key,value)
                VALUES ('poll_lease', datetime('now','+120 seconds') || ':' || ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value
                WHERE substr(app_meta.value,1,19) <= datetime('now')""", (owner,))
            return cur.rowcount == 1

    def reserve_remote_cooldown(self, seconds: int) -> Optional[str]:
        """Atomically claim remote-command cooldown across concurrent workers."""
        with self._lock, self._connect() as conn:
            stamp = _now_ist_str()
            cur = conn.execute(
                """INSERT INTO app_meta(key, value)
                   VALUES ('last_remote_at', ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value
                   WHERE app_meta.value IS NULL
                      OR app_meta.value = ''
                      OR trim(app_meta.value, '"') = ''
                      OR datetime(trim(app_meta.value, '"'), '+' || ? || ' seconds') <= datetime('now', '+330 minutes')""",
                (stamp, int(seconds)),
            )
            return stamp if cur.rowcount == 1 else None

    def release_remote_cooldown(self, stamp: str) -> None:
        """Release cooldown reservation only if it still belongs to this local-validation failure."""
        if not stamp:
            return
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE app_meta SET value = '' WHERE key = 'last_remote_at' AND value = ?",
                (stamp,),
            )

    _UPSERT_META = ("INSERT INTO app_meta (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value")

    def _set_meta(self, conn: sqlite3.Connection, key: str, value: Any) -> None:
        raw = value if isinstance(value, str) else json.dumps(value)
        conn.execute(self._UPSERT_META, (key, raw))

    def _get_meta(self, conn: sqlite3.Connection, key: str, default: Any = None) -> Any:
        row = conn.execute("SELECT value FROM app_meta WHERE key = ?", (key,)).fetchone()
        if not row:
            return default
        val = row["value"]
        try:
            return json.loads(val)
        except (ValueError, TypeError):
            return val

    def _log_event(
        self,
        conn: sqlite3.Connection,
        event_time: str,
        event_type: str,
        message: str,
        severity: str = "info",
        dedupe_key: Optional[str] = None,
    ) -> None:
        key = dedupe_key or f"{event_type}:{event_time}:{message[:60]}"
        conn.execute(
            """
            INSERT OR IGNORE INTO events_log (event_time, event_type, severity, message, dedupe_key)
            VALUES (?, ?, ?, ?, ?)
            """,
            (event_time, event_type, severity, message, key),
        )

    def _read_settings(self, conn):
        settings = dict(DEFAULT_SETTINGS)
        for row in conn.execute("SELECT key,value FROM app_meta WHERE key LIKE 'setting:%'").fetchall():
            key = row["key"][8:]
            if key in settings:
                try:
                    settings[key] = json.loads(row["value"])
                except (TypeError, ValueError):
                    settings[key] = row["value"]
        return settings

    def get_settings(self) -> Dict[str, Any]:
        with self._lock, self._connect() as conn:
            return self._read_settings(conn)

    def update_settings(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        bounds = {
            "driving_interval_s": (15, 600),
            "idle_interval_s": (30, 1800),
            "parked_interval_s": (30, 7200),
            "sleep_interval_s": (120, 7200),
            "force_cooldown_s": (30, 900),
            "tank_capacity_l": (20.0, 120.0),
            "journey_gap_min": (5, 120),
            "refuel_jump_pct": (4, 50),
            "low_12v_alert_pct": (40, 90),
            "high_dust_alert": (30, 500),
            "monthly_budget_inr": (0.0, 500000.0),
            "reimburse_rate_per_km": (0.0, 200.0),
            "merge_stop_gap_min": (0, 15),
        }
        flags = ("auto_poll_enabled", "track_business_mileage", "notify_quiet_hours")
        for name in flags:
            if name in updates and type(updates[name]) is not bool:
                raise ValueError(f"{name} must be a boolean")
        for name, (lo, hi) in bounds.items():
            if name in updates and (name.endswith("_interval_s") or name == "force_cooldown_s"):
                if type(updates[name]) is not int or not lo <= updates[name] <= hi:
                    raise ValueError(f"{name} must be an integer from {lo} to {hi}")
        with self._lock, self._connect() as conn:
            for k, raw in updates.items():
                if k not in DEFAULT_SETTINGS:
                    continue
                if k in flags:
                    val = raw
                elif k in ("tank_capacity_l", "monthly_budget_inr", "reimburse_rate_per_km"):
                    lo, hi = bounds[k]
                    fval = float(raw)
                    if not math.isfinite(fval):
                        raise ValueError(f"{k} must be a finite number.")
                    val = round(max(lo, min(hi, fval)), 1)
                else:
                    lo, hi = bounds[k]
                    fval = float(raw)
                    if not math.isfinite(fval):
                        raise ValueError(f"{k} must be a finite number.")
                    val = int(max(lo, min(hi, int(round(fval)))))
                self._set_meta(conn, f"setting:{k}", val)
            self._rebuild_journeys_locked(conn)
            self._detect_refuels_locked(conn)
        return self.get_settings()

    def set_runtime_meta(self, key: str, value: Any, *, operation=None) -> None:
        with self._lock, self._connect() as conn:
            if not operation:
                self._set_meta(conn, key, value)
                return
            # Claim first. A competing worker cannot overwrite state before losing
            # the unique insert. Do not retain locations, notes or dashboards here.
            op_id, path, fingerprint = operation
            receipt = json.dumps({"fingerprint": fingerprint, "result_digest": digest_json(value)})
            statements = [
                ("INSERT INTO idempotency_keys(key,method,path,status_code,response_json,created_at) "
                 "VALUES (?, 'POST', ?, 200, ?, ?)", (op_id, path, receipt, time.time())),
                (self._UPSERT_META, (key, json.dumps(value))),
            ]
            if hasattr(conn, "execute_batch"):
                # Turso's individual execute calls would commit separately.
                conn.execute_batch(statements)
            else:
                for sql, args in statements:
                    conn.execute(sql, args)

    def get_runtime_meta(self, key: str, default: Any = None) -> Any:
        with self._lock, self._connect() as conn:
            return self._get_meta(conn, key, default)

    def record_event(self, event_type: str, severity: str, message: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO events_log (event_time, event_type, severity, message) VALUES (?, ?, ?, ?)",
                (_now_ist_str(), str(event_type), str(severity), str(message)[:400]),
            )

    def get_recent_events(self, event_type: str, limit: int = 6) -> List[Dict[str, Any]]:
        lim = max(1, min(30, int(limit)))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, event_time, event_type, severity, message FROM events_log "
                "WHERE event_type = ? ORDER BY event_time DESC, id DESC LIMIT ?",
                (str(event_type), lim),
            ).fetchall()
            return [dict(r) for r in rows]

    def _import_legacy_real_logs(self) -> None:
        """One-time import of verified real Nov 30 readings (never imports fake seed rows)."""
        with self._lock, self._connect() as conn:
            if self._get_meta(conn, "legacy_imported", False):
                return

            imported = 0
            # 1. Desktop/venue-ccs2-telemetry cached JSON (real Nov 30 readings)
            if LEGACY_DESKTOP_JSON_FILE.exists():
                try:
                    raw = json.loads(LEGACY_DESKTOP_JSON_FILE.read_text(encoding="utf-8"))
                    for item in raw.get("logs", []):
                        t = str(item.get("time") or "").strip()
                        if not t.startswith("2026-11-30"):
                            continue
                        cur = conn.execute(
                            """
                            INSERT OR IGNORE INTO telemetry_snapshots (
                                vehicle_time, fetched_at, source, odometer_km, fuel_pct, range_km,
                                avg_refuel_kml, battery_12v_pct, sleep_mode, doors_ok, raw_vehicle_json
                            ) VALUES (?, ?, 'imported', ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                t, t,
                                item.get("odometer_km"),
                                item.get("fuel_pct"),
                                item.get("range_km"),
                                item.get("avg_refuel_kml"),
                                item.get("battery_12v_pct"),
                                item.get("sleep_mode", 1),
                                1 if item.get("doors_ok", True) else 0,
                                json.dumps(item),
                            ),
                        )
                        imported += cur.rowcount
                except (OSError, ValueError, json.JSONDecodeError):
                    pass

            # 2. Desktop/venue_log.jsonl (direct bluelink.exe captures)
            if LEGACY_JSONL_FILE.exists():
                try:
                    for line in LEGACY_JSONL_FILE.read_text(encoding="utf-8").splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        item = json.loads(line)
                        t = str(item.get("time") or "").strip()
                        if not t:
                            continue
                        d = item.get("doors") or {}
                        doors_ok = not any(
                            d.get(k) not in (0, None)
                            for k in ("driver_open", "passenger_open", "rear_left_open", "rear_right_open")
                        )
                        all_locked = None
                        if d:
                            all_locked = int(all(
                                d.get(k) == 0
                                for k in ("driver_lock", "passenger_lock", "rear_left_lock", "rear_right_lock")
                            ))
                        cur = conn.execute(
                            """
                            INSERT OR IGNORE INTO telemetry_snapshots (
                                vehicle_time, fetched_at, source, odometer_km, fuel_pct, range_km,
                                avg_refuel_kml, avg_accum_kml, battery_12v_pct, sleep_mode,
                                doors_ok, all_locked, raw_vehicle_json
                            ) VALUES (?, ?, 'imported', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                t, t,
                                item.get("odometer_km"),
                                item.get("fuel_pct"),
                                item.get("range_km"),
                                item.get("avg_after_refuel"),
                                item.get("avg_accumulated"),
                                item.get("battery_12v_pct"),
                                item.get("sleep_mode", 1),
                                int(doors_ok),
                                all_locked,
                                json.dumps(item),
                            ),
                        )
                        imported += cur.rowcount
                except (OSError, ValueError, json.JSONDecodeError):
                    pass

            self._set_meta(conn, "legacy_imported", True)
            if imported > 0:
                self._log_event(
                    conn,
                    _now_ist_str(),
                    "legacy_import",
                    f"Imported {imported} verified historical reading(s) from Nov 30 logs.",
                    severity="info",
                    dedupe_key="legacy_import_done",
                )

    def record_snapshot(
        self,
        snap: Dict[str, Any],
        maintenance: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Store a normalized Bluelink snapshot, track GPS waypoints, rebuild journeys/alerts."""
        loc = snap.get("location") or {}
        if loc:
            observed = _parse_dt(loc.get("location_time"))
            if not observed or observed > datetime.now(IST) + timedelta(minutes=5):
                loc = {}
        with self._lock, self._connect() as conn:
            prev = conn.execute(
                "SELECT * FROM telemetry_snapshots ORDER BY vehicle_time DESC LIMIT 1"
            ).fetchone()
            prev_dict = dict(prev) if prev else None

            # Turso can commit ingestion before a later HTTP request fails.
            # Persist the repair intent first. A crash before insert costs a
            # harmless extra rebuild, never a lost repair.
            pending = self._get_meta(conn, "pending_derivation")
            changed = not prev_dict or prev_dict["vehicle_time"] != snap["vehicle_time"] or (
                loc.get("location_time") and loc["location_time"] != prev_dict.get("location_time"))
            if changed and not pending:
                pending = snap["vehicle_time"]
                self._set_meta(conn, "pending_derivation", pending)

            cur = conn.execute(
                """
                INSERT OR IGNORE INTO telemetry_snapshots (
                    vehicle_time, fetched_at, source, odometer_km, fuel_pct, low_fuel_warning,
                    range_km, avg_drive_kml, avg_refuel_kml, avg_accum_kml, green_avg_kml,
                    battery_12v_pct, battery_warning_level, battery_pre_warning, power_state_alert,
                    autocut_power_mode, fob_low_battery, sleep_mode, ignition1, accessory,
                    driving_ready, parking_position, driving_mode, wheel_speed_kmh,
                    oil_level_warning, brake_fluid_warning, washer_fluid_low, tire_pressure_low,
                    doors_ok, all_locked, any_window_open, sunroof_open, trunk_open, hood_open,
                    hvac_temp_c, hvac_blower, fine_dust_pm, fine_dust_level, air_cleaning,
                    remote_available, ota_status, ccu_version,
                    doors_json, windows_json, tires_json, lamps_json,
                    lat, lon, alt_m, heading_deg, gps_speed_kmh, location_time,
                    raw_vehicle_json
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?
                )
                """,
                (
                    snap["vehicle_time"],
                    snap["fetched_at"],
                    snap["source"],
                    snap.get("odometer_km"),
                    snap.get("fuel_pct"),
                    int(bool(snap.get("low_fuel_warning"))),
                    snap.get("range_km"),
                    snap.get("avg_drive_kml"),
                    snap.get("avg_refuel_kml"),
                    snap.get("avg_accum_kml"),
                    snap.get("green_avg_kml"),
                    snap.get("battery_12v_pct"),
                    snap.get("battery_warning_level"),
                    int(bool(snap.get("battery_pre_warning"))),
                    snap.get("power_state_alert", 0),
                    snap.get("autocut_power_mode"),
                    int(bool(snap.get("fob_low_battery"))),
                    snap.get("sleep_mode", 0),
                    snap.get("ignition1"),
                    snap.get("accessory"),
                    int(snap["driving_ready"]) if snap.get("driving_ready") is not None else None,
                    snap.get("parking_position"),
                    snap.get("driving_mode"),
                    snap.get("wheel_speed_kmh"),
                    int(bool(snap.get("oil_level_warning"))),
                    int(bool(snap.get("brake_fluid_warning"))),
                    int(bool(snap.get("washer_fluid_low"))),
                    int(bool(snap.get("tire_pressure_low"))),
                    int(bool(snap["doors_ok"])) if snap.get("doors_ok") is not None else None,
                    int(snap["all_locked"]) if snap.get("all_locked") is not None else None,
                    int(bool(snap.get("any_window_open"))),
                    int(bool(snap.get("sunroof_open"))),
                    int(bool(snap.get("trunk_open"))),
                    int(bool(snap.get("hood_open"))),
                    snap.get("hvac_temp_c"),
                    snap.get("hvac_blower"),
                    snap.get("fine_dust_pm"),
                    snap.get("fine_dust_level"),
                    int(bool(snap.get("air_cleaning"))),
                    int(snap["remote_available"]) if snap.get("remote_available") is not None else None,
                    snap.get("ota_status", 0),
                    snap.get("ccu_version"),
                    json.dumps(snap.get("doors") or {}),
                    json.dumps(snap.get("windows") or {}),
                    json.dumps(snap.get("tires") or {}),
                    json.dumps(snap.get("lamp_warnings") or {}),
                    loc.get("lat"),
                    loc.get("lon"),
                    loc.get("alt_m"),
                    loc.get("heading_deg"),
                    loc.get("gps_speed_kmh"),
                    loc.get("location_time"),
                    json.dumps(snap.get("raw_vehicle") or {}),
                ),
            )
            inserted = cur.rowcount > 0

            # Always record unique GPS waypoint if available.
            loc_inserted = False
            if loc.get("lat") is not None and loc.get("lon") is not None and loc.get("location_time"):
                lcur = conn.execute(
                    """
                    INSERT OR IGNORE INTO location_points (
                        location_time, lat, lon, alt_m, heading_deg, gps_speed_kmh, odometer_km, point_source
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'vehicle')
                    """,
                    (
                        loc["location_time"],
                        loc["lat"],
                        loc["lon"],
                        loc.get("alt_m"),
                        loc.get("heading_deg"),
                        loc.get("gps_speed_kmh"),
                        snap.get("odometer_km"),
                    ),
                )
                loc_inserted = lcur.rowcount > 0

                # If vehicle_time was already stored (Hyundai updated GPS independently of CCU Date),
                # refresh the snapshot's coordinates when the incoming location_time is newer.
                if not inserted:
                    existing_lt_row = conn.execute(
                        "SELECT location_time FROM telemetry_snapshots WHERE vehicle_time = ?",
                        (snap["vehicle_time"],),
                    ).fetchone()
                    existing_lt = existing_lt_row["location_time"] if existing_lt_row else None
                    if (not existing_lt or str(loc["location_time"]) > str(existing_lt)
                            or str(existing_lt) > (datetime.now(IST) + timedelta(minutes=5)).strftime(FMT)):
                        conn.execute(
                            """
                            UPDATE telemetry_snapshots
                            SET lat = ?, lon = ?, alt_m = ?, heading_deg = ?, gps_speed_kmh = ?, location_time = ?
                            WHERE vehicle_time = ?
                            """,
                            (
                                loc["lat"],
                                loc["lon"],
                                loc.get("alt_m"),
                                loc.get("heading_deg"),
                                loc.get("gps_speed_kmh"),
                                loc["location_time"],
                                snap["vehicle_time"],
                            ),
                        )
                        loc_inserted = True

            if maintenance:
                now_str = _now_ist_str()
                for m in maintenance:
                    conn.execute(
                        """
                        INSERT INTO maintenance_items (item_name, enabled, interval_km, interval_months, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(item_name) DO UPDATE SET
                            enabled = excluded.enabled,
                            interval_km = excluded.interval_km,
                            interval_months = excluded.interval_months,
                            updated_at = excluded.updated_at
                        """,
                        (m["item_name"], int(m["enabled"]), m["interval_km"], m["interval_months"], now_str),
                    )

            if inserted or loc_inserted or pending:
                if pending != snap["vehicle_time"] and (inserted or loc_inserted):
                    self._evaluate_snapshot_events(conn, prev_dict, snap)
                self._finish_derivation(conn, pending)

            self._set_meta(conn, "last_poll_at", _now_ist_str())
            self._set_meta(conn, "last_error", "")
            if snap["source"] == "force":
                self._set_meta(conn, "last_force_at", _now_ist_str())
                self._log_event(
                    conn, snap["fetched_at"], "force_refresh",
                    f"Force refresh completed (odo {snap.get('odometer_km')} km, 12V {snap.get('battery_12v_pct')}%).",
                    severity="info",
                    dedupe_key=f"force:{snap['fetched_at']}",
                )

        if inserted or loc_inserted:
            self._sync_json_mirror()

        return {
            "inserted": inserted,
            "location_inserted": loc_inserted,
            "vehicle_time": snap["vehicle_time"],
            "activity": classify_activity(snap),
        }

    def _finish_derivation(self, conn, pending):
        if pending:
            current = conn.execute("SELECT * FROM telemetry_snapshots WHERE vehicle_time=?", (pending,)).fetchone()
            if current:
                previous = conn.execute("SELECT * FROM telemetry_snapshots WHERE vehicle_time<? "
                                        "ORDER BY vehicle_time DESC LIMIT 1", (pending,)).fetchone()
                row = dict(current)
                for key in ("doors_ok", "all_locked"):
                    if row.get(key) is not None:
                        row[key] = bool(row[key])
                self._evaluate_snapshot_events(conn, dict(previous) if previous else None, row)
        self._rebuild_journeys_locked(conn)
        self._detect_refuels_locked(conn)
        if pending:
            conn.execute("DELETE FROM app_meta WHERE key='pending_derivation' AND value=?", (pending,))

    def _evaluate_snapshot_events(
        self,
        conn: sqlite3.Connection,
        prev: Optional[Dict[str, Any]],
        curr: Dict[str, Any],
    ) -> None:
        settings = self._read_settings(conn)
        vt = curr["vehicle_time"]
        batt = curr.get("battery_12v_pct")
        if batt is not None and batt <= int(settings["low_12v_alert_pct"]):
            if not prev or prev.get("battery_12v_pct") is None or prev["battery_12v_pct"] > int(settings["low_12v_alert_pct"]):
                self._log_event(
                    conn, vt, "low_12v_battery",
                    f"12V battery dropped to {batt}% (threshold {settings['low_12v_alert_pct']}%).",
                    severity="warning",
                    dedupe_key=f"low12v:{vt}",
                )

        dust = curr.get("fine_dust_pm")
        if dust is not None and dust >= int(settings["high_dust_alert"]):
            if not prev or (prev.get("fine_dust_pm") or 0) < int(settings["high_dust_alert"]):
                dust_lvl = curr.get("fine_dust_level")
                dust_lvl_txt = f" (level {dust_lvl})" if (dust_lvl is not None and dust_lvl > 0) else ""
                self._log_event(
                    conn, vt, "high_fine_dust",
                    f"Elevated cabin fine dust detected: {dust}{dust_lvl_txt}.",
                    severity="warning",
                    dedupe_key=f"dust:{vt}",
                )

        if curr.get("tire_pressure_low"):
            self._log_event(conn, vt, "tire_warning", "Low tire pressure warning active.", severity="danger", dedupe_key=f"tire:{vt}")
        if curr.get("low_fuel_warning"):
            self._log_event(conn, vt, "low_fuel", f"Low fuel warning ({curr.get('fuel_pct')}%, DTE {curr.get('range_km')} km).", severity="warning", dedupe_key=f"lowfuel:{vt}")
        if curr.get("oil_level_warning"):
            self._log_event(conn, vt, "oil_warning", "Engine oil level warning active.", severity="danger", dedupe_key=f"oil:{vt}")
        if curr.get("brake_fluid_warning"):
            self._log_event(conn, vt, "brake_warning", "Brake fluid warning active.", severity="danger", dedupe_key=f"brake:{vt}")
        if curr.get("fob_low_battery"):
            self._log_event(conn, vt, "fob_battery", "Smart key FOB battery is low.", severity="warning", dedupe_key=f"fob:{vt}")
        if curr.get("sleep_mode") == 1 and (curr.get("doors_ok") is False or curr.get("all_locked") is False or curr.get("trunk_open") or curr.get("hood_open") or curr.get("sunroof_open")):
            self._log_event(
                conn, vt, "security_alert",
                "Vehicle sleeping/parked with unlocked or open door/window/panel.",
                severity="danger",
                dedupe_key=f"sec:{vt}",
            )
        if prev and prev.get("sleep_mode") != curr.get("sleep_mode"):
            label = "entered deep sleep" if curr.get("sleep_mode") == 1 else "woke up"
            self._log_event(
                conn, vt, "sleep_transition",
                f"Vehicle {label} (12V {batt}%).",
                severity="info",
                dedupe_key=f"sleep:{vt}:{curr.get('sleep_mode')}",
            )

    def _rebuild_journeys_locked(self, conn=None, *, preview=None, report=None) -> int:
        if conn is None:
            with self._connect() as c:
                return self._rebuild_journeys_locked(c)

        rows = [
            dict(r)
            for r in conn.execute("SELECT * FROM telemetry_snapshots ORDER BY vehicle_time ASC").fetchall()
        ]
        now_dt = datetime.now(IST)
        rows = [r for r in rows if (dt := _parse_dt(r["vehicle_time"])) and dt <= now_dt
                and dt.strftime(FMT) == r["vehicle_time"]]
        if not rows:
            if report is not None:
                report.update(skipped=True, retained=conn.execute("SELECT COUNT(*) FROM journeys").fetchone()[0])
            return 0

        gap_min = float(self._get_meta(conn, "setting:journey_gap_min", DEFAULT_SETTINGS["journey_gap_min"]))
        merge_stop_min = float(self._get_meta(conn, "setting:merge_stop_gap_min", DEFAULT_SETTINGS["merge_stop_gap_min"]))
        tank_l = float(self._get_meta(conn, "setting:tank_capacity_l", DEFAULT_SETTINGS["tank_capacity_l"]))
        if preview is not None:
            gap_min, merge_stop_min = preview
        sparse_gap_s = gap_min * 60.0

        # Preserve existing id, label, notes, and hidden state by exact start_time with overlap fallback.
        existing_rows = [
            dict(r) for r in conn.execute("SELECT id, start_time, end_time, label, notes, COALESCE(hidden, 0) AS hidden FROM journeys").fetchall()
        ]
        existing_by_start = {r["start_time"]: r for r in existing_rows}

        def _is_auto_recovered_text(lbl: Optional[str], nt: Optional[str]) -> bool:
            return bool(
        (lbl or "").startswith("Unrecorded Drive(s) — PC Off")
        or (lbl or "").startswith("Unrecorded Drive (Poll Gap")
        or (nt or "").startswith("Auto-recovered from odometer gap")
    )

        def _find_preserved_meta(st_s: str, et_s: str, st_status: str) -> tuple[Optional[str], Optional[str], int]:
            exact = existing_by_start.get(st_s)
            if exact:
                lbl, nt, hid = exact.get("label"), exact.get("notes"), int(exact.get("hidden") or 0)
                if lbl or nt:
                    if st_status != "recovered" and _is_auto_recovered_text(lbl, nt):
                        return None, None, hid
                    return lbl, nt, hid
                if hid:
                    return None, None, hid
            # Overlap alone cannot identify an annotation after merging and splitting.
            return None, None, 0

        # Tier 1: Monotonic odometer ordering guard (ignore stale/backward cached drops without mutating snapshots).
        clean_odo: List[Optional[float]] = []
        max_odo_seen: Optional[float] = None
        for r in rows:
            raw_odo = r.get("odometer_km")
            if raw_odo is None:
                clean_odo.append(None)
                continue
            val = float(raw_odo)
            if max_odo_seen is not None and val < max_odo_seen - 0.5:
                clean_odo.append(None)
                continue
            if max_odo_seen is None or val > max_odo_seen:
                max_odo_seen = val
            clean_odo.append(val)

        # Track index of row -> clean odometer value
        row_odo_by_time: Dict[str, Optional[float]] = {r["vehicle_time"]: co for r, co in zip(rows, clean_odo)}

        def _row_odo(r: Optional[Dict[str, Any]]) -> Optional[float]:
            if r is None:
                return None
            return row_odo_by_time.get(r["vehicle_time"])

        def _clean_speed_samples(seg_rows: List[Dict[str, Any]]) -> List[float]:
            """Filter single-point GPS speed spikes (>180 km/h or contradicting wheel speed)."""
            cleaned: List[float] = []
            for r in seg_rows:
                ws = r.get("wheel_speed_kmh")
                gs = r.get("gps_speed_kmh")
                ws_valid = ws is not None and 0.0 <= float(ws) <= 220.0
                if ws_valid:
                    cleaned.append(float(ws))
                if gs is not None and 0.0 <= float(gs) <= 180.0:
                    gval = float(gs)
                    if ws_valid:
                        wval = float(ws)
                        if wval == 0.0 and gval > 40.0:
                            continue
                        if gval > wval * 1.6 + 25.0:
                            continue
                    cleaned.append(gval)
            return cleaned

        def is_active_row(r: Dict[str, Any], prev_r: Optional[Dict[str, Any]], gap_s: float, odo_d: float) -> bool:
            act = classify_activity(r)
            if act in ("driving", "idle"):
                return True
            if prev_r is not None and odo_d >= 0.1 and 0.0 <= gap_s <= sparse_gap_s:
                return True
            return False

        # Build journey segments
        segments: List[List[Dict[str, Any]]] = []
        current: List[Dict[str, Any]] = []
        gap_bridge_segments: List[List[Dict[str, Any]]] = []
        sparse_segments: List[List[Dict[str, Any]]] = []

        last_odo_row: Optional[Dict[str, Any]] = None
        last_odo_val: Optional[float] = None
        for i, row in enumerate(rows):
            prev_row = rows[i - 1] if i > 0 else None
            r_odo = clean_odo[i]
            ref_row = last_odo_row if (r_odo is not None and last_odo_row is not None) else prev_row
            ref_odo = last_odo_val if (r_odo is not None and last_odo_val is not None) else _row_odo(prev_row)
            odo_delta = max(0, round(r_odo * 10) - round(ref_odo * 10)) / 10 if None not in (r_odo, ref_odo) else 0
            odo_jumped = odo_delta >= 0.1
            gap_sec = 0.0
            if ref_row is not None:
                t0, t1 = _parse_dt(ref_row["vehicle_time"]), _parse_dt(row["vehicle_time"])
                if t0 and t1:
                    gap_sec = (t1 - t0).total_seconds()
            step_gap_sec = 0.0
            if prev_row is not None:
                tp0, tp1 = _parse_dt(prev_row["vehicle_time"]), _parse_dt(row["vehicle_time"])
                if tp0 and tp1:
                    step_gap_sec = (tp1 - tp0).total_seconds()

            # Gap-Bridge Recovery: if PC was off/asleep (> 3h gap) and odometer jumped >= 0.5 km,
            # create an honest "Recovered Drive (PC Off)" entry so zero km are lost!
            if ref_row is not None and gap_sec > 3 * 3600 and odo_jumped:
                if current:
                    if len(current) > 1 or current[0]["vehicle_time"] != ref_row["vehicle_time"]:
                        segments.append(current)
                    current = []
                gap_bridge_segments.append([ref_row, row])
                # Do not skip `row` — if the car is actively driving at `row`, let it start the new live segment!
                prev_row = row
                ref_row = row
                odo_delta = 0.0
                odo_jumped = False
                gap_sec = 0.0
                step_gap_sec = 0.0
            # Tier 1: Sparse cloud-poll jump (> max(gap_min, 20) min up to 3h) — preserve exact distance,
            # never stretch driving duration or wreck avg_speed_kmh across an unpolled gap!
            elif ref_row is not None and odo_jumped and (gap_sec > sparse_gap_s or (
                    classify_activity(ref_row) in ("sleeping", "parked") and
                    classify_activity(row) in ("sleeping", "parked"))):
                if current:
                    if len(current) > 1 or current[0]["vehicle_time"] != ref_row["vehicle_time"]:
                        segments.append(current)
                    current = []
                sparse_segments.append([ref_row, row])
                prev_row = row
                ref_row = row
                odo_delta = 0.0
                odo_jumped = False
                gap_sec = 0.0
                step_gap_sec = 0.0

            active = is_active_row(row, ref_row, gap_sec, odo_delta)
            if active:
                if not current:
                    if odo_jumped and ref_row is not None and classify_activity(ref_row) in ("parked", "sleeping"):
                        if gap_sec <= sparse_gap_s:
                            current.append(ref_row)
                    current.append(row)
                else:
                    t_last = _parse_dt(current[-1]["vehicle_time"])
                    t_curr = _parse_dt(row["vehicle_time"])
                    if t_last and t_curr and (t_curr - t_last).total_seconds() > gap_min * 60:
                        segments.append(current)
                        current = [row]
                    else:
                        current.append(row)
                # Close segment immediately on a parked/sleeping end snapshot so a subsequent drive
                # cannot stay glued onto it past the locked-stop check.
                if current and classify_activity(row) in ("parked", "sleeping"):
                    segments.append(current)
                    current = []
            else:
                if current:
                    t_last = _parse_dt(current[-1]["vehicle_time"])
                    t_curr = _parse_dt(row["vehicle_time"])
                    if t_last and t_curr and (t_curr - t_last).total_seconds() <= gap_min * 60 and odo_jumped:
                        current.append(row)
                    segments.append(current)
                    current = []

            if r_odo is not None:
                last_odo_row = row
                last_odo_val = r_odo

        if current:
            segments.append(current)

        # Smart micro-stop merge: combine quick stops <= merge_stop_min ONLY when not crossing
        # a parked/locked/sleeping transition or an unrecorded >0.5 km odometer jump.
        if merge_stop_min > 0 and len(segments) >= 2:
            row_idx_by_time = {r["vehicle_time"]: idx for idx, r in enumerate(rows)}
            merged: List[List[Dict[str, Any]]] = [segments[0]]
            for seg in segments[1:]:
                prev_end = merged[-1][-1]
                next_start = seg[0]
                t_prev_end = _parse_dt(prev_end["vehicle_time"])
                t_next_start = _parse_dt(next_start["vehicle_time"])
                can_merge = bool(t_prev_end and t_next_start and (t_next_start - t_prev_end).total_seconds() <= merge_stop_min * 60)
                if any(prev_end["vehicle_time"] <= edge[0]["vehicle_time"] < next_start["vehicle_time"]
                       for edge in sparse_segments + gap_bridge_segments):
                    can_merge = False
                if can_merge:
                    i0 = row_idx_by_time.get(prev_end["vehicle_time"], 0)
                    i1 = row_idx_by_time.get(next_start["vehicle_time"], i0)
                    between = rows[i0:i1 + 1] if i1 >= i0 else []
                    if any(r.get("sleep_mode") == 1 or (classify_activity(r) == "parked" and r.get("all_locked") == 1) for r in between):
                        can_merge = False
                    o0, o1 = _row_odo(prev_end), _row_odo(next_start)
                    if o0 is not None and o1 is not None and (o1 - o0) > 0.5:
                        can_merge = False
                if can_merge:
                    merged[-1].extend(seg)
                else:
                    merged.append(seg)
            segments = merged

        # Pre-load vehicle GPS points once so we can also detect GPS-only movement on <0.2 km idle candidates.
        points = [dict(r) for r in conn.execute("SELECT * FROM location_points WHERE point_source='vehicle' AND location_time <= datetime('now','+335 minutes') ORDER BY location_time ASC").fetchall()]
        point_dts = [_parse_dt(p["location_time"]) for p in points]
        def plausible_fixes(candidates):
            # Reject impossible jumps before using GPS for either distance or playback.
            accepted = []
            previous = None
            for candidate in candidates:
                stamp = _parse_dt(candidate["location_time"])
                if not stamp or stamp > now_dt:
                    continue
                if not (-90 <= candidate["lat"] <= 90 and -180 <= candidate["lon"] <= 180):
                    continue
                if accepted:
                    last = accepted[-1]
                    seconds = (stamp - previous).total_seconds()
                    km = _haversine_km(last["lat"], last["lon"], candidate["lat"], candidate["lon"])
                    if seconds <= 0 or km > 0.05 + 250 * seconds / 3600:
                        continue
                accepted.append(candidate)
                previous = stamp
            return accepted

        def _seg_has_gps_move(seg: List[Dict[str, Any]]) -> bool:
            wt0, wt1 = _parse_dt(seg[0]["vehicle_time"]), _parse_dt(seg[-1]["vehicle_time"])
            if not (wt0 and wt1):
                return False
            s_pts = plausible_fixes(p for p, pt in zip(points, point_dts) if pt and wt0 <= pt <= wt1)
            if len(s_pts) < 2:
                return False
            d = sum(_haversine_km(a["lat"], a["lon"], b["lat"], b["lon"]) for a, b in zip(s_pts, s_pts[1:]))
            return d >= 0.2

        # Tier 1: Exclude completed 0.0 / <0.2 km idle-only phantom trips (keep live active idle session visible).
        now_dt = datetime.now(IST)
        valid_segments: List[tuple[List[Dict[str, Any]], str, str, int]] = []
        for idx, seg in enumerate(segments):
            odos = [_row_odo(r) for r in seg if _row_odo(r) is not None]
            dist = (max(odos) - min(odos)) if len(odos) >= 2 else 0.0
            last_dt = _parse_dt(seg[-1]["vehicle_time"])
            is_tail = idx == len(segments) - 1
            still_active = (
                is_tail and seg[-1] is rows[-1]
                and last_dt is not None
                and (now_dt - last_dt).total_seconds() <= gap_min * 60
                and classify_activity(seg[-1]) in ("driving", "idle")
            )
            has_driving = any(classify_activity(r) == "driving" for r in seg)
            has_gps_move = len(odos) < 2 and _seg_has_gps_move(seg)
            idle_only = 1 if (dist < 0.2 and not has_driving and not has_gps_move) else 0
            if round(dist, 1) >= 0.1 or has_gps_move or (still_active and has_driving):
                valid_segments.append((seg, "active" if still_active else "completed", "verified", idle_only))

        for sseg in sparse_segments:
            valid_segments.append((sseg, "completed", "sparse", 0))

        # Append recovered PC-off gap bridges cleanly (distinct status & quality 'recovered')
        for gseg in gap_bridge_segments:
            valid_segments.append((gseg, "recovered", "recovered", 0))

        # Tier 3: Load phone Hybrid GPS trips from phone_fixes (if table exists) for fusion without polluting location_points.
        phone_trips: List[Dict[str, Any]] = []
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='phone_fixes'").fetchone():
            min_phone_ms = int((now_dt - timedelta(days=30)).timestamp() * 1000)
            p_rows = conn.execute(
                "SELECT trip, t, lat, lon, accuracy, speed FROM phone_fixes WHERE t >= ? ORDER BY trip ASC, t ASC",
                (min_phone_ms,),
            ).fetchall()
            grouped_phone: Dict[str, List[Dict[str, Any]]] = {}
            for pr in p_rows:
                pd = dict(pr)
                grouped_phone.setdefault(pd["trip"], []).append(pd)
            for trip_id, raw_plist in grouped_phone.items():
                plist: List[Dict[str, Any]] = []
                for p in raw_plist:
                    lat, lon = p.get("lat"), p.get("lon")
                    acc = p.get("accuracy")
                    t_ms = p.get("t")
                    if lat is None or lon is None or t_ms is None:
                        continue
                    if not (-90.0 <= float(lat) <= 90.0 and -180.0 <= float(lon) <= 180.0):
                        continue
                    if abs(float(lat)) < 1e-6 and abs(float(lon)) < 1e-6:
                        continue
                    if acc is not None and (float(acc) < 0.0 or float(acc) > 50.0):
                        continue
                    if plist:
                        dt_s = (int(t_ms) - int(plist[-1]["t"])) / 1000.0
                        if dt_s <= 0:
                            continue
                        jump_km = _haversine_km(plist[-1]["lat"], plist[-1]["lon"], float(lat), float(lon))
                        if jump_km > 0.05 + 250.0 * dt_s / 3600.0:
                            continue
                    plist.append(p)
                if len(plist) < 2:
                    continue
                p_t0 = datetime.fromtimestamp(plist[0]["t"] / 1000.0, tz=IST)
                p_t1 = datetime.fromtimestamp(plist[-1]["t"] / 1000.0, tz=IST)
                if p_t1 < p_t0:
                    continue
                p_dur_min = round(max(0.0, (plist[-1]["t"] - plist[0]["t"]) / 60000.0), 1)
                p_dist_km = sum(
                    _haversine_km(a["lat"], a["lon"], b["lat"], b["lon"])
                    for a, b in zip(plist, plist[1:])
                )
                p_speeds = [float(p["speed"]) for p in plist if p.get("speed") is not None and 0.0 <= float(p["speed"]) <= 180.0]
                phone_trips.append({
                    "trip": trip_id,
                    "points": plist,
                    "t0": p_t0,
                    "t1": p_t1,
                    "start_time": p_t0.strftime(FMT),
                    "end_time": p_t1.strftime(FMT),
                    "dur_min": p_dur_min,
                    "gps_dist_km": round(p_dist_km, 2),
                    "avg_speed_gps": round(sum(p_speeds) / len(p_speeds), 1) if p_speeds else None,
                    "max_speed": round(max(p_speeds), 1) if p_speeds else None,
                    "start_lat": plist[0]["lat"],
                    "start_lon": plist[0]["lon"],
                    "end_lat": plist[-1]["lat"],
                    "end_lon": plist[-1]["lon"],
                    "count": len(plist),
                })

        if preview is not None:
            after = {s[0]["vehicle_time"]: s[-1]["vehicle_time"] for s, *_ in valid_segments}
            changed = [st for st, old in existing_by_start.items() if after.get(st) != old["end_time"]]
            report.update(before=len(existing_rows), after=len(after), affected=sorted(changed),
                          archived=sum(bool(existing_by_start[t]["label"] or existing_by_start[t]["notes"])
                                       for t in changed if t not in after))
            return len(after)

        writes = _JourneyWrites()
        # Read current annotations inside the same transaction as the regenerated rows.
        writes.execute("""INSERT OR REPLACE INTO journey_annotations
                          SELECT start_time, id, label, notes, hidden FROM journeys
                          WHERE label IS NOT NULL OR notes IS NOT NULL OR hidden=1""")
        writes.execute("UPDATE location_points SET journey_id = NULL WHERE journey_id IS NOT NULL")

        # Pre-assign every vehicle GPS point to at most ONE journey (closest time window)
        seg_windows = [(_parse_dt(seg[0]["vehicle_time"]), _parse_dt(seg[-1]["vehicle_time"])) for seg, _status, _q, _idle in valid_segments]
        assigned_pts: Dict[int, List[Dict[str, Any]]] = {i: [] for i in range(len(valid_segments))}
        for p, pt in zip(points, point_dts):
            if not pt:
                continue
            for idx, (wt0, wt1) in enumerate(seg_windows):
                if wt0 and wt1 and valid_segments[idx][2] == "verified" and wt0 <= pt <= wt1:
                    assigned_pts[idx].append(p)
                    break

        # Tier 3: Match each phone trip to at most ONE Bluelink journey within ±5 min tolerance.
        seg_phone_match: Dict[int, Dict[str, Any]] = {}
        used_phone_ids: set[str] = set()
        if phone_trips:
            candidates: List[tuple[float, int, Dict[str, Any]]] = []
            tol_s = 300.0
            for idx, (seg, status, q_tag, idle_only) in enumerate(valid_segments):
                if idle_only:
                    continue
                wt0, wt1 = seg_windows[idx]
                if not (wt0 and wt1):
                    continue
                odos_i = [_row_odo(r) for r in seg if _row_odo(r) is not None]
                dist_i = (max(odos_i) - min(odos_i)) if len(odos_i) >= 2 else 0.0
                for ptrip in phone_trips:
                    ov_start = max(wt0 - timedelta(seconds=tol_s), ptrip["t0"])
                    ov_end = min(wt1 + timedelta(seconds=tol_s), ptrip["t1"])
                    ov_s = (ov_end - ov_start).total_seconds()
                    if ov_s <= 0:
                        continue
                    p_span_s = max(1.0, (ptrip["t1"] - ptrip["t0"]).total_seconds())
                    if status == "recovered" or q_tag == "sparse":
                        # For sparse/recovered gaps, only fuse if the phone trip substantially explains the jump
                        if ov_s < min(60.0, p_span_s * 0.5):
                            continue
                        if status == "recovered" and dist_i >= 2.0 and ptrip["gps_dist_km"] < dist_i * 0.55:
                            continue
                        if status == "recovered" and dist_i >= 2.0 and ptrip["gps_dist_km"] > dist_i * 1.45:
                            continue
                    else:
                        # Require meaningful phone GPS overlap and distance coverage so short post-park
                        # GPS tails never overwrite a valid Bluelink odometer drive's duration/speed.
                        if ov_s < 30.0 or ptrip["dur_min"] < 0.5:
                            continue
                        if dist_i >= 1.0 and ptrip["gps_dist_km"] < 0.2:
                            continue
                        if dist_i >= 2.0 and (
                            ptrip["dur_min"] < 1.0
                            or ov_s < 60.0
                            or ptrip["gps_dist_km"] < dist_i * 0.45
                            or ptrip["gps_dist_km"] > dist_i * 1.60
                        ):
                            continue
                    candidates.append((ov_s, idx, ptrip))
            candidates.sort(key=lambda x: x[0], reverse=True)
            for _ov, idx, ptrip in candidates:
                if idx in seg_phone_match or ptrip["trip"] in used_phone_ids:
                    continue
                seg_phone_match[idx] = ptrip
                used_phone_ids.add(ptrip["trip"])

        seen_start_times: set[str] = set()
        prev_end_drive_avg: Optional[float] = None
        for idx, (seg, status, base_quality, idle_only) in enumerate(valid_segments):
            start_r, end_r = seg[0], seg[-1]
            start_time, end_time = start_r["vehicle_time"], end_r["vehicle_time"]
            seen_start_times.add(start_time)
            t0, t1 = _parse_dt(start_time), _parse_dt(end_time)
            quality = base_quality
            is_gap_like = status == "recovered" or base_quality == "sparse"
            dur_min: Optional[float] = None if is_gap_like else (
                round(max(0.0, (t1 - t0).total_seconds() / 60.0), 1) if (t0 and t1) else 0.0
            )

            odos = [_row_odo(r) for r in seg if _row_odo(r) is not None]
            start_odo = odos[0] if odos else None
            end_odo = odos[-1] if odos else None
            dist_km = round(max(0.0, end_odo - start_odo), 1) if (start_odo is not None and end_odo is not None) else 0.0

            fuels = [r["fuel_pct"] for r in seg if r.get("fuel_pct") is not None]
            start_fuel = fuels[0] if fuels else None
            end_fuel = fuels[-1] if fuels else None
            fuel_used_pct = max(0, (start_fuel - end_fuel)) if (start_fuel is not None and end_fuel is not None) else 0
            fuel_used_l = round((fuel_used_pct / 100.0) * tank_l, 2)

            drive_avgs = [float(r["avg_drive_kml"]) for r in seg if r.get("avg_drive_kml") is not None and float(r["avg_drive_kml"]) > 0]
            trip_avg: Optional[float] = None
            if drive_avgs:
                cand_avg = drive_avgs[-1]
                # Guard against stale carry-over from previous trip on short/unchanged snapshots
                all_same_as_prev = (
                    prev_end_drive_avg is not None
                    and all(abs(x - prev_end_drive_avg) < 1e-6 for x in drive_avgs)
                    and dist_km < 2.0
                    and len(drive_avgs) == 1
                )
                if not all_same_as_prev:
                    trip_avg = round(cand_avg, 1)
                prev_end_drive_avg = cand_avg
            if trip_avg is None and dist_km >= 5.0 and fuel_used_l >= 1.5:
                est_kml = round(dist_km / fuel_used_l, 1)
                if 2.0 <= est_kml <= 45.0:
                    trip_avg = est_kml
                    if quality == "verified":
                        quality = "estimated"

            speeds = _clean_speed_samples(seg)
            max_speed = round(max(speeds), 1) if (speeds and not is_gap_like) else None
            if is_gap_like:
                avg_speed = None
            elif dist_km > 0 and dur_min is not None and dur_min >= 1.0:
                avg_speed = round(dist_km / (dur_min / 60.0), 1)
            elif speeds:
                avg_speed = round(sum(speeds) / len(speeds), 1)
            else:
                avg_speed = None

            batts = [r["battery_12v_pct"] for r in seg if r.get("battery_12v_pct") is not None]
            dusts = [r["fine_dust_pm"] for r in seg if r.get("fine_dust_pm") is not None]
            modes = sorted({r["driving_mode"] for r in seg if r.get("driving_mode")})

            matched_pts = plausible_fixes(assigned_pts[idx])
            start_lat = matched_pts[0]["lat"] if matched_pts else next((r["lat"] for r in seg if r.get("lat") is not None), None)
            start_lon = matched_pts[0]["lon"] if matched_pts else next((r["lon"] for r in seg if r.get("lon") is not None), None)
            end_lat = matched_pts[-1]["lat"] if matched_pts else next((r["lat"] for r in reversed(seg) if r.get("lat") is not None), None)
            end_lon = matched_pts[-1]["lon"] if matched_pts else next((r["lon"] for r in reversed(seg) if r.get("lon") is not None), None)
            if len(odos) < 2 and dist_km == 0 and len(matched_pts) >= 2:
                gps_dist = 0.0
                for a, b in zip(matched_pts, matched_pts[1:]):
                    gps_dist += _haversine_km(a["lat"], a["lon"], b["lat"], b["lon"])
                dist_km = round(gps_dist, 1)
                avg_speed = round(dist_km * 60 / dur_min, 1) if dur_min else None
                if quality == "verified":
                    quality = "estimated"

            route_source = "vehicle" if matched_pts else "none"
            point_count = len(matched_pts)
            phone_trip_id: Optional[str] = None
            phone_start_time: Optional[str] = None
            phone_end_time: Optional[str] = None

            # Tier 3: Fuse Phone Hybrid GPS timing, speeds, and route polyline while keeping Bluelink odometer distance_km.
            ptrip = seg_phone_match.get(idx)
            if ptrip is not None:
                quality = "phone_fused"
                route_source = "phone"
                phone_trip_id = ptrip["trip"]
                phone_start_time = ptrip["start_time"]
                phone_end_time = ptrip["end_time"]
                dur_min = ptrip["dur_min"]
                if dist_km <= 0.0 and ptrip["gps_dist_km"] > 0.0:
                    dist_km = round(ptrip["gps_dist_km"], 1)
                if dist_km > 0.0 and dur_min >= 1.0:
                    avg_speed = round(dist_km / (dur_min / 60.0), 1)
                elif ptrip.get("avg_speed_gps") is not None:
                    avg_speed = ptrip["avg_speed_gps"]
                if ptrip["max_speed"] is not None:
                    max_speed = ptrip["max_speed"]
                start_lat, start_lon = ptrip["start_lat"], ptrip["start_lon"]
                end_lat, end_lon = ptrip["end_lat"], ptrip["end_lon"]
                point_count = ptrip["count"]

            label, notes, hidden_flag = _find_preserved_meta(start_time, end_time, status)
            if status == "recovered" and not label:
                label = f"Unrecorded Drive (Poll Gap · +{dist_km} km)"
            if status == "recovered" and not notes:
                notes = f"Auto-recovered from odometer gap {start_odo} → {end_odo} km between {start_time} and {end_time}."
            if base_quality == "sparse" and quality == "sparse" and not notes:
                notes = f"Sparse cloud poll gap between {start_time} and {end_time}; odometer distance preserved, duration unknown."
            writes.execute(
                """
                INSERT INTO journeys (
                    id, start_time, end_time, status, label, notes,
                    start_odo_km, end_odo_km, distance_km, duration_min,
                    start_fuel_pct, end_fuel_pct, fuel_used_pct, fuel_used_l_est,
                    trip_avg_kml, avg_speed_kmh, max_speed_kmh,
                    start_battery_pct, end_battery_pct, max_fine_dust, driving_modes_json,
                    start_lat, start_lon, end_lat, end_lon,
                    snapshot_count, point_count,
                    quality, route_source, is_idle_only, phone_trip_id, phone_start_time, phone_end_time, hidden
                ) VALUES ((SELECT original_id FROM journey_annotations a WHERE a.start_time=? AND NOT EXISTS (SELECT 1 FROM journeys WHERE id=a.original_id)), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(start_time) DO UPDATE SET
                    end_time=excluded.end_time,
                    status=excluded.status,
                    label=COALESCE(journeys.label, excluded.label),
                    notes=COALESCE(journeys.notes, excluded.notes),
                    start_odo_km=excluded.start_odo_km,
                    end_odo_km=excluded.end_odo_km,
                    distance_km=excluded.distance_km,
                    duration_min=excluded.duration_min,
                    start_fuel_pct=excluded.start_fuel_pct,
                    end_fuel_pct=excluded.end_fuel_pct,
                    fuel_used_pct=excluded.fuel_used_pct,
                    fuel_used_l_est=excluded.fuel_used_l_est,
                    trip_avg_kml=excluded.trip_avg_kml,
                    avg_speed_kmh=excluded.avg_speed_kmh,
                    max_speed_kmh=excluded.max_speed_kmh,
                    start_battery_pct=excluded.start_battery_pct,
                    end_battery_pct=excluded.end_battery_pct,
                    max_fine_dust=excluded.max_fine_dust,
                    driving_modes_json=excluded.driving_modes_json,
                    start_lat=excluded.start_lat,
                    start_lon=excluded.start_lon,
                    end_lat=excluded.end_lat,
                    end_lon=excluded.end_lon,
                    snapshot_count=excluded.snapshot_count,
                    point_count=excluded.point_count,
                    quality=excluded.quality,
                    route_source=excluded.route_source,
                    is_idle_only=excluded.is_idle_only,
                    phone_trip_id=excluded.phone_trip_id,
                    phone_start_time=excluded.phone_start_time,
                    phone_end_time=excluded.phone_end_time,
                    hidden=COALESCE(journeys.hidden, excluded.hidden)
                """,
                (
                    start_time, start_time, end_time, status, label, notes,
                    start_odo, end_odo, dist_km, dur_min,
                    start_fuel, end_fuel, fuel_used_pct, fuel_used_l,
                    trip_avg, avg_speed, max_speed,
                    batts[0] if batts else None, batts[-1] if batts else None,
                    max(dusts) if dusts else None,
                    json.dumps(modes),
                    start_lat, start_lon, end_lat, end_lon,
                    len(seg), point_count,
                    quality, route_source, idle_only, phone_trip_id, phone_start_time, phone_end_time, hidden_flag,
                ),
            )
            for offset in range(0, len(matched_pts), 400):
                ids = [p["id"] for p in matched_pts[offset:offset + 400]]
                placeholders = ",".join("?" for _ in ids)
                writes.execute(
                    "UPDATE location_points SET journey_id = (SELECT id FROM journeys WHERE start_time = ?) "
                    f"WHERE id IN ({placeholders})", (start_time, *ids),
                )
            self._log_event(
                writes, start_time, "journey_started",
                f"Journey started at {start_odo or '?'} km ({start_time}).",
                severity="info",
                dedupe_key=f"jstart:{start_time}",
            )
            if status == "completed" and dist_km >= 0.5 and quality != "sparse":
                dur_txt = f"{dur_min} min" if dur_min is not None else "duration unknown"
                self._log_event(
                    writes, end_time, "journey_ended",
                    f"Journey completed: {dist_km} km in {dur_txt}"
                    + (f" ({trip_avg} km/L)." if trip_avg else "."),
                    severity="info",
                    dedupe_key=f"jend:{start_time}",
                )

        # Upgrade #3: Surface unmatched Phone Hybrid GPS drives (no Bluelink overlap yet)
        # as standalone phone_only journeys so short drives are never lost when Bluelink sleeps.
        for ptrip in phone_trips:
            if ptrip["trip"] in used_phone_ids:
                continue
            if ptrip["gps_dist_km"] < 0.2 or ptrip["dur_min"] < 0.5:
                continue
            p_start = ptrip["start_time"]
            if p_start in seen_start_times:
                continue
            seen_start_times.add(p_start)
            p_end = ptrip["end_time"]
            p_dist = round(float(ptrip["gps_dist_km"]), 1)
            p_dur = float(ptrip["dur_min"])
            p_avg = round(p_dist / (p_dur / 60.0), 1) if p_dur >= 1.0 else ptrip.get("avg_speed_gps")
            p_label = f"Phone GPS Drive (+{p_dist} km)"
            p_notes = "Recorded by Phone Hybrid GPS (waiting for overlapping Bluelink odometer poll)."
            p_lbl_saved, p_notes_saved, p_hidden = _find_preserved_meta(p_start, p_end, "completed")
            writes.execute(
                """
                INSERT INTO journeys (
                    id, start_time, end_time, status, label, notes,
                    start_odo_km, end_odo_km, distance_km, duration_min,
                    start_fuel_pct, end_fuel_pct, fuel_used_pct, fuel_used_l_est,
                    trip_avg_kml, avg_speed_kmh, max_speed_kmh,
                    start_battery_pct, end_battery_pct, max_fine_dust, driving_modes_json,
                    start_lat, start_lon, end_lat, end_lon,
                    snapshot_count, point_count,
                    quality, route_source, is_idle_only, phone_trip_id, phone_start_time, phone_end_time, hidden
                ) VALUES ((SELECT original_id FROM journey_annotations a WHERE a.start_time=? AND NOT EXISTS (SELECT 1 FROM journeys WHERE id=a.original_id)), ?, ?, 'completed', ?, ?, NULL, NULL, ?, ?, NULL, NULL, 0, 0, NULL, ?, ?, NULL, NULL, NULL, '[]', ?, ?, ?, ?, 0, ?, 'phone_only', 'phone', 0, ?, ?, ?, ?)
                ON CONFLICT(start_time) DO UPDATE SET
                    end_time=excluded.end_time,
                    status=excluded.status,
                    label=COALESCE(journeys.label, excluded.label),
                    notes=COALESCE(journeys.notes, excluded.notes),
                    distance_km=excluded.distance_km,
                    duration_min=excluded.duration_min,
                    avg_speed_kmh=excluded.avg_speed_kmh,
                    max_speed_kmh=excluded.max_speed_kmh,
                    start_lat=excluded.start_lat,
                    start_lon=excluded.start_lon,
                    end_lat=excluded.end_lat,
                    end_lon=excluded.end_lon,
                    point_count=excluded.point_count,
                    quality=excluded.quality,
                    route_source=excluded.route_source,
                    phone_trip_id=excluded.phone_trip_id,
                    phone_start_time=excluded.phone_start_time,
                    phone_end_time=excluded.phone_end_time,
                    hidden=COALESCE(journeys.hidden, excluded.hidden)
                """,
                (
                    p_start, p_start, p_end, p_lbl_saved or p_label, p_notes_saved or p_notes,
                    p_dist, p_dur, p_avg, ptrip["max_speed"],
                    ptrip["start_lat"], ptrip["start_lon"], ptrip["end_lat"], ptrip["end_lon"],
                    ptrip["count"], ptrip["trip"], p_start, p_end, p_hidden,
                ),
            )

        if seen_start_times:
            placeholders = ",".join("?" for _ in seen_start_times)
            writes.execute(f"DELETE FROM journeys WHERE start_time NOT IN ({placeholders})", tuple(seen_start_times))
        else:
            writes.execute("DELETE FROM journeys")

        writes.execute("""UPDATE journeys SET (label, notes, hidden) = (
            SELECT label, notes, hidden FROM journey_annotations a WHERE a.start_time = journeys.start_time)
            WHERE start_time IN (SELECT start_time FROM journey_annotations)""")
        writes.execute("DELETE FROM journey_annotations WHERE start_time IN (SELECT start_time FROM journeys)")
        writes.publish(conn)
        return len(valid_segments)

    def _detect_refuels_locked(self, conn: Optional[sqlite3.Connection] = None) -> None:
        if conn is None:
            with self._connect() as c:
                self._detect_refuels_locked(c)
                return

        threshold = int(self._get_meta(conn, "setting:refuel_jump_pct", DEFAULT_SETTINGS["refuel_jump_pct"]))
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT vehicle_time, odometer_km, fuel_pct, range_km, lat, lon, location_time FROM telemetry_snapshots "
                "WHERE fuel_pct IS NOT NULL ORDER BY vehicle_time ASC"
            ).fetchall()
        ]
        # Gather known stations with GPS to auto-suggest nearest station within 300 m
        known_stations: List[Dict[str, Any]] = []
        rcols = {r["name"] for r in conn.execute("PRAGMA table_info(refuel_events)").fetchall()}
        if "lat" in rcols and "lon" in rcols:
            for s in conn.execute(
                "SELECT station, lat, lon FROM refuel_events WHERE station IS NOT NULL AND lat IS NOT NULL AND lon IS NOT NULL AND deleted_at IS NULL AND COALESCE(vehicle_id,1)=1 AND COALESCE(status,'confirmed')='confirmed'"
            ).fetchall():
                known_stations.append({"name": s["station"], "lat": s["lat"], "lon": s["lon"]})
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fav_stations'").fetchone():
            fcols = {r["name"] for r in conn.execute("PRAGMA table_info(fav_stations)").fetchall()}
            fav_sql = "SELECT name, lat, lon FROM fav_stations WHERE lat IS NOT NULL AND lon IS NOT NULL"
            if "deleted_at" in fcols:
                fav_sql += " AND deleted_at IS NULL"
            for s in conn.execute(fav_sql).fetchall():
                known_stations.append({"name": s["name"], "lat": s["lat"], "lon": s["lon"]})

        def _nearest_station(lat: Optional[float], lon: Optional[float]) -> Optional[str]:
            if lat is None or lon is None or not known_stations:
                return None
            best_name = None
            best_km = 0.3  # 300 m match radius
            for st in known_stations:
                d = _haversine_km(lat, lon, st["lat"], st["lon"])
                if d <= best_km:
                    best_km = d
                    best_name = st["name"]
            return best_name

        has_draft_cols = "status" in rcols and "range_before_km" in rcols and "lat" in rcols
        now = _parse_dt(_now_ist_str())
        for prev, curr in zip(rows, rows[1:]):
            t0, t1 = _parse_dt(prev["vehicle_time"]), _parse_dt(curr["vehicle_time"])
            if not t0 or not t1 or not 0 < (t1 - t0).total_seconds() <= 48 * 3600 or t1 > now:
                continue
            jump = curr["fuel_pct"] - prev["fuel_pct"]
            if jump >= threshold:
                if has_draft_cols and matching_fill(conn, curr["vehicle_time"], curr.get("odometer_km"), 1):
                    continue
                fix = _parse_dt(curr.get("location_time"))
                lat, lon = curr.get("lat"), curr.get("lon")
                if not fix or abs((fix - t1).total_seconds()) > 600:
                    lat = lon = None
                nearest = _nearest_station(lat, lon)
                if has_draft_cols:
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO refuel_events (
                            event_time, source, status, source_snapshot_time, odometer_km,
                            fuel_before_pct, fuel_after_pct, added_pct,
                            range_before_km, range_after_km, lat, lon, station
                        ) VALUES (?, 'auto', 'draft', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            curr["vehicle_time"],
                            curr["vehicle_time"],
                            curr.get("odometer_km"),
                            prev["fuel_pct"],
                            curr["fuel_pct"],
                            jump,
                            prev.get("range_km"),
                            curr.get("range_km"),
                            lat, lon,
                            nearest,
                        ),
                    )
                else:
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO refuel_events (
                            event_time, source, status, source_snapshot_time, odometer_km,
                            fuel_before_pct, fuel_after_pct, added_pct,
                            range_before_km, range_after_km
                        ) VALUES (?, 'auto', 'draft', ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            curr["vehicle_time"],
                            curr["vehicle_time"],
                            curr.get("odometer_km"),
                            prev["fuel_pct"],
                            curr["fuel_pct"],
                            jump,
                            prev.get("range_km"),
                            curr.get("range_km"),
                        ),
                    )
                if cur.rowcount > 0:
                    st_hint = f" near {nearest}" if nearest else ""
                    self._log_event(
                        conn, curr["vehicle_time"], "refuel_detected",
                        f"Refuel draft detected: {prev['fuel_pct']}% → {curr['fuel_pct']}% (+{jump}%) at {curr.get('odometer_km')} km{st_hint}.",
                        severity="success",
                        dedupe_key=f"refuel:{curr['vehicle_time']}",
                    )

    def preview_journeys(self, gap, merge):
        with self._lock, self._connect() as conn:
            report = {}
            self._rebuild_journeys_locked(conn, preview=(gap, merge), report=report)
            return report

    def rebuild_journeys(self, report=None) -> int:
        with self._lock, self._connect() as conn:
            count = self._rebuild_journeys_locked(conn, report=report) if report is not None else self._rebuild_journeys_locked(conn)
            self._detect_refuels_locked(conn)
        self._sync_json_mirror()
        return count

    def update_journey_meta(
        self,
        journey_id: int,
        label: Optional[str] = None,
        notes: Optional[str] = None,
        hidden: Optional[bool] = None,
        *,
        update_label: bool = True,
        update_notes: bool = True,
        expected_revision: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        sets: List[str] = []
        args: List[Any] = []
        if update_label:
            sets.append("label = ?")
            args.append((label or "").strip() or None)
        if update_notes:
            sets.append("notes = ?")
            args.append((notes or "").strip() or None)
        if hidden is not None:
            sets.append("hidden = ?")
            args.append(1 if hidden else 0)
        if not sets:
            return self.get_journey_detail(journey_id)
        args.append(journey_id)
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM journeys WHERE id=?", (journey_id,)).fetchone()
            if not row:
                return None
            check_revision(dict(row), expected_revision)
            args.extend(row[k] for k in ("label", "notes", "hidden", "start_time", "end_time"))
            cur = conn.execute(f"UPDATE journeys SET {', '.join(sets)} WHERE id=? "
                               "AND label IS ? AND notes IS ? AND hidden IS ? AND start_time=? AND end_time=?", tuple(args))
            if cur.rowcount == 0:
                raise TripConflict
        return self.get_journey_detail(journey_id)

    def add_or_update_refuel(self, payload: Dict[str, Any], refuel_id: Optional[int] = None) -> Dict[str, Any]:
        liters = float(payload["liters_actual"]) if payload.get("liters_actual") not in (None, "") else None
        cost = float(payload["cost_inr"]) if payload.get("cost_inr") not in (None, "") else None
        price = float(payload["price_per_l"]) if payload.get("price_per_l") not in (None, "") else None
        if cost is None and liters is not None and price is not None:
            cost = round(liters * price, 2)
        if price is None and cost is not None and liters is not None and liters > 0:
            price = round(cost / liters, 2)
        if liters is None and cost is not None and price is not None and price > 0:
            liters = round(cost / price, 2)

        station = (payload.get("station") or "").strip() or None
        notes = (payload.get("notes") or "").strip() or None

        with self._lock, self._connect() as conn:
            if refuel_id is not None:
                cur = conn.execute(
                    """
                    UPDATE refuel_events
                    SET liters_actual = ?, cost_inr = ?, price_per_l = ?, station = ?, notes = ?,
                        event_time = COALESCE(?, event_time), odometer_km = COALESCE(?, odometer_km)
                    WHERE id = ?
                    """,
                    (
                        round(liters, 2) if liters is not None else None,
                        round(cost, 2) if cost is not None else None,
                        round(price, 2) if price is not None else None,
                        station,
                        notes,
                        payload.get("event_time"),
                        float(payload["odometer_km"]) if payload.get("odometer_km") not in (None, "") else None,
                        refuel_id,
                    ),
                )
                if cur.rowcount == 0:
                    raise ValueError("Refuel record not found.")
                rid = refuel_id
            else:
                event_time = str(payload.get("event_time") or _now_ist_str()).strip()
                odo = float(payload["odometer_km"]) if payload.get("odometer_km") not in (None, "") else None
                fb = int(payload["fuel_before_pct"]) if payload.get("fuel_before_pct") not in (None, "") else None
                fa = int(payload["fuel_after_pct"]) if payload.get("fuel_after_pct") not in (None, "") else None
                added = (fa - fb) if (fa is not None and fb is not None) else None
                cur = conn.execute(
                    """
                    INSERT INTO refuel_events (
                        event_time, source, odometer_km, fuel_before_pct, fuel_after_pct, added_pct,
                        liters_actual, cost_inr, price_per_l, station, notes
                    ) VALUES (?, 'manual', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event_time, odo, fb, fa, added,
                        round(liters, 2) if liters is not None else None,
                        round(cost, 2) if cost is not None else None,
                        round(price, 2) if price is not None else None,
                        station, notes,
                    ),
                )
                rid = cur.lastrowid
                self._log_event(
                    conn, event_time, "refuel_logged",
                    f"Manual refuel logged ({liters or '?'} L" + (f", ₹{cost:.0f}" if cost else "") + ").",
                    severity="success",
                    dedupe_key=f"mrefuel:{rid}",
                )
            row = dict(conn.execute("SELECT * FROM refuel_events WHERE id = ?", (rid,)).fetchone())
        self._sync_json_mirror()
        return row

    def delete_refuel(self, refuel_id: int, revision: int = 0) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE refuel_events SET deleted_at = ?, edit_revision=edit_revision+1 WHERE id = ? AND deleted_at IS NULL AND edit_revision=? AND COALESCE(status,'confirmed')='confirmed'",
                (_now_ist_str(), refuel_id, revision),
            )
            return cur.rowcount > 0

    def get_snapshots_page(self, limit: int = 50, offset: int = 0, query: str = "") -> Dict[str, Any]:
        q = query.strip().lower()
        with self._lock, self._connect() as conn:
            if q:
                like = f"%{q}%"
                total = conn.execute(
                    "SELECT COUNT(*) FROM telemetry_snapshots WHERE LOWER(vehicle_time) LIKE ? OR LOWER(source) LIKE ? OR LOWER(COALESCE(driving_mode,'')) LIKE ? OR CAST(COALESCE(odometer_km,0) AS TEXT) LIKE ?",
                    (like, like, like, like),
                ).fetchone()[0]
                rows = conn.execute(
                    "SELECT * FROM telemetry_snapshots WHERE LOWER(vehicle_time) LIKE ? OR LOWER(source) LIKE ? OR LOWER(COALESCE(driving_mode,'')) LIKE ? OR CAST(COALESCE(odometer_km,0) AS TEXT) LIKE ? ORDER BY vehicle_time DESC LIMIT ? OFFSET ?",
                    (like, like, like, like, limit, offset),
                ).fetchall()
            else:
                total = conn.execute("SELECT COUNT(*) FROM telemetry_snapshots").fetchone()[0]
                rows = conn.execute(
                    "SELECT * FROM telemetry_snapshots ORDER BY vehicle_time DESC LIMIT ? OFFSET ?",
                    (limit, offset),
                ).fetchall()
            items = [self._row_to_snapshot_dict(r, include_raw=False) for r in rows]
        return {"total": total, "offset": offset, "limit": limit, "items": items}

    def update_maintenance_baseline(self, item_name: str, last_service_km: float) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE maintenance_items SET last_service_km = ?, updated_at = ? WHERE item_name = ?",
                (max(0.0, float(last_service_km)), _now_ist_str(), item_name),
            )
            return cur.rowcount > 0

    def _row_to_snapshot_dict(self, r: sqlite3.Row, include_raw: bool = False) -> Dict[str, Any]:
        d = dict(r)
        for bool_k in (
            "low_fuel_warning", "battery_pre_warning", "fob_low_battery",
            "oil_level_warning", "brake_fluid_warning", "washer_fluid_low",
            "tire_pressure_low", "doors_ok", "any_window_open", "sunroof_open",
            "trunk_open", "hood_open", "air_cleaning",
        ):
            if d.get(bool_k) is not None:
                d[bool_k] = bool(d[bool_k])
        for opt_bool in ("all_locked", "driving_ready", "remote_available"):
            if d.get(opt_bool) is not None:
                d[opt_bool] = bool(d[opt_bool])
        for json_k, out_k in (
            ("doors_json", "doors"),
            ("windows_json", "windows"),
            ("tires_json", "tires"),
            ("lamps_json", "lamp_warnings"),
        ):
            raw = d.pop(json_k, None)
            d[out_k] = json.loads(raw) if raw else {}
        # Older snapshots used to treat any reported subset as definitive.
        if d.get("all_locked") is True and not all(
            (d["doors"].get(k) or {}).get("locked") is True
            for k in ("front_left", "front_right", "rear_left", "rear_right")
        ):
            d["all_locked"] = None
        raw_veh = d.pop("raw_vehicle_json", None)
        if include_raw:
            d["raw_vehicle"] = json.loads(raw_veh) if raw_veh else {}
        d["activity"] = classify_activity(d)
        return d

    def get_journey_detail(self, journey_id: int) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            j = conn.execute("SELECT * FROM journeys WHERE id = ?", (journey_id,)).fetchone()
            if not j:
                return None
            jd = dict(j)
            jd["driving_modes"] = json.loads(jd.pop("driving_modes_json") or "[]")
            jd["quality"] = jd.get("quality") or ("recovered" if jd.get("status") == "recovered" else "verified")
            jd["route_source"] = jd.get("route_source") or "none"
            jd["is_idle_only"] = bool(jd.get("is_idle_only"))
            jd["hidden"] = bool(jd.get("hidden"))
            pts: List[Dict[str, Any]] = []
            if jd.get("route_source") == "phone" and jd.get("phone_trip_id"):
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='phone_fixes'").fetchone():
                    cnt_row = conn.execute("SELECT count(*) AS c, max(t) AS last_t FROM phone_fixes WHERE trip = ?", (jd["phone_trip_id"],)).fetchone()
                    total_p = int(cnt_row["c"] or 0) if cnt_row else 0
                    if total_p > 0:
                        step = max(1, math.ceil(total_p / 500))
                        p_rows = conn.execute(
                            "SELECT t, lat, lon, accuracy, speed FROM ("
                            "  SELECT t, lat, lon, accuracy, speed, row_number() OVER (ORDER BY t) AS n "
                            "  FROM phone_fixes WHERE trip = ?"
                            ") WHERE (n - 1) % ? = 0 OR t = ? ORDER BY t",
                            (jd["phone_trip_id"], step, cnt_row["last_t"]),
                        ).fetchall()
                        for pr in p_rows:
                            pts.append({
                                "location_time": datetime.fromtimestamp(pr["t"] / 1000.0, tz=IST).strftime(FMT),
                                "lat": pr["lat"],
                                "lon": pr["lon"],
                                "alt_m": None,
                                "heading_deg": None,
                                "accuracy_m": pr["accuracy"],
                                "gps_speed_kmh": pr["speed"],
                                "odometer_km": None,
                                "point_source": "phone",
                            })
            if not pts:
                pts = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT location_time, lat, lon, alt_m, heading_deg, gps_speed_kmh, odometer_km, point_source "
                        "FROM location_points WHERE point_source='vehicle' AND location_time <= datetime('now','+335 minutes') AND journey_id = ? ORDER BY location_time ASC",
                        (journey_id,),
                    ).fetchall()
                ]
            snaps = [
                self._row_to_snapshot_dict(r, include_raw=False)
                for r in conn.execute(
                    "SELECT * FROM telemetry_snapshots "
                    "WHERE vehicle_time >= ? AND vehicle_time <= ? "
                    "ORDER BY vehicle_time ASC",
                    (jd["start_time"], jd["end_time"]),
                ).fetchall()
            ]
            expire_active(jd, float(self._get_meta(conn, "setting:journey_gap_min", DEFAULT_SETTINGS["journey_gap_min"])))
            jd["points"] = pts if jd["quality"] not in ("sparse", "recovered") else []
            jd["route_kind"] = "recorded" if len(jd["points"]) >= 2 else ("endpoints" if jd["points"] else "none")
            jd["endpoints"] = [{"lat": s["lat"], "lon": s["lon"], "location_time": s.get("location_time"),
                                "source": "snapshot"} for s in (snaps[:1] + snaps[-1:])
                               if s.get("lat") is not None and s.get("lon") is not None]
            jd["snapshots"] = snaps
            return jd

    def _compute_analytics(
        self,
        conn: sqlite3.Connection,
        snapshots: List[Dict[str, Any]],
        journeys: List[Dict[str, Any]],
        refuels: List[Dict[str, Any]],
        settings: Dict[str, Any],
        tank_capacity_override: Optional[float] = None,
    ) -> Dict[str, Any]:
        tank_l = float(tank_capacity_override or settings["tank_capacity_l"])
        latest = snapshots[-1] if snapshots else None

        # Only the primary vehicle is linked to the modem and its odometer.
        refuels = [r for r in refuels if (r.get("vehicle_id") or 1) == 1]
        # Tank cycle since last refuel
        last_refuel = refuels[0] if refuels else None
        since_refuel_km = 0.0
        fuel_used_pct = 0
        if latest and latest.get("odometer_km") is not None:
            anchor = last_refuel if (last_refuel and last_refuel.get("odometer_km") is not None) else snapshots[0]
            anchor_odo = anchor.get("odometer_km") or latest["odometer_km"]
            anchor_fuel = anchor.get("fuel_after_pct") if last_refuel else anchor.get("fuel_pct")
            since_refuel_km = round(max(0.0, latest["odometer_km"] - anchor_odo), 1)
            eff_latest_pct = latest.get("fuel_pct_smoothed") if latest.get("fuel_pct_smoothed") is not None else latest.get("fuel_pct")
            if anchor_fuel is not None and eff_latest_pct is not None:
                fuel_used_pct = max(0, anchor_fuel - eff_latest_pct)
        liters_used_est = round((fuel_used_pct / 100.0) * tank_l, 2)
        eff_fuel_pct = None
        if latest:
            eff_fuel_pct = latest.get("fuel_pct_smoothed")
            if eff_fuel_pct is None:
                eff_fuel_pct = latest.get("fuel_pct")
        fuel_remaining_l = (
            round((eff_fuel_pct / 100.0) * tank_l, 1)
            if eff_fuel_pct is not None
            else None
        )

        from collections import defaultdict
        from fuelio_store import FuelioStore
        cycles = FuelioStore.compute_cycles([dict(r) for r in reversed(refuels)], defaultdict(list))
        valid = [r for r in cycles if r.get("computed_kml") is not None]
        distance = sum(r["cycle_distance_km"] for r in valid)
        litres = sum(r["cycle_liters"] for r in valid)
        total_spend = sum(r.get("effective_cost_inr") or 0 for r in cycles)
        priced = [r for r in valid if r.get("cycle_cost_inr") is not None]
        priced_km = sum(r["cycle_distance_km"] for r in priced)

        # Parked 12V drain tracking
        sleep_streak_start = len(snapshots) - 1 if snapshots else None
        while sleep_streak_start and same_parking_session(
            snapshots[sleep_streak_start - 1], snapshots[sleep_streak_start]
        ):
            sleep_streak_start -= 1
        parked_drain_pct = None
        parked_hours = None
        drain_per_day = None
        if sleep_streak_start is not None and sleep_streak_start < len(snapshots) - 1:
            s0, s1 = snapshots[sleep_streak_start], snapshots[-1]
            if s0.get("battery_12v_pct") is not None and s1.get("battery_12v_pct") is not None:
                parked_drain_pct = max(0, s0["battery_12v_pct"] - s1["battery_12v_pct"])
            t0, t1 = _parse_dt(s0["vehicle_time"]), _parse_dt(s1["vehicle_time"])
            if t0 and t1:
                parked_hours = round(max(0.0, (t1 - t0).total_seconds() / 3600.0), 1)
                if parked_hours >= 0.5 and parked_drain_pct is not None:
                    drain_per_day = round(parked_drain_pct / parked_hours * 24.0, 1)

        total_trip_km = round(sum(j["distance_km"] for j in journeys), 1)
        total_trip_min = round(sum(j["duration_min"] for j in journeys if j.get("duration_min") is not None and j.get("status") != "recovered" and j.get("quality") not in ("sparse", "recovered")), 1)
        trip_effs = [j["trip_avg_kml"] for j in journeys if j.get("trip_avg_kml")]
        avg_trip_kml = round(sum(trip_effs) / len(trip_effs), 1) if trip_effs else None

        # Smart alerts summary
        alerts: List[Dict[str, str]] = []
        if latest:
            batt = latest.get("battery_12v_pct")
            if batt is not None and batt <= int(settings["low_12v_alert_pct"]):
                alerts.append({"level": "warning", "title": "12V Battery Low", "detail": f"Currently {batt}% (alert threshold {settings['low_12v_alert_pct']}%)."})
            eff_fp = latest.get("fuel_pct_smoothed") if latest.get("fuel_pct_smoothed") is not None else latest.get("fuel_pct")
            raw_fp = latest.get("fuel_pct")
            if latest.get("low_fuel_warning") or (eff_fp is not None and eff_fp <= 15):
                rk = latest.get("range_km")
                if eff_fp is not None:
                    raw_note = f" (raw {raw_fp}%)" if (raw_fp is not None and raw_fp != eff_fp) else ""
                    pct_txt = f"{eff_fp}% remaining{raw_note}"
                else:
                    pct_txt = "Low fuel warning triggered"
                dte_txt = f" (~{rk} km DTE)" if rk is not None else ""
                alerts.append({"level": "warning", "title": "Low Fuel", "detail": f"{pct_txt}{dte_txt}."})
            if latest.get("tire_pressure_low"):
                alerts.append({"level": "danger", "title": "Tire Pressure Warning", "detail": "One or more tires report low pressure."})
            if latest.get("oil_level_warning"):
                alerts.append({"level": "danger", "title": "Oil Level Warning", "detail": "Check engine oil level immediately."})
            if latest.get("brake_fluid_warning"):
                alerts.append({"level": "danger", "title": "Brake Fluid Warning", "detail": "Check brake fluid reservoir."})
            if latest.get("washer_fluid_low"):
                alerts.append({"level": "info", "title": "Washer Fluid Low", "detail": "Top up windshield washer fluid."})
            if latest.get("fob_low_battery"):
                alerts.append({"level": "warning", "title": "Key FOB Battery Low", "detail": "Replace smart key coin cell soon."})
            if latest.get("doors_ok") is False:
                alerts.append({"level": "danger", "title": "Door Open", "detail": "One or more doors are open."})
            if latest.get("trunk_open") or latest.get("hood_open") or latest.get("sunroof_open"):
                open_parts = [p for p, k in (("Trunk", "trunk_open"), ("Hood", "hood_open"), ("Sunroof", "sunroof_open")) if latest.get(k)]
                alerts.append({"level": "warning", "title": "Panel Open", "detail": f"{', '.join(open_parts)} currently open."})
            parked = classify_activity(latest) in ("parked", "sleeping")
            vt_hhmm = str(latest.get("vehicle_time") or "")[11:16]
            as_of = f" (as of {vt_hhmm} IST)" if len(vt_hhmm) == 5 and ":" in vt_hhmm else ""
            if parked and latest.get("any_window_open"):
                alerts.append({"level": "warning", "title": "Window Open", "detail": f"A window was open at the last parked reading{as_of}."})
            if parked and latest.get("all_locked") is False:
                alerts.append({"level": "danger", "title": "Parked Unlocked", "detail": f"Door locks reported unlocked at the last parked reading{as_of}."})
            dust = latest.get("fine_dust_pm")
            if dust is not None and dust >= int(settings["high_dust_alert"]):
                dust_lvl = latest.get("fine_dust_level")
                dust_lvl_txt = f" (level {dust_lvl})" if (dust_lvl is not None and dust_lvl > 0) else ""
                alerts.append({"level": "warning", "title": "High Cabin Fine Dust", "detail": f"PM reading {dust}{dust_lvl_txt}. Consider closing windows / enabling air purifier."})

        # Maintenance status
        odo = latest.get("odometer_km") if latest else 0.0
        maintenance = []
        for r in conn.execute("SELECT * FROM maintenance_items ORDER BY interval_km ASC, item_name ASC").fetchall():
            md = dict(r)
            interval_km = md["interval_km"]
            if interval_km > 0 and odo is not None:
                due_at = (md["last_service_km"] or 0.0) + interval_km
                rem = round(due_at - odo, 1)
                pct = round(max(0.0, min(100.0, ((odo - (md["last_service_km"] or 0.0)) / interval_km) * 100.0)), 1)
                status = "overdue" if rem <= 0 else ("due_soon" if rem <= 1000 else "ok")
            else:
                due_at, rem, pct, status = None, None, 0.0, "ok"
            maintenance.append({
                "item_name": md["item_name"],
                "enabled": bool(md["enabled"]),
                "interval_km": interval_km,
                "interval_months": md["interval_months"],
                "last_service_km": md["last_service_km"] or 0.0,
                "next_due_km": due_at,
                "remaining_km": rem,
                "progress_pct": pct,
                "status": status,
            })
            if status in ("overdue", "due_soon") and md["enabled"]:
                alerts.append({
                    "level": "danger" if status == "overdue" else "warning",
                    "title": f"Service: {md['item_name']}",
                    "detail": f"{'Overdue by ' + str(abs(rem)) if rem < 0 else 'Due in ' + str(rem)} km (interval {interval_km} km).",
                })

        active_j = next((j for j in journeys if j["status"] == "active"), None)
        if active_j is not None:
            gap_min = int(settings.get("journey_gap_min") or DEFAULT_SETTINGS["journey_gap_min"])
            end_dt = _parse_dt(active_j.get("end_time") or active_j.get("start_time"))
            latest_act = classify_activity(latest) if latest else "unknown"
            age_s = (datetime.now(IST) - end_dt).total_seconds() if end_dt else float("inf")
            if latest_act in ("parked", "sleeping") or not 0 <= age_s <= gap_min * 60:
                active_j = None

        return {
            "total_snapshots": conn.execute("SELECT count(*) FROM telemetry_snapshots").fetchone()[0],
            "total_journeys": len(journeys),
            "active_journey": active_j,
            "total_trip_km": total_trip_km,
            "total_trip_min": total_trip_min,
            "avg_trip_kml": avg_trip_kml,
            "since_refuel_km": since_refuel_km,
            "since_refuel_fuel_used_pct": fuel_used_pct,
            "since_refuel_liters_est": liters_used_est,
            "fuel_remaining_l_est": fuel_remaining_l,
            "refuel_count": len(refuels),
            "last_refuel": last_refuel,
            "true_avg_kml": round(distance / litres, 2) if litres else None,
            "avg_cost_per_km": round(sum(r["cycle_cost_inr"] for r in priced) / priced_km, 2) if priced_km else None,
            "total_fuel_spend_inr": round(total_spend, 2),
            "parked_drain_pct": parked_drain_pct,
            "parked_hours": parked_hours,
            "parked_drain_per_day_pct": drain_per_day,
            "alerts": alerts,
            "maintenance": maintenance,
        }

    def get_dashboard_payload(self, limit_snapshots: int = 300, include_raw: bool = False, tank_capacity_override: Optional[float] = None, light: bool = False) -> Dict[str, Any]:
        cols = "*" if include_raw else _SNAP_BASE_COLS
        with self._lock, self._connect() as conn:
            settings = self._read_settings(conn)
            if light and limit_snapshots > 0:
                all_rows = conn.execute(
                    f"SELECT {cols} FROM telemetry_snapshots ORDER BY vehicle_time DESC LIMIT ?",
                    (limit_snapshots,),
                ).fetchall()
                all_rows.reverse()
            elif limit_snapshots > 0:
                # Cap history window to 2500 rows for dashboard reads so large Turso tables never OOM serverless workers.
                cap = max(limit_snapshots, 2500)
                all_rows = conn.execute(
                    f"SELECT {cols} FROM telemetry_snapshots ORDER BY vehicle_time DESC LIMIT ?",
                    (cap,),
                ).fetchall()
                all_rows.reverse()
            else:
                all_rows = conn.execute(f"SELECT {cols} FROM telemetry_snapshots ORDER BY vehicle_time ASC").fetchall()
            all_snaps = [self._row_to_snapshot_dict(r, include_raw=include_raw) for r in all_rows]

            # 3-sample rolling median smoothing for fuel_pct (removes uphill/turn tank slosh; raw fuel_pct preserved!)
            for idx, s in enumerate(all_snaps):
                win = [
                    all_snaps[j]["fuel_pct"]
                    for j in range(max(0, idx - 1), min(len(all_snaps), idx + 2))
                    if all_snaps[j].get("fuel_pct") is not None
                ]
                s["fuel_pct_smoothed"] = sorted(win)[len(win) // 2] if win else s.get("fuel_pct")

            journeys = []
            for r in conn.execute("SELECT * FROM journeys ORDER BY start_time DESC").fetchall():
                jd = dict(r)
                jd["driving_modes"] = json.loads(jd.pop("driving_modes_json") or "[]")
                expire_active(jd, float(settings["journey_gap_min"]))
                journeys.append(jd)

            refuels = [
                dict(r) for r in conn.execute(
                    "SELECT * FROM refuel_events WHERE deleted_at IS NULL AND COALESCE(status, 'confirmed') = 'confirmed' ORDER BY event_time DESC, COALESCE(odometer_km,0) DESC, id DESC"
                ).fetchall()
            ]
            events = [
                dict(r) for r in conn.execute(
                    "SELECT id, event_time, event_type, severity, message FROM events_log ORDER BY event_time DESC, id DESC LIMIT 120"
                ).fetchall()
            ]
            # Each source is already vehicle-only. Use the same newest trusted
            # point everywhere, including restored stores with partial history.
            cutoff = "datetime(location_time) <= datetime('now','+335 minutes')"
            valid = "lat BETWEEN -90 AND 90 AND lon BETWEEN -180 AND 180"
            fields = "location_time, lat, lon, alt_m, heading_deg, gps_speed_kmh"
            recent_points = [dict(r) for r in conn.execute(
                f"SELECT {fields}, odometer_km, journey_id, point_source FROM location_points "
                f"WHERE point_source='vehicle' AND {cutoff} AND {valid} ORDER BY location_time DESC LIMIT 200"
            ).fetchall()]
            recent_points.reverse()
            vehicle_fix = conn.execute(
                f"SELECT {fields} FROM telemetry_snapshots WHERE {valid} AND {cutoff} "
                "ORDER BY location_time DESC LIMIT 1"
            ).fetchone()
            snap_time = _parse_dt(vehicle_fix["location_time"]) if vehicle_fix else None
            waypoint_time = _parse_dt(recent_points[-1]["location_time"]) if recent_points else None
            if snap_time and (not waypoint_time or snap_time > waypoint_time):
                recent_points.append(dict(vehicle_fix, point_source="vehicle"))
            recent_points = recent_points[-200:]
            latest_snap = dict(all_snaps[-1]) if all_snaps else None
            if latest_snap is not None:
                raw_row = conn.execute(
                    "SELECT raw_vehicle_json FROM telemetry_snapshots WHERE id = ?",
                    (latest_snap["id"],),
                ).fetchone()
                latest_snap.update(_extract_climate_extras(raw_row["raw_vehicle_json"] if raw_row else None))
                fix = recent_points[-1] if recent_points else {}
                for key in fields.split(", "):
                    latest_snap[key] = fix.get(key)
                latest_snap["location_source"] = "vehicle" if fix else None

            analytics = self._compute_analytics(conn, all_snaps, journeys, refuels, settings, tank_capacity_override=tank_capacity_override)
            vehicle_meta = self._get_meta(conn, "vehicle_meta", {
                "name": "Venue",
                "model": "Venue HX8",
                "engine_type": "ICE",
                "ccs2_support": True,
            })
            poller_meta = {
                "last_poll_at": self._get_meta(conn, "last_poll_at"),
                "last_error": safe_poll_error(self._get_meta(conn, "last_error", "")),
                "last_force_at": self._get_meta(conn, "last_force_at"),
                "tripinfo_available": self._get_meta(conn, "tripinfo_available", False),
            }

            snaps_slice = all_snaps[-limit_snapshots:] if limit_snapshots > 0 else all_snaps

        return {
            "vehicle": vehicle_meta,
            "server_time": _now_ist_str(),
            "settings": settings,
            "poller": poller_meta,
            "latest": latest_snap,
            "analytics": analytics,
            "journeys": journeys,
            "refuels": refuels,
            "events": events,
            "recent_points": recent_points,
            "snapshots": snaps_slice,
        }

    def get_snapshot_raw(self, snapshot_id: int) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            r = conn.execute("SELECT * FROM telemetry_snapshots WHERE id = ?", (snapshot_id,)).fetchone()
            return self._row_to_snapshot_dict(r, include_raw=True) if r else None

    def export_csv(self, kind: str = "snapshots", vehicle_id: Optional[int] = None, *, private=False) -> str:
        buf = io.StringIO()
        with self._lock, self._connect() as conn:
            if kind == "journeys":
                rows = [dict(r) for r in conn.execute("SELECT * FROM journeys ORDER BY start_time DESC").fetchall()]
                fields = [
                    "id", "start_time", "end_time", "status", "label", "distance_km", "duration_min",
                    "start_odo_km", "end_odo_km", "start_fuel_pct", "end_fuel_pct", "fuel_used_l_est",
                    "trip_avg_kml", "avg_speed_kmh", "max_speed_kmh", "start_battery_pct",
                    "end_battery_pct", "max_fine_dust", "notes",
                ]
            elif kind == "refuels":
                sql = "SELECT * FROM refuel_events WHERE deleted_at IS NULL AND COALESCE(status, 'confirmed') = 'confirmed'"
                params: tuple = ()
                if vehicle_id is not None:
                    sql += " AND COALESCE(vehicle_id, 1) = ?"
                    params = (int(vehicle_id),)
                sql += " ORDER BY event_time DESC"
                rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
                if private:
                    for row in rows:
                        for field in ("lat", "lon", "station", "city", "notes"):
                            row[field] = None
                fields = [
                    "id", "vehicle_id", "event_time", "source", "odometer_km", "fuel_before_pct",
                    "fuel_after_pct", "added_pct", "liters_actual", "cost_inr", "discount",
                    "price_per_l", "full_tank", "missed_prev", "fuel_type", "station", "city",
                    "lat", "lon", "weather_temp_c", "notes",
                ]
            else:
                rows = [
                    dict(r) for r in conn.execute(
                        "SELECT id, vehicle_time, fetched_at, source, odometer_km, fuel_pct, range_km, "
                        "avg_drive_kml, avg_refuel_kml, avg_accum_kml, battery_12v_pct, sleep_mode, "
                        "ignition1, driving_mode, wheel_speed_kmh, fine_dust_pm, fine_dust_level, "
                        "hvac_temp_c, hvac_blower, doors_ok, all_locked, lat, lon, location_time "
                        "FROM telemetry_snapshots ORDER BY vehicle_time DESC"
                    ).fetchall()
                ]
                fields = list(rows[0].keys()) if rows else [
                    "id", "vehicle_time", "odometer_km", "fuel_pct", "range_km", "battery_12v_pct"
                ]
        writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(_sanitize_csv_rows(rows))
        return buf.getvalue()

    def export_journey_gpx(self, journey_id: int) -> Optional[str]:
        detail = self.get_journey_detail(journey_id)
        if not detail or len(detail["points"]) < 2:
            return None
        name = saxutils.escape(detail.get("label") or f"Venue Journey {journey_id} ({detail['start_time']})")
        trkpts = []
        for p in detail["points"]:
            ele = f"<ele>{p['alt_m']}</ele>" if p.get("alt_m") is not None else ""
            raw_ts = str(p["location_time"] or "").strip()
            ts = raw_ts.replace(" ", "T")
            if ts and not re.search(r"(?:Z|[+-]\d{2}:\d{2})$", ts, re.IGNORECASE):
                ts += "+05:30"
            trkpts.append(f'      <trkpt lat="{p["lat"]}" lon="{p["lon"]}">{ele}<time>{ts}</time></trkpt>')
        body = "\n".join(trkpts)
        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<gpx version="1.1" creator="Hyundai Venue HX8 Telemetry">\n'
            f'  <trk><name>{name}</name><trkseg>\n{body}\n  </trkseg></trk>\n'
            '</gpx>\n'
        )

    def _sync_json_mirror(self) -> None:
        if not self.json_mirror_path:
            return
        try:
            with self._lock, self._connect() as conn:
                snaps = [
                    self._row_to_snapshot_dict(r, include_raw=False)
                    for r in conn.execute(f"SELECT {_SNAP_BASE_COLS} FROM telemetry_snapshots ORDER BY vehicle_time ASC").fetchall()
                ]
                journeys = [dict(r) for r in conn.execute("SELECT * FROM journeys ORDER BY start_time DESC").fetchall()]
                refuels = [
                    dict(r) for r in conn.execute(
                        "SELECT * FROM refuel_events WHERE deleted_at IS NULL AND COALESCE(status, 'confirmed') = 'confirmed' ORDER BY event_time DESC"
                    ).fetchall()
                ]
                payload = {
                    "vehicle": "Hyundai Venue HX8 (CCS2)",
                    "exported_at": _now_ist_str(),
                    "snapshots": snaps,
                    "journeys": journeys,
                    "refuels": refuels,
                }
            self.json_mirror_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.json_mirror_path.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp_path.replace(self.json_mirror_path)
        except OSError:
            pass

    def record_external_gps_point(self, lat: float, lon: float, alt_m: Optional[float] = None, speed_kmh: Optional[float] = None, heading_deg: Optional[float] = None, timestamp: Optional[str] = None) -> Dict[str, Any]:
        """Record a live GPS breadcrumb pushed from a phone/companion app (0% car 12V drain!)."""
        if timestamp not in (None, ""):
            raw_ts = str(timestamp).strip()
            if len(raw_ts) < 19 or raw_ts[10] not in ("T", " "):
                raise ValueError("A full GPS date and time is required.")
            try:
                dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                dt = dt.astimezone(IST) if dt.tzinfo else dt.replace(tzinfo=IST)
            except (ValueError, OverflowError):
                raise ValueError("Invalid GPS timestamp.") from None
            if dt > datetime.now(IST) + timedelta(minutes=10):
                raise ValueError("timestamp cannot be in the future.")
            loc_time = dt.strftime(FMT)
        else:
            loc_time = _now_ist_str()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO legacy_phone_points
                   (location_time, lat, lon, alt_m, heading_deg, gps_speed_kmh) VALUES (?, ?, ?, ?, ?, ?)""",
                (loc_time, round(float(lat), 6), round(float(lon), 6), alt_m, heading_deg, speed_kmh),
            )
            inserted = cur.rowcount > 0
        return {"ok": True, "source": "phone", "location_time": loc_time, "inserted": inserted}

    def maybe_rotate_daily_backup(self, keep_days: int = 30) -> Optional[str]:
        """Create a safe online SQLite backup once per calendar day and prune old backups."""
        from db_manager import is_turso_enabled
        if is_turso_enabled():
            return None
        backups_dir = self.db_path.parent / "backups" / "daily"
        backups_dir.mkdir(parents=True, exist_ok=True)
        today_name = f"telemetry_{datetime.now(IST).strftime('%Y-%m-%d')}.db"
        target = backups_dir / today_name
        if target.exists():
            return None
        try:
            src = sqlite3.connect(self.db_path)
            dst = sqlite3.connect(target)
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
            # Prune beyond keep_days
            files = sorted(backups_dir.glob("telemetry_*.db"), reverse=True)
            for old in files[keep_days:]:
                try:
                    old.unlink()
                except OSError:
                    pass
            return str(target)
        except Exception:
            return None
