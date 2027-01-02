"""
Fuelio Free + Pro companion store sharing the same SQLite database as TelemetryStore.

Provides:
- Multi-vehicle management (configurable default vehicle via environment variables)
- Exact Fuelio fuel consumption math (full, partial, missed previous, first full after missed)
- Receipt/photo attachments (stored locally in data/uploads/)
- Cost & Income Log (Pro) with Fuelio categories, repeat rules & TCO
- Reminders (Pro) unified across custom, recurring costs & Hyundai maintenance
- Visited & Favorite Petrol Stations directory
- 12 Fuelio Period presets, Trends, Weekly/Monthly Trip Reports (Pro), Year in Review
- Manual & Fuelio Trip Log integration alongside live Bluelink journeys
"""

from __future__ import annotations
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any, Dict, List, Optional, Tuple
import uuid

from config import DEFAULT_SETTINGS
from db_manager import write_once, connect_sqlite, get_db_lock
from fuelio_importer import fuel_type_label, parse_fuelio_csv
from telemetry_store import matching_fill
from trip_rules import EDIT_FIELDS, check_coordinates, check_revision, expire_active, timed, trip_times, TripConflict

logger = logging.getLogger("venue_hub")


def fuel_time(value):
    if not re.fullmatch(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:\d\d)?", value):
        raise ValueError("Use YYYY-MM-DD HH:MM for the fill time.")
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    local = dt.astimezone(IST) if dt.tzinfo else dt.replace(tzinfo=IST)
    if local > _now_ist() + timedelta(minutes=5):
        raise ValueError("Fill time cannot be in the future.")
    return local.strftime("%Y-%m-%d %H:%M:%S")


def validate_purchase(liters, cost, price):
    if cost is None and liters is None:
        raise ValueError("Provide litres or total cost.")
    for value in (liters, cost, price):
        if value is not None and (not math.isfinite(value) or value < 0):
            raise ValueError("Invalid purchase amount.")
    if liters == 0 or price == 0:
        raise ValueError("Volume and price must be positive.")
    # Allow half a display unit of rounding on both two-decimal inputs.
    if liters and price and cost is not None and abs(liters * price - cost) > .01 + .005 * (price + liters):
        raise ValueError("Total before discount must match litres times unit price.")


def validate_odometer(conn, vid, stamp, odo, skip=None):
    if odo is None or odo < 0 or not math.isfinite(odo):
        raise ValueError("A valid odometer reading is required.")
    bad = conn.execute("""SELECT 1 FROM refuel_events WHERE COALESCE(vehicle_id,1)=?
        AND deleted_at IS NULL AND COALESCE(status,'confirmed')='confirmed' AND id<>?
        AND ((event_time<? AND odometer_km>?) OR (event_time>? AND odometer_km<?)) LIMIT 1""",
        (vid, skip or -1, stamp, odo, stamp, odo)).fetchone()
    if bad:
        raise ValueError("Odometer conflicts with an earlier or later fill.")


def _opt_nonneg(payload: Dict[str, Any], key: str) -> Optional[float]:
    val = payload.get(key)
    if val in (None, ""):
        return None
    f = float(val)
    if not math.isfinite(f) or f < 0:
        raise ValueError(f"{key} must be a non-negative finite number.")
    return f


def _opt_coord(payload: Dict[str, Any], key: str, lo: float, hi: float) -> Optional[float]:
    val = payload.get(key)
    if val in (None, ""):
        return None
    f = float(val)
    if not math.isfinite(f) or not (lo <= f <= hi):
        raise ValueError(f"{key} must be a finite number between {lo} and {hi}.")
    return f


def _csv_safe(val: Any) -> Any:
    if isinstance(val, str) and val and val[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + val
    return val

from time_utils import FMT, IST, now_ist as _now_ist, now_ist_str as _now_str, parse_dt as _parse_dt

PERIOD_CHOICES = [
    ("all", "All time"),
    ("ytd", "Year-To-Date"),
    ("prev_year", "Previous year"),
    ("this_month", "This month"),
    ("prev_month", "Previous month"),
    ("30d", "Last 30 days"),
    ("3m", "Last 3 months"),
    ("6m", "Last 6 months"),
    ("12m", "Last 12 months"),
    ("today", "Today"),
    ("yesterday", "Yesterday"),
    ("since_fill", "Since last fill-up"),
]

DEFAULT_COST_CATEGORIES = [
    (1, "Service", 1, "#9E9E9E"),
    (2, "Maintenance", 2, "#FFC107"),
    (3, "Insurance", 3, "#64748B"),
    (4, "Registration", 4, "#E91E63"),
    (5, "Parking", 5, "#38BDF8"),
    (6, "Wash", 6, "#22D3EE"),
    (7, "Tolls", 7, "#818CF8"),
    (8, "Tickets/Fines", 8, "#F87171"),
    (9, "Tuning", 9, "#B71C1C"),
]

DEFAULT_TRIP_CATEGORIES = [
    (1, "Private"),
    (2, "Work"),
]



def _ensure_column(conn: sqlite3.Connection, table: str, col: str, ddl: str) -> None:
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if col not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


def _period_bounds(period: str, last_fill_time: Optional[str]) -> Tuple[Optional[datetime], Optional[datetime]]:
    now = _now_ist()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "today":
        return today_start, now
    if period == "yesterday":
        return today_start - timedelta(days=1), today_start - timedelta(seconds=1)
    if period == "this_month":
        return today_start.replace(day=1), now
    if period == "prev_month":
        first_this = today_start.replace(day=1)
        last_prev = first_this - timedelta(seconds=1)
        return last_prev.replace(day=1, hour=0, minute=0, second=0, microsecond=0), last_prev
    if period == "ytd":
        return today_start.replace(month=1, day=1), now
    if period == "prev_year":
        return today_start.replace(year=now.year - 1, month=1, day=1), today_start.replace(year=now.year, month=1, day=1) - timedelta(seconds=1)
    if period == "30d":
        return now - timedelta(days=30), now
    if period == "3m":
        return now - timedelta(days=90), now
    if period == "6m":
        return now - timedelta(days=182), now
    if period == "12m":
        return now - timedelta(days=365), now
    if period == "since_fill":
        return _parse_dt(last_fill_time), now
    return None, None


class FuelioStore:
    def __init__(self, db_path: Path, seed_csv_path: Optional[Path] = None) -> None:
        self.db_path = db_path
        self.uploads_dir = db_path.parent / "uploads"
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        self.seed_csv_path = seed_csv_path
        self._lock = get_db_lock(self.db_path)
        self._init_schema()
        if self.seed_csv_path and self.seed_csv_path.exists():
            self._auto_import_seed()

    def _connect(self) -> sqlite3.Connection:
        return connect_sqlite(self.db_path, timeout=20.0)

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS vehicles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    make TEXT DEFAULT 'Hyundai',
                    model TEXT DEFAULT 'Venue HX8',
                    year INTEGER DEFAULT 2026,
                    plate TEXT DEFAULT '',
                    tank_capacity_l REAL DEFAULT 45.0,
                    fuel_type_default TEXT DEFAULT 'Petrol',
                    insurance TEXT DEFAULT '',
                    description TEXT DEFAULT '',
                    is_active INTEGER DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS cost_categories (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL UNIQUE,
                    priority INTEGER DEFAULT 10,
                    color TEXT DEFAULT '#64748B'
                );

                CREATE TABLE IF NOT EXISTS costs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    vehicle_id INTEGER DEFAULT 1,
                    title TEXT NOT NULL,
                    event_time TEXT NOT NULL,
                    odometer_km REAL,
                    category_id INTEGER DEFAULT 1,
                    amount REAL NOT NULL DEFAULT 0.0,
                    is_income INTEGER DEFAULT 0,
                    notes TEXT,
                    repeat_odo INTEGER DEFAULT 0,
                    repeat_months INTEGER DEFAULT 0,
                    remind_odo REAL,
                    remind_date TEXT,
                    external_guid TEXT UNIQUE
                );

                CREATE TABLE IF NOT EXISTS trip_categories (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL UNIQUE,
                    guid TEXT
                );

                CREATE TABLE IF NOT EXISTS reminders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    vehicle_id INTEGER DEFAULT 1,
                    title TEXT NOT NULL,
                    category TEXT DEFAULT 'Service',
                    due_odo_km REAL,
                    due_date TEXT,
                    repeat_km INTEGER DEFAULT 0,
                    repeat_months INTEGER DEFAULT 0,
                    completed INTEGER DEFAULT 0,
                    notes TEXT,
                    created_at TEXT
                );

                CREATE TABLE IF NOT EXISTS fav_stations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    brand TEXT,
                    lat REAL,
                    lon REAL,
                    address TEXT,
                    notes TEXT,
                    last_price_l REAL,
                    created_at TEXT
                );

                CREATE TABLE IF NOT EXISTS attachments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    target_type TEXT NOT NULL,
                    target_id INTEGER NOT NULL,
                    filename TEXT NOT NULL,
                    original_name TEXT,
                    mime_type TEXT,
                    created_at TEXT
                );

                CREATE TABLE IF NOT EXISTS geofences (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    lat REAL NOT NULL,
                    lon REAL NOT NULL,
                    radius_m INTEGER DEFAULT 250,
                    category TEXT DEFAULT 'place',
                    created_at TEXT
                );
                """
            )

            # Safe migrations on existing telemetry_store tables
            refuel_cols = {
                "vehicle_id": "INTEGER DEFAULT 1",
                "full_tank": "INTEGER DEFAULT 1",
                "missed_prev": "INTEGER DEFAULT 0",
                "fuel_type": "TEXT DEFAULT 'Petrol'",
                "fuel_type_code": "TEXT DEFAULT '106'",
                "discount": "REAL DEFAULT 0.0",
                "tank_before_pct": "INTEGER",
                "lat": "REAL",
                "lon": "REAL",
                "city": "TEXT",
                "weather_temp_c": "REAL",
                "weather_desc": "TEXT",
                "exclude_distance": "REAL DEFAULT 0.0",
                "fuelio_uid": "TEXT",
                "station_id": "INTEGER",
                "status": "TEXT DEFAULT 'confirmed'",
                "range_before_km": "INTEGER",
                "range_after_km": "INTEGER",
            }
            for col, ddl in refuel_cols.items():
                _ensure_column(conn, "refuel_events", col, ddl)

            journey_cols = {
                "vehicle_id": "INTEGER DEFAULT 1",
                "source": "TEXT DEFAULT 'bluelink'",
                "title": "TEXT",
                "start_name": "TEXT",
                "end_name": "TEXT",
                "trip_cost": "REAL",
                "trip_cost_km": "REAL",
                "category_id": "INTEGER",
                "external_guid": "TEXT",
            }
            for col, ddl in journey_cols.items():
                _ensure_column(conn, "journeys", col, ddl)

            # Dedicated external_trips table so Bluelink rebuild_journeys() NEVER wipes Fuelio/manual trips!
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS external_trips (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    vehicle_id INTEGER DEFAULT 1,
                    source TEXT NOT NULL DEFAULT 'fuelio',
                    title TEXT,
                    label TEXT,
                    notes TEXT,
                    start_name TEXT,
                    start_lat REAL,
                    start_lon REAL,
                    start_time TEXT NOT NULL,
                    start_odo_km REAL,
                    end_name TEXT,
                    end_lat REAL,
                    end_lon REAL,
                    end_time TEXT NOT NULL,
                    end_odo_km REAL,
                    distance_km REAL DEFAULT 0.0,
                    duration_min REAL DEFAULT 0.0,
                    avg_speed_kmh REAL,
                    max_speed_kmh REAL,
                    trip_cost REAL DEFAULT 0.0,
                    trip_cost_km REAL DEFAULT 0.0,
                    category_id INTEGER,
                    external_guid TEXT UNIQUE
                )
                """
            )

            # Seed default cost categories & trip categories
            for cid, name, prio, color in DEFAULT_COST_CATEGORIES:
                conn.execute(
                    "INSERT OR IGNORE INTO cost_categories (id, name, priority, color) VALUES (?, ?, ?, ?)",
                    (cid, name, prio, color),
                )
            for cid, name in DEFAULT_TRIP_CATEGORIES:
                conn.execute(
                    "INSERT OR IGNORE INTO trip_categories (id, name) VALUES (?, ?)",
                    (cid, name),
                )

            # Ensure at least one vehicle exists (no personal plate hardcoded)
            if conn.execute("SELECT COUNT(*) AS c FROM vehicles").fetchone()["c"] == 0:
                conn.execute(
                    "INSERT INTO vehicles (name, make, model, year, plate, tank_capacity_l, fuel_type_default, is_active) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'Petrol', 1)",
                    (
                        os.environ.get("DEFAULT_VEHICLE_NAME", "My Vehicle"),
                        os.environ.get("DEFAULT_VEHICLE_MAKE", "Hyundai"),
                        os.environ.get("DEFAULT_VEHICLE_MODEL", "HX8"),
                        int(os.environ.get("DEFAULT_VEHICLE_YEAR", "2026")),
                        os.environ.get("DEFAULT_VEHICLE_PLATE", ""),
                        float(os.environ.get("TANK_CAPACITY_LITERS", "45.0")),
                    ),
                )

    def _auto_import_seed(self) -> None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM app_meta WHERE key = 'fuelio_seed_imported'").fetchone()
            if row and row["value"] in ("true", "1"):
                return
        try:
            text = self.seed_csv_path.read_text(encoding="utf-8")
            res = self.import_fuelio_csv(text)
            with self._lock, self._connect() as conn:
                conn.execute(
                    "INSERT INTO app_meta (key, value) VALUES ('fuelio_seed_imported', 'true') "
                    "ON CONFLICT(key) DO UPDATE SET value = 'true'"
                )
                conn.execute(
                    "INSERT OR IGNORE INTO events_log (event_time, event_type, severity, message, dedupe_key) "
                    "VALUES (?, 'fuelio_import', 'success', ?, 'fuelio_seed_done')",
                    (
                        _now_str(),
                        f"Imported vehicle history backup: {res['refuels_imported']} fill-ups, {res['trips_imported']} trips, {res['costs_imported']} costs.",
                    ),
                )
        except Exception as exc:
            logger.warning("Auto-import of Fuelio seed CSV failed: %s", exc)

    def import_fuelio_csv(self, csv_text: str, vehicle_id: int = 1, *, preview=False) -> Dict[str, Any]:
        parsed = parse_fuelio_csv(csv_text)
        counts = {
            "vehicles_updated": 0,
            "refuels_imported": 0,
            "trips_imported": 0,
            "costs_imported": 0,
            "stations_imported": 0,
        }
        with self._lock, self._connect() as conn:
            car = conn.execute("SELECT tank_capacity_l FROM vehicles WHERE id=?", (vehicle_id,)).fetchone()
            if not car:
                raise ValueError("Select an existing vehicle.")
            if not any(parsed[k] for k in ("logs", "trips", "costs", "fav_stations")):
                raise ValueError("No recognised history sections.")
            # History imports never overwrite vehicle profiles.
            counts["duplicates"] = 0
            statements = []
            counters = []

            def stage(counter, sql, params):
                statements.append((sql, params))
                counters.append(counter)

            for cat in parsed["cost_categories"]:
                color = cat["color"] if cat["color"] and cat["color"].lower() != "#000000" else "#64748B"
                stage(None,
                    "INSERT INTO cost_categories (id, name, priority, color) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(id) DO NOTHING",
                    (cat["id"], cat["name"], cat["priority"], color),
                )

            for tc in parsed["trip_categories"]:
                stage(None,
                    "INSERT INTO trip_categories (id, name, guid) VALUES (?, ?, ?) "
                    "ON CONFLICT(id) DO NOTHING",
                    (tc["id"], tc["name"], tc.get("guid")),
                )

            existing = conn.execute(
                "SELECT * FROM refuel_events WHERE COALESCE(vehicle_id,1)=?", (vehicle_id,)
            ).fetchall()
            by_reading = {(r["event_time"], r["odometer_km"]): r for r in existing}
            by_uid = {r["fuelio_uid"]: r for r in existing if r["fuelio_uid"]}
            timeline = [(r["event_time"], r["odometer_km"]) for r in existing
                        if not r["deleted_at"] and r["status"] == "confirmed" and r["odometer_km"] is not None]
            for index, log in enumerate(parsed["logs"], 1):
                try:
                    stamp = log["event_time"] = fuel_time(log["event_time"])
                    odo = log["odometer_km"]
                    validate_purchase(log["liters_actual"], log["cost_inr"], log["price_per_l"])
                    if odo < 0 or not math.isfinite(odo):
                        raise ValueError("Invalid odometer.")
                    # Allow up to 10% filler-neck margin above nominal tank capacity for real brim-fills.
                    if car[0] and (log["liters_actual"] or 0) > car[0] * 1.10:
                        raise ValueError("Volume exceeds tank capacity.")
                    lat, lon = log["lat"], log["lon"]
                    if (lat is None) != (lon is None) or (lat is not None and not (-90 <= lat <= 90 and -180 <= lon <= 180)):
                        raise ValueError("Invalid coordinates.")
                except ValueError as exc:
                    raise ValueError(f"Fill {index}: {exc}") from exc
                dup = by_reading.get((stamp, odo)) or by_uid.get(log["fuelio_uid"])
                if dup:
                    if dup["deleted_at"] or dup["status"] != "confirmed" or any(
                        dup[k] != log[k] for k in ("event_time", "odometer_km", "liters_actual", "cost_inr", "full_tank", "missed_prev")
                    ):
                        raise ValueError("Conflicting fill in import. Review existing and deleted fills.")
                    counts["duplicates"] += 1
                    continue
                pending = dict(log, status="confirmed", deleted_at=None)
                by_reading[(stamp, odo)] = pending
                if log["fuelio_uid"]:
                    by_uid[log["fuelio_uid"]] = pending
                timeline.append((stamp, odo))
                stage("refuels_imported",
                    """
                    INSERT INTO refuel_events (
                        vehicle_id, event_time, source, source_snapshot_time, odometer_km,
                        liters_actual, cost_inr, price_per_l, full_tank, missed_prev,
                        fuel_type, fuel_type_code, lat, lon, city, station, notes,
                        weather_temp_c, exclude_distance, fuelio_uid
                    ) VALUES (?, ?, 'fuelio', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        vehicle_id, stamp, f"fuelio:{vehicle_id}:{stamp}:{odo}", odo,
                        log["liters_actual"], log["cost_inr"], log["price_per_l"], log["full_tank"],
                        log["missed_prev"], log["fuel_type"], log["fuel_type_code"], log["lat"], log["lon"],
                        log["city"], log["station"], log["notes"], log["weather_temp_c"],
                        log["exclude_distance"], log["fuelio_uid"],
                    ),
                )
            ordered = sorted(timeline)
            if any(b[1] < a[1] for a, b in zip(ordered, ordered[1:])):
                raise ValueError("Odometer decreases in the combined history.")

            for c in parsed["costs"]:
                guid = c.get("external_guid") or f"fcost:{c['event_time']}:{c['title']}"
                stage("costs_imported",
                    """
                    INSERT OR IGNORE INTO costs (
                        vehicle_id, title, event_time, odometer_km, category_id, amount, is_income,
                        notes, repeat_odo, repeat_months, remind_odo, remind_date, external_guid
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        vehicle_id, c["title"], c["event_time"], c["odometer_km"], c["category_id"],
                        c["amount"], int(c["is_income"]), c["notes"], c["repeat_odo"], c["repeat_months"],
                        c["remind_odo"], c["remind_date"], guid,
                    ),
                )

            for t in parsed["trips"]:
                guid = t.get("external_guid") or f"ftrip:{t['start_time']}:{t['distance_km']}"
                stage("trips_imported",
                    """
                    INSERT OR IGNORE INTO external_trips (
                        vehicle_id, source, title, start_name, start_lat, start_lon, start_time,
                        start_odo_km, end_name, end_lat, end_lon, end_time, end_odo_km,
                        distance_km, duration_min, avg_speed_kmh, max_speed_kmh,
                        trip_cost, trip_cost_km, category_id, notes, external_guid
                    ) VALUES (?, 'fuelio', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        vehicle_id, t["title"], t["start_name"], t["start_lat"], t["start_lon"], t["start_time"],
                        t["start_odo_km"], t["end_name"], t["end_lat"], t["end_lon"], t["end_time"],
                        t["end_odo_km"], t["distance_km"], t["duration_min"], t["avg_speed_kmh"],
                        t["max_speed_kmh"], t["trip_cost"], t["trip_cost_km"], t["category_id"],
                        t["notes"], guid,
                    ),
                )

            for s in parsed["fav_stations"]:
                dup = conn.execute(
                    "SELECT id FROM fav_stations WHERE name = ? AND ABS(lat - ?) < 0.001",
                    (s["name"], s["lat"]),
                ).fetchone()
                if dup:
                    continue
                stage("stations_imported",
                    "INSERT INTO fav_stations (name, brand, lat, lon, notes, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (s["name"], s.get("brand"), s["lat"], s["lon"], s.get("description"), _now_str()),
                )

            if preview:
                for name in counters:
                    if name:
                        counts[name] += 1
                return counts
            if hasattr(conn, "execute_batch"):
                results = conn.execute_batch(statements)
                changes = [item["affected_row_count"] for item in results]
            else:
                changes = [conn.execute(sql, args).rowcount for sql, args in statements]
            for name, changed in zip(counters, changes):
                if name:
                    counts[name] += changed
        return counts

    # ------------------------------------------------------------------
    # Exact Fuelio consumption math & enriched refuel list
    # ------------------------------------------------------------------
    def _compute_refuel_rows(self, conn: sqlite3.Connection, vehicle_id: Optional[int] = None) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM refuel_events WHERE deleted_at IS NULL AND COALESCE(status, 'confirmed') = 'confirmed' "
        params: Tuple[Any, ...] = ()
        if vehicle_id is not None:
            sql += "AND COALESCE(vehicle_id, 1) = ? "
            params = (vehicle_id,)
        sql += "ORDER BY event_time ASC, COALESCE(odometer_km, 0) ASC, id ASC"
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]

        att_map: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
        for a in conn.execute("SELECT id, target_id, filename, original_name, mime_type, created_at FROM attachments WHERE target_type = 'refuel' AND deleted_at IS NULL ORDER BY id ASC").fetchall():
            att_map[a["target_id"]].append(dict(a))

        return self.compute_cycles(rows, att_map)

    @staticmethod
    def compute_cycles(rows, att_map):
        """Input rows in event order. Return newest first, retaining per-car baselines."""
        # Keep a vehicle's cycle contiguous even when the caller wants all vehicles.
        rows.sort(key=lambda r: r.get("vehicle_id") or 1)
        last_full_idx: Optional[int] = None
        partial_liters = 0.0
        partial_cost = 0.0
        prev_was_missed = False

        excluded_km = 0.0
        for i, r in enumerate(rows):
            first = i == 0 or (rows[i - 1].get("vehicle_id") or 1) != (r.get("vehicle_id") or 1)
            if first:
                last_full_idx = None
                partial_liters = partial_cost = excluded_km = 0.0
                prev_was_missed = False
            full_flag = r.get("full_tank")
            if full_flag is None:
                full_flag = 1
            missed = bool(r.get("missed_prev"))
            odo = r.get("odometer_km")
            liters = r.get("liters_actual")
            r["full_tank"] = int(full_flag)
            r["missed_prev"] = missed
            r["fuel_type"] = r.get("fuel_type") or fuel_type_label(r.get("fuel_type_code") or "106")
            r["attachments"] = att_map.get(r["id"], [])

            if r.get("price_per_l") is None and r.get("cost_inr") and liters:
                r["price_per_l"] = round(r["cost_inr"] / liters, 2)
            discount = r.get("discount") or 0.0
            r["effective_cost_inr"] = round((r.get("cost_inr") or 0.0) - discount, 2) if r.get("cost_inr") is not None else None

            if not first and odo is not None and rows[i - 1].get("odometer_km") is not None:
                r["distance_since_prev_km"] = round(max(0.0, odo - rows[i - 1]["odometer_km"] - (r.get("exclude_distance") or 0.0)), 1)
            else:
                r["distance_since_prev_km"] = None

            r["computed_kml"] = None
            r["cycle_distance_km"] = None
            r["status_badge"] = "partial" if full_flag == 0 else "full"

            if first:
                high_water = None
            rollback = odo is not None and high_water is not None and odo < high_water
            if odo is not None:
                high_water = max(odo, high_water or 0)
            if rollback or odo is None or not liters or liters <= 0:
                r["status_badge"] = "invalid_delta" if rollback else "incomplete"
                last_full_idx = None
                partial_liters = partial_cost = excluded_km = 0.0
                continue
            if missed:
                r["status_badge"] = "missed_prev"
                last_full_idx = None
                partial_liters = 0.0
                partial_cost = 0.0
                excluded_km = 0.0
                prev_was_missed = True
                continue

            if full_flag == 1:
                if last_full_idx is None:
                    r["status_badge"] = "first_full_after_missed" if prev_was_missed else "baseline"
                    last_full_idx = i
                    excluded_km = 0.0
                    partial_liters = 0.0
                    partial_cost = 0.0
                    prev_was_missed = False
                else:
                    prev_full = rows[last_full_idx]
                    if odo is not None and prev_full.get("odometer_km") is not None and liters is not None and liters > 0:
                        dist = odo - prev_full["odometer_km"] - excluded_km - (r.get("exclude_distance") or 0.0)
                        total_l = partial_liters + liters
                        cost = r["effective_cost_inr"]
                        total_c = partial_cost + cost if partial_cost is not None and cost is not None else None
                        if dist > 0 and total_l > 0:
                            r["computed_kml"] = round(dist / total_l, 2)
                            r["cycle_start_time"] = prev_full["event_time"]
                            r["cycle_distance_km"] = round(dist, 1)
                            r["cycle_liters"] = round(total_l, 2)
                            r["cycle_cost_inr"] = round(total_c, 2) if total_c is not None else None
                            # The closing purchase belongs to the NEXT drive.
                            used = rows[last_full_idx:i]
                            grades = {x["fuel_type"] for x in used}
                            r["cycle_grade"] = next(iter(grades)) if len(grades) == 1 else None
                            r["cycle_stations"] = list(dict.fromkeys(x.get("station") for x in used))
                            last_full_idx = i
                            excluded_km = 0.0
                            partial_liters = 0.0
                            partial_cost = 0.0
                            prev_was_missed = False
                        else:
                            last_full_idx = None
                            partial_liters = partial_cost = excluded_km = 0.0
                            r["status_badge"] = "invalid_delta"
                    else:
                        r["status_badge"] = "incomplete"
            else:
                if liters is not None and liters > 0:
                    partial_liters += liters
                    excluded_km += r.get("exclude_distance") or 0.0
                    cost = r["effective_cost_inr"]
                    partial_cost = partial_cost + cost if partial_cost is not None and cost is not None else None
                    r["status_badge"] = "partial"
                else:
                    r["status_badge"] = "incomplete"

        rows.sort(key=lambda r: (r["event_time"], r.get("odometer_km") or 0, r["id"]), reverse=True)
        return rows

    def _unified_trips(self, conn: sqlite3.Connection, vehicle_id: Optional[int] = None) -> List[Dict[str, Any]]:
        cat_map = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM trip_categories").fetchall()}
        trips: List[Dict[str, Any]] = []

        setting = conn.execute("SELECT value FROM app_meta WHERE key='setting:journey_gap_min'").fetchone()
        gap = float(setting[0]) if setting else float(DEFAULT_SETTINGS["journey_gap_min"])
        sql_j = "SELECT * FROM journeys "
        params: Tuple[Any, ...] = ()
        if vehicle_id is not None:
            sql_j += "WHERE COALESCE(vehicle_id, 1) = ? "
            params = (vehicle_id,)
        sql_j += "ORDER BY start_time ASC, id ASC"
        for seq_num, r in enumerate(conn.execute(sql_j, params).fetchall(), start=1):
            d = dict(r)
            if d.get("hidden"):
                continue
            expire_active(d, gap)
            quality = d.get("quality") or ("recovered" if d.get("status") == "recovered" else "verified")
            is_gap_like = d.get("status") == "recovered" or quality in ("sparse", "recovered")
            raw_dur = d.get("duration_min")
            dur_val = None if (is_gap_like or raw_dur is None) else round(float(raw_dur), 1)
            trips.append({
                "uid": f"bluelink:{d['id']}",
                "id": d["id"],
                "source": "bluelink",
                "status": d["status"],
                "quality": quality,
                "route_source": d.get("route_source") or "none",
                "is_idle_only": bool(d.get("is_idle_only")),
                "phone_trip_id": d.get("phone_trip_id"),
                "phone_start_time": d.get("phone_start_time"),
                "phone_end_time": d.get("phone_end_time"),
                "hidden": False,
                "title": d.get("label") or d.get("title") or f"Venue Drive #{seq_num}",
                "label": d.get("label"),
                "notes": d.get("notes"),
                "start_name": d.get("start_name"),
                "end_name": d.get("end_name"),
                "start_time": d.get("phone_start_time") or d["start_time"],
                "end_time": d.get("phone_end_time") or d["end_time"],
                "start_odo_km": d.get("start_odo_km"),
                "end_odo_km": d.get("end_odo_km"),
                "distance_km": round(d.get("distance_km") or 0.0, 2),
                "duration_min": dur_val,
                "avg_speed_kmh": None if is_gap_like else d.get("avg_speed_kmh"),
                "max_speed_kmh": None if is_gap_like else d.get("max_speed_kmh"),
                "trip_avg_kml": d.get("trip_avg_kml"),
                "fuel_used_l_est": d.get("fuel_used_l_est"),
                "start_battery_pct": d.get("start_battery_pct"),
                "end_battery_pct": d.get("end_battery_pct"),
                "trip_cost": d.get("trip_cost"),
                "trip_cost_km": d.get("trip_cost_km"),
                "category_id": d.get("category_id"),
                "category_name": cat_map.get(d.get("category_id")) if d.get("category_id") else "Private",
                "start_lat": d.get("start_lat"),
                "start_lon": d.get("start_lon"),
                "end_lat": d.get("end_lat"),
                "end_lon": d.get("end_lon"),
                "point_count": d.get("point_count") or 0,
                "snapshot_count": d.get("snapshot_count") or 0,
            })

        sql_e = "SELECT * FROM external_trips WHERE deleted_at IS NULL "
        if vehicle_id is not None:
            sql_e += "AND COALESCE(vehicle_id, 1) = ? "
        for r in conn.execute(sql_e, params).fetchall():
            d = dict(r)
            trips.append({
                "uid": f"{d['source']}:{d['id']}",
                "id": d["id"],
                "source": d["source"],
                "status": "completed",
                "quality": "verified",
                "route_source": "none",
                "is_idle_only": False,
                "title": d.get("label") or d.get("title") or "Drive",
                "label": d.get("label"),
                "notes": d.get("notes"),
                "start_name": d.get("start_name"),
                "end_name": d.get("end_name"),
                "start_time": d["start_time"],
                "end_time": d["end_time"],
                "start_odo_km": d.get("start_odo_km"),
                "end_odo_km": d.get("end_odo_km"),
                "distance_km": round(d.get("distance_km") or 0.0, 2),
                "duration_min": round(d.get("duration_min") or 0.0, 1),
                "avg_speed_kmh": d.get("avg_speed_kmh"),
                "max_speed_kmh": d.get("max_speed_kmh"),
                "trip_avg_kml": None,
                "fuel_used_l_est": None,
                "start_battery_pct": None,
                "end_battery_pct": None,
                "trip_cost": round(d["trip_cost"], 2) if d.get("trip_cost") is not None else None,
                "trip_cost_km": round(d["trip_cost_km"], 2) if d.get("trip_cost_km") is not None else None,
                "category_id": d.get("category_id"),
                "category_name": cat_map.get(d.get("category_id")) if d.get("category_id") else "Private",
                "start_lat": d.get("start_lat"),
                "start_lon": d.get("start_lon"),
                "end_lat": d.get("end_lat"),
                "end_lon": d.get("end_lon"),
                "point_count": sum(d.get(k + "_lat") is not None and d.get(k + "_lon") is not None for k in ("start", "end")),
                "snapshot_count": 0,
            })

        for t in trips:
            spd = t.get("avg_speed_kmh")
            if t.get("status") == "recovered" or t.get("quality") in ("sparse", "recovered") or t.get("is_idle_only") or spd is None or spd <= 0:
                t["speed_class"] = None
            elif spd < 25:
                t["speed_class"] = "city"
            elif spd >= 50:
                t["speed_class"] = "highway"
            else:
                t["speed_class"] = "mixed"
        trips.sort(key=lambda t: t["start_time"], reverse=True)
        return trips

    def _list_draft_refuels(self, conn: sqlite3.Connection, vehicle_id: Optional[int] = None, tank_l: float = 45.0) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM refuel_events WHERE deleted_at IS NULL AND status = 'draft' "
        params: Tuple[Any, ...] = ()
        if vehicle_id is not None:
            sql += "AND COALESCE(vehicle_id, 1) = ? "
            params = (vehicle_id,)
        sql += "ORDER BY event_time DESC, id DESC"
        drafts = [dict(r) for r in conn.execute(sql, params).fetchall()]
        for d in drafts:
            pct = d.get("added_pct")
            d["est_liters_from_pct"] = round((pct / 100.0) * tank_l, 1) if pct else None
        return drafts

    def estimate_cost_per_km(self, vehicle_id: Optional[int] = None) -> Optional[float]:
        """Compute latest fuel price divided by weighted km/L from confirmed refuels."""
        with self._lock, self._connect() as conn:
            refuels = self._compute_refuel_rows(conn, vehicle_id=vehicle_id)
        valid_cycles = [r for r in refuels if r.get("computed_kml") is not None and r.get("cycle_distance_km") and r.get("cycle_liters")]
        tot_cycle_km = sum(r["cycle_distance_km"] for r in valid_cycles)
        tot_cycle_l = sum(r["cycle_liters"] for r in valid_cycles)
        weighted_avg_kml = round(tot_cycle_km / tot_cycle_l, 2) if tot_cycle_l > 0 else None
        latest_price_l = next((r["price_per_l"] for r in refuels if r.get("price_per_l")), None)
        if latest_price_l and weighted_avg_kml and weighted_avg_kml > 0:
            return round(latest_price_l / weighted_avg_kml, 2)
        return None

    def get_fuelio_payload(self, period: str = "all", vehicle_id: Optional[int] = None, latest_odo_km: Optional[float] = None, latest_odo_time: Optional[str] = None, yir_year: Optional[str] = None) -> Dict[str, Any]:
        with self._lock, self._connect() as conn:
            vehicles = [dict(r) for r in conn.execute("SELECT * FROM vehicles ORDER BY id ASC").fetchall()]
            cost_categories = [dict(r) for r in conn.execute("SELECT * FROM cost_categories ORDER BY priority ASC, id ASC").fetchall()]
            trip_categories = [dict(r) for r in conn.execute("SELECT * FROM trip_categories ORDER BY id ASC").fetchall()]
            cat_map = {c["id"]: c for c in cost_categories}

            refuels = self._compute_refuel_rows(conn, vehicle_id=vehicle_id)
            active_veh = next((v for v in vehicles if v.get("id") == vehicle_id), None) or (vehicles[0] if vehicles else None)
            tank_cap = float((active_veh or {}).get("tank_capacity_l") or 45.0)
            draft_refuels = self._list_draft_refuels(conn, vehicle_id=vehicle_id, tank_l=tank_cap)
            trips = self._unified_trips(conn, vehicle_id=vehicle_id)
            hidden_trips = []
            try:
                hj_sql = "SELECT id, start_time, end_time, label, distance_km, status, quality FROM journeys WHERE COALESCE(hidden, 0) = 1 "
                hj_params: Tuple[Any, ...] = ()
                if vehicle_id is not None:
                    hj_sql += "AND COALESCE(vehicle_id, 1) = ? "
                    hj_params = (vehicle_id,)
                hj_sql += "ORDER BY start_time DESC"
                hidden_trips = [dict(r) for r in conn.execute(hj_sql, hj_params).fetchall()]
            except sqlite3.OperationalError:
                hidden_trips = []

            sql_c = "SELECT * FROM costs WHERE deleted_at IS NULL "
            params: Tuple[Any, ...] = ()
            if vehicle_id is not None:
                sql_c += "AND COALESCE(vehicle_id, 1) = ? "
                params = (vehicle_id,)
            sql_c += "ORDER BY event_time DESC, id DESC"
            costs = []
            cost_att_map: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
            for a in conn.execute("SELECT id, target_id, filename, original_name, mime_type, created_at FROM attachments WHERE target_type = 'cost' AND deleted_at IS NULL ORDER BY id ASC").fetchall():
                cost_att_map[a["target_id"]].append(dict(a))
            for r in conn.execute(sql_c, params).fetchall():
                cd = dict(r)
                cat = cat_map.get(cd["category_id"]) or {"name": "Other", "color": "#64748B"}
                cd["category_name"] = cat["name"]
                cd["category_color"] = cat["color"]
                cd["is_income"] = bool(cd["is_income"])
                cd["attachments"] = cost_att_map.get(cd["id"], [])
                costs.append(cd)

            # Calculate true weighted avg km/L (Fuelio method!)
            valid_cycles = [r for r in refuels if r.get("computed_kml") is not None and r.get("cycle_distance_km") and r.get("cycle_liters")]
            tot_cycle_km = sum(r["cycle_distance_km"] for r in valid_cycles)
            tot_cycle_l = sum(r["cycle_liters"] for r in valid_cycles)
            weighted_avg_kml = round(tot_cycle_km / tot_cycle_l, 2) if tot_cycle_l > 0 else None
            eff_vals = [r["computed_kml"] for r in valid_cycles]
            best_kml = round(max(eff_vals), 2) if eff_vals else None
            worst_kml = round(min(eff_vals), 2) if eff_vals else None
            last_kml = valid_cycles[0]["computed_kml"] if valid_cycles else None

            total_fuel_spend = round(sum((r.get("effective_cost_inr") or 0.0) for r in refuels), 2)
            total_fuel_liters = round(sum((r.get("liters_actual") or 0.0) for r in refuels), 2)
            total_other_expense = round(sum(c["amount"] for c in costs if not c["is_income"]), 2)
            total_income = round(sum(c["amount"] for c in costs if c["is_income"]), 2)

            # Fill missing trip_cost on Bluelink journeys using real weighted fuel cost/km (never hardcoded)
            latest_price_l = next((r["price_per_l"] for r in refuels if r.get("price_per_l")), None)
            est_cost_per_km = (
                round(latest_price_l / weighted_avg_kml, 2)
                if (latest_price_l and weighted_avg_kml and weighted_avg_kml > 0)
                else None
            )
            for t in trips:
                if t.get("trip_cost") is None and t.get("distance_km", 0) > 0 and est_cost_per_km is not None:
                    t["trip_cost"] = round(t["distance_km"] * est_cost_per_km, 2)
                    t["trip_cost_km"] = est_cost_per_km
                    t["trip_cost_estimated"] = True
                else:
                    t["trip_cost_estimated"] = False

            # Period filtering for Trip Log summary card
            last_fill_time = refuels[0]["event_time"] if refuels else None
            p_start, p_end = _period_bounds(period, last_fill_time)
            period_trips = []
            for t in trips:
                dt = _parse_dt(t["start_time"])
                if not dt:
                    continue
                if p_start and dt < p_start:
                    continue
                if p_end and dt > p_end:
                    continue
                period_trips.append(t)

            p_dist = round(sum(t["distance_km"] for t in period_trips), 2)
            p_timed = [t for t in period_trips if timed(t)]
            p_timed_dist = sum(t["distance_km"] for t in p_timed)
            p_dur = round(sum(t["duration_min"] for t in p_timed), 1)
            p_cost = round(sum((t.get("trip_cost") or 0.0) for t in period_trips), 2)
            p_avg_spd = round(p_timed_dist / (p_dur / 60.0), 1) if p_dur >= 1.0 else None

            # Last fuel price + days ago
            last_fuel = refuels[0] if refuels else None
            last_price_days_ago = None
            if last_fuel:
                dt_f = _parse_dt(last_fuel["event_time"])
                if dt_f:
                    last_price_days_ago = max(0, (_now_ist() - dt_f).days)

            # Price trends grouped by fuel type
            refuels_asc = list(reversed(refuels))
            price_by_type: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
            for r in refuels_asc:
                if r.get("price_per_l"):
                    price_by_type[r["fuel_type"]].append({
                        "date": r["event_time"][:10],
                        "price": r["price_per_l"],
                    })
            price_trends = []
            for ftype, pts in price_by_type.items():
                vals = [p["price"] for p in pts]
                pct_change = round(((vals[-1] - vals[0]) / vals[0]) * 100.0, 1) if (len(vals) >= 2 and vals[0] > 0) else 0.0
                price_trends.append({
                    "fuel_type": ftype,
                    "last": round(vals[-1], 2),
                    "avg": round(sum(vals) / len(vals), 2),
                    "min": round(min(vals), 2),
                    "max": round(max(vals), 2),
                    "change_pct": pct_change,
                    "points": pts,
                })

            # Monthly breakdown (Fuel spend, Other costs, Liters, Distance from fills)
            monthly: Dict[str, Dict[str, Any]] = defaultdict(lambda: {
                "month": "", "fuel_spend": 0.0, "fuel_liters": 0.0, "other_cost": 0.0,
                "income": 0.0, "trip_dist_km": 0.0, "trip_count": 0, "trip_min": 0.0, "fills": 0,
            })
            for r in refuels_asc:
                m = r["event_time"][:7]
                monthly[m]["month"] = m
                monthly[m]["fuel_spend"] = round(monthly[m]["fuel_spend"] + (r.get("effective_cost_inr") or 0.0), 2)
                monthly[m]["fuel_liters"] = round(monthly[m]["fuel_liters"] + (r.get("liters_actual") or 0.0), 2)
                monthly[m]["fills"] += 1
            for c in costs:
                m = c["event_time"][:7]
                monthly[m]["month"] = m
                if c["is_income"]:
                    monthly[m]["income"] = round(monthly[m]["income"] + c["amount"], 2)
                else:
                    monthly[m]["other_cost"] = round(monthly[m]["other_cost"] + c["amount"], 2)
            for t in trips:
                m = t["start_time"][:7]
                monthly[m]["month"] = m
                monthly[m]["trip_dist_km"] = round(monthly[m]["trip_dist_km"] + t["distance_km"], 2)
                monthly[m]["trip_count"] += 1
                if timed(t):
                    monthly[m]["trip_min"] = round(monthly[m]["trip_min"] + t["duration_min"], 1)
            monthly_series = [monthly[k] for k in sorted(monthly.keys())]

            # Weekly trip report (PRO) — excludes PC-OFF recovered & sparse durations
            weekly: Dict[str, Dict[str, Any]] = defaultdict(lambda: {"week": "", "trips": 0, "distance_km": 0.0, "duration_min": 0.0, "cost": 0.0})
            for t in trips:
                dt = _parse_dt(t["start_time"])
                if not dt:
                    continue
                iso_y, iso_w, _ = dt.isocalendar()
                wk = f"{iso_y}-W{iso_w:02d}"
                weekly[wk]["week"] = wk
                weekly[wk]["trips"] += 1
                weekly[wk]["distance_km"] = round(weekly[wk]["distance_km"] + t["distance_km"], 2)
                if timed(t):
                    weekly[wk]["duration_min"] = round(weekly[wk]["duration_min"] + t["duration_min"], 1)
                weekly[wk]["cost"] = round(weekly[wk]["cost"] + (t.get("trip_cost") or 0.0), 2)
            weekly_series = [weekly[k] for k in sorted(weekly.keys(), reverse=True)]

            # Cost by category donut
            cost_by_cat: Dict[str, Dict[str, Any]] = {}
            if total_fuel_spend > 0:
                cost_by_cat["Fuel"] = {"name": "Fuel", "color": "#8B5CF6", "total": total_fuel_spend}
            for c in costs:
                if c["is_income"]:
                    continue
                nm = c["category_name"]
                if nm not in cost_by_cat:
                    cost_by_cat[nm] = {"name": nm, "color": c["category_color"], "total": 0.0}
                cost_by_cat[nm]["total"] = round(cost_by_cat[nm]["total"] + c["amount"], 2)

            # TCO ₹/km across fuel odometer span
            odo_vals = [r["odometer_km"] for r in refuels if r.get("odometer_km") is not None]
            if latest_odo_km is not None:
                odo_vals.append(latest_odo_km)
            span_km = round(max(odo_vals) - min(odo_vals), 1) if len(odo_vals) >= 2 else 0.0
            priced = [r for r in valid_cycles if r.get("cycle_cost_inr") is not None]
            priced_km = sum(r["cycle_distance_km"] for r in priced)
            cycle_spend = sum(r["cycle_cost_inr"] for r in priced)
            fuel_cost_per_km = round(cycle_spend / priced_km, 2) if priced_km else None
            all_fill_spend_per_km = round(total_fuel_spend / span_km, 2) if span_km > 0 else fuel_cost_per_km
            non_fuel_cost_per_km = round((total_other_expense - total_income) / span_km, 2) if span_km > 0 else 0.0
            base_fuel_cpk = fuel_cost_per_km
            if not valid_cycles and span_km > 0 and all(r["effective_cost_inr"] is not None for r in refuels):
                # Ownership estimates use the span only when no cycle can be measured.
                purchases = refuels[:-1] if len(refuels) >= 2 else refuels
                base_fuel_cpk = sum(r["effective_cost_inr"] for r in purchases) / span_km
            # Aligned TCO: equals fuel_cost_per_km identically when full cycles exist and no non-fuel expenses are logged!
            tco_per_km = round(base_fuel_cpk + non_fuel_cost_per_km, 2) if base_fuel_cpk is not None else None

            # Visited stations aggregated from refuels + saved favorite stations
            visited_map: Dict[str, Dict[str, Any]] = {}
            for r in refuels:
                sname = (r.get("station") or "").strip()
                if not sname:
                    continue
                key = sname.lower()
                if key not in visited_map:
                    visited_map[key] = {
                        "name": sname,
                        "lat": r.get("lat"),
                        "lon": r.get("lon"),
                        "visits": 0,
                        "total_liters": 0.0,
                        "total_spend": 0.0,
                        "last_price_l": r.get("price_per_l"),
                        "last_visit": r["event_time"],
                        "fuel_types": set(),
                        "kml_samples": [],
                        "is_favorite": False,
                    }
                vm = visited_map[key]
                vm["visits"] += 1
                vm["total_liters"] = round(vm["total_liters"] + (r.get("liters_actual") or 0.0), 2)
                vm["total_spend"] = round(vm["total_spend"] + (r.get("effective_cost_inr") or 0.0), 2)
                vm["fuel_types"].add(r["fuel_type"])
                if r.get("computed_kml"):
                    vm["kml_samples"].append(r["computed_kml"])
                if vm["last_price_l"] is None and r.get("price_per_l") is not None:
                    vm["last_price_l"] = r.get("price_per_l")
                if vm["lat"] is None and r.get("lat") is not None:
                    vm["lat"], vm["lon"] = r["lat"], r["lon"]
            fav_stations = [dict(r) for r in conn.execute("SELECT * FROM fav_stations WHERE deleted_at IS NULL ORDER BY name ASC").fetchall()]
            fav_names = {str(fs.get("name") or "").strip().lower() for fs in fav_stations}
            visited_stations = []
            for vm in visited_map.values():
                samples = vm.pop("kml_samples")
                vm["fuel_types"] = sorted(vm["fuel_types"])
                vm["avg_kml"] = round(sum(samples) / len(samples), 2) if samples else None
                vm["is_favorite"] = vm["name"].strip().lower() in fav_names
                visited_stations.append(vm)
            visited_stations.sort(key=lambda s: (s["visits"], s["last_visit"]), reverse=True)

            # Unified reminders (custom + recurring costs + Hyundai maintenance)
            reminders = self._build_unified_reminders(conn, latest_odo_km or 0.0, costs, vehicle_id=vehicle_id)

            # Year in Review (requested year if available, else current/latest year)
            years = sorted({r["event_time"][:4] for r in refuels} | {t["start_time"][:4] for t in trips} | {str(_now_ist().year)}, reverse=True)
            req_yir = str(yir_year or "").strip()
            yir_year = req_yir if req_yir in years else years[0]
            yir_fills = [r for r in refuels if r["event_time"].startswith(yir_year)]
            yir_trips = [t for t in trips if t["start_time"].startswith(yir_year)]
            yir_timed_trips = [t for t in yir_trips if timed(t)]
            yir_costs = [c for c in costs if c["event_time"].startswith(yir_year) and not c["is_income"]]
            yir_cycles = [r for r in yir_fills if r.get("computed_kml") is not None
                          and r.get("cycle_distance_km") and r.get("cycle_liters")
                          and (r.get("cycle_start_time") or "").startswith(yir_year)]
            yir_effs = [r["computed_kml"] for r in yir_cycles]
            yir_cycle_l = sum(r["cycle_liters"] for r in yir_cycles)
            yir_avg_kml = round(sum(r["cycle_distance_km"] for r in yir_cycles) / yir_cycle_l, 2) if yir_cycle_l else None
            year_odo = [r["odometer_km"] for r in yir_fills if r.get("odometer_km") is not None]
            if latest_odo_km is not None and latest_odo_time and latest_odo_time.startswith(yir_year):
                year_odo.append(latest_odo_km)
            yir_prices = [r["price_per_l"] for r in yir_fills if r.get("price_per_l")]
            longest_trip = max(yir_trips, key=lambda x: x["distance_km"], default=None)
            top_station = visited_stations[0]["name"] if visited_stations else None
            year_in_review = {
                "year": yir_year,
                "available_years": years,
                "fill_count": len(yir_fills),
                "total_liters": round(sum(r.get("liters_actual") or 0.0 for r in yir_fills), 2),
                "fuel_spend_inr": round(sum(r.get("effective_cost_inr") or 0.0 for r in yir_fills), 2),
                "other_spend_inr": round(sum(c["amount"] for c in yir_costs), 2),
                "trip_count": len(yir_trips),
                "trip_distance_km": round(sum(t["distance_km"] for t in yir_trips), 1),
                "trip_duration_min": round(sum(t["duration_min"] for t in yir_timed_trips), 1),
                "odo_distance_km": round(max(year_odo) - min(year_odo), 1) if len(year_odo) >= 2 else None,
                "avg_kml": yir_avg_kml,
                "best_kml": round(max(yir_effs), 2) if yir_effs else None,
                "worst_kml": round(min(yir_effs), 2) if yir_effs else None,
                "avg_price_l": round(sum(yir_prices) / len(yir_prices), 2) if yir_prices else None,
                "cheapest_price_l": round(min(yir_prices), 2) if yir_prices else None,
                "priciest_price_l": round(max(yir_prices), 2) if yir_prices else None,
                "longest_trip": {"title": longest_trip["title"], "distance_km": longest_trip["distance_km"], "date": longest_trip["start_time"]} if longest_trip else None,
                "favorite_station": top_station,
            }

            all_trip_dist = round(sum(t["distance_km"] for t in trips), 2)
            # Exclude PC-OFF recovered and sparse cloud-gap entries from driving duration & avg speed
            # so unpolled gaps never distort real driving stats.
            timed_trips = [t for t in trips if timed(t)]
            recovered_trips = [t for t in trips if t.get("status") == "recovered" or t.get("source") == "recovered"]
            sparse_trips = [t for t in trips if t.get("quality") == "sparse"]
            timed_dist = sum(t["distance_km"] for t in timed_trips)
            recovered_gap_km = round(sum(t["distance_km"] for t in recovered_trips), 1)
            sparse_gap_km = round(sum(t["distance_km"] for t in sparse_trips), 1)
            all_trip_min = round(sum(t["duration_min"] for t in timed_trips), 1)
            all_trip_cost = round(sum((t.get("trip_cost") or 0.0) for t in trips), 2)

        return {
            "vehicles": vehicles,
            "cost_categories": cost_categories,
            "trip_categories": trip_categories,
            "period_choices": [{"id": k, "label": lbl} for k, lbl in PERIOD_CHOICES],
            "active_period": period,
            "refuels": refuels,
            "draft_refuels": draft_refuels,
            "costs": costs,
            "trips": trips,
            "hidden_trips": hidden_trips,
            "reminders": reminders,
            "visited_stations": visited_stations,
            "fav_stations": fav_stations,
            "stats": {
                "weighted_avg_kml": weighted_avg_kml,
                "last_kml": last_kml,
                "best_kml": best_kml,
                "worst_kml": worst_kml,
                "total_fuel_spend": total_fuel_spend,
                "total_fuel_liters": total_fuel_liters,
                "total_other_expense": total_other_expense,
                "total_income": total_income,
                "fuel_cost_per_km": fuel_cost_per_km,
                "priced_cycles": len(priced), "measured_cycles": len(valid_cycles),
                "non_fuel_cost_per_km": non_fuel_cost_per_km,
                "all_fill_spend_per_km": all_fill_spend_per_km,
                "tco_per_km": tco_per_km,
                "cycle_km_total": round(tot_cycle_km, 1),
                "cycle_count": len(valid_cycles),
                "odo_span_km": span_km,
                "est_cost_per_km": est_cost_per_km,
                "last_fuel_price": last_fuel.get("price_per_l") if last_fuel else None,
                "last_fuel_type": last_fuel.get("fuel_type") if last_fuel else None,
                "last_price_days_ago": last_price_days_ago,
                "fill_count": len(refuels),
                "draft_count": len(draft_refuels),
                "all_trips_count": len(trips),
                "hidden_trips_count": len(hidden_trips),
                "all_trips_dist_km": all_trip_dist,
                "live_timed_km": round(timed_dist, 1),
                "recovered_gap_km": recovered_gap_km,
                "sparse_gap_km": sparse_gap_km,
                "all_trips_min": all_trip_min,
                "all_trips_cost": all_trip_cost,
                "missing_cost_count": sum(t.get("trip_cost") is None for t in trips),
                "all_trips_avg_speed": round(timed_dist / (all_trip_min / 60.0), 1) if all_trip_min >= 1.0 else None,
            },
            "period_trip_summary": {
                "period": period,
                "count": len(period_trips),
                "distance_km": p_dist,
                "missing_cost_count": sum(t.get("trip_cost") is None for t in period_trips),
                "duration_min": p_dur,
                "total_cost": p_cost,
                "avg_speed_kmh": p_avg_spd,
            },
            "trends": {
                "consumption_points": [
                    {"date": r["event_time"][:10], "kml": r["computed_kml"], "odo": r["odometer_km"], "fuel_type": r["fuel_type"]}
                    for r in refuels_asc
                    if r.get("computed_kml") is not None
                ],
                "price_by_type": price_trends,
                "monthly": monthly_series,
                "weekly_trips": weekly_series,
                "cost_by_category": list(cost_by_cat.values()),
            },
            "year_in_review": year_in_review,
        }

    def _build_unified_reminders(
        self,
        conn: sqlite3.Connection,
        curr_odo: float,
        costs: List[Dict[str, Any]],
        vehicle_id: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        today = _now_ist().date()
        out: List[Dict[str, Any]] = []

        rem_sql = "SELECT * FROM reminders WHERE deleted_at IS NULL "
        rem_params: Tuple[Any, ...] = ()
        if vehicle_id is not None:
            rem_sql += "AND COALESCE(vehicle_id, 1) = ? "
            rem_params = (vehicle_id,)
        rem_sql += "ORDER BY completed ASC, id DESC"
        for r in conn.execute(rem_sql, rem_params).fetchall():
            d = dict(r)
            rem_km = round(d["due_odo_km"] - curr_odo, 1) if (d.get("due_odo_km") is not None and curr_odo > 0) else None
            rem_days = None
            if d.get("due_date"):
                dt = _parse_dt(d["due_date"])
                if dt:
                    rem_days = (dt.date() - today).days
            status = "done" if d["completed"] else (
                "overdue" if ((rem_km is not None and rem_km <= 0) or (rem_days is not None and rem_days < 0))
                else ("due_soon" if ((rem_km is not None and rem_km <= 1000) or (rem_days is not None and rem_days <= 30)) else "ok")
            )
            out.append({
                "source": "custom",
                "id": d["id"],
                "title": d["title"],
                "category": d["category"],
                "due_odo_km": d.get("due_odo_km"),
                "due_date": d.get("due_date"),
                "remaining_km": rem_km,
                "remaining_days": rem_days,
                "repeat_km": d.get("repeat_km") or 0,
                "repeat_months": d.get("repeat_months") or 0,
                "completed": bool(d["completed"]),
                "status": status,
                "notes": d.get("notes"),
            })

        # Recurring cost reminders
        for c in costs:
            if c.get("remind_odo") is None and not c.get("remind_date"):
                continue
            rem_km = round(c["remind_odo"] - curr_odo, 1) if (c.get("remind_odo") is not None and curr_odo > 0) else None
            rem_days = None
            if c.get("remind_date"):
                dt = _parse_dt(c["remind_date"])
                if dt:
                    rem_days = (dt.date() - today).days
            status = "overdue" if ((rem_km is not None and rem_km <= 0) or (rem_days is not None and rem_days < 0)) else (
                "due_soon" if ((rem_km is not None and rem_km <= 1000) or (rem_days is not None and rem_days <= 30)) else "ok"
            )
            out.append({
                "source": "cost",
                "id": c["id"],
                "title": c["title"],
                "category": c["category_name"],
                "due_odo_km": c.get("remind_odo"),
                "due_date": c.get("remind_date"),
                "remaining_km": rem_km,
                "remaining_days": rem_days,
                "repeat_km": c.get("repeat_odo") or 0,
                "repeat_months": c.get("repeat_months") or 0,
                "completed": False,
                "status": status,
                "notes": c.get("notes"),
            })

        # Hyundai maintenance reminders (bound to primary Bluelink vehicle id=1)
        if vehicle_id in (None, 1):
            for m in conn.execute("SELECT * FROM maintenance_items WHERE enabled = 1 ORDER BY interval_km ASC").fetchall():
                if m["interval_km"] <= 0:
                    continue
                due = (m["last_service_km"] or 0.0) + m["interval_km"]
                rem_km = round(due - curr_odo, 1) if curr_odo > 0 else None
                status = "overdue" if (rem_km is not None and rem_km <= 0) else ("due_soon" if (rem_km is not None and rem_km <= 1000) else "ok")
                out.append({
                    "source": "bluelink",
                    "id": None,
                    "title": m["item_name"],
                    "category": "Hyundai Schedule",
                    "due_odo_km": due,
                    "due_date": None,
                    "remaining_km": rem_km,
                    "remaining_days": None,
                    "repeat_km": m["interval_km"],
                    "repeat_months": m["interval_months"],
                    "completed": False,
                    "status": status,
                    "notes": " / ".join(
                        p for p in (
                            f"Every {m['interval_km']} km" if (m["interval_km"] or 0) > 0 else "",
                            f"{m['interval_months']} mo" if (m["interval_months"] or 0) > 0 else "",
                        ) if p
                    ),
                })

        order = {"overdue": 0, "due_soon": 1, "ok": 2, "done": 3}
        out.sort(key=lambda x: (
            order.get(x["status"], 9),
            x["remaining_km"] if x["remaining_km"] is not None else 999999,
            x["remaining_days"] if x["remaining_days"] is not None else 999999,
        ))
        return out

    # ------------------------------------------------------------------
    # CRUD helpers
    # ------------------------------------------------------------------
    def dismiss_draft_refuel(self, refuel_id: int, revision: int = 0) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE refuel_events SET status = 'dismissed', edit_revision=edit_revision+1 WHERE id = ? AND status = 'draft' AND source='auto' AND deleted_at IS NULL AND edit_revision=?",
                (refuel_id, revision),
            )
            return cur.rowcount > 0

    def seed_default_reminders(self, vehicle_id: int = 1, current_odo_km: float = 0.0) -> int:
        today = _now_ist().date()
        defaults = [
            ("Annual Insurance Renewal", "Insurance", None, (today + timedelta(days=365)).strftime("%Y-%m-%d"), 0, 12, "Zero-dep comprehensive policy"),
            ("PUC Certificate Check", "PUC", None, (today + timedelta(days=180)).strftime("%Y-%m-%d"), 0, 6, "Carry offline PDF in Glovebox"),
            ("Wheel Alignment & Rotation", "Maintenance", round(current_odo_km + 10000.0, 0) if current_odo_km > 0 else 10000.0, None, 10000, 12, "Check tread depth & spare PSI"),
            ("Wiper Blades Inspection", "Maintenance", None, (today + timedelta(days=180)).strftime("%Y-%m-%d"), 0, 12, "Replace before monsoon"),
        ]
        inserted = 0
        with self._lock, self._connect() as conn:
            for title, cat, due_odo, due_date, rep_km, rep_mo, notes in defaults:
                exists = conn.execute(
                    "SELECT 1 FROM reminders WHERE COALESCE(vehicle_id, 1) = ? AND LOWER(title) = LOWER(?) AND deleted_at IS NULL",
                    (vehicle_id, title),
                ).fetchone()
                if exists:
                    continue
                conn.execute(
                    "INSERT INTO reminders (vehicle_id, title, category, due_odo_km, due_date, repeat_km, repeat_months, completed, notes, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                    (vehicle_id, title, cat, due_odo, due_date, rep_km, rep_mo, notes, _now_str()),
                )
                inserted += 1
        return inserted

    def target_exists(self, target_type: str, target_id: int) -> bool:
        if target_type == "refuel":
            sql = "SELECT 1 FROM refuel_events WHERE id = ? AND deleted_at IS NULL"
        elif target_type == "cost":
            sql = "SELECT 1 FROM costs WHERE id = ? AND deleted_at IS NULL"
        else:
            return False
        with self._lock, self._connect() as conn:
            return conn.execute(sql, (target_id,)).fetchone() is not None

    def save_refuel_full(self, payload: Dict[str, Any], refuel_id: Optional[int] = None, *, operation=None, attachment=None, confirming=False) -> Dict[str, Any]:
        with self._lock, self._connect() as conn:
            existing = None
            if refuel_id is not None:
                existing = conn.execute("SELECT * FROM refuel_events WHERE id = ? AND deleted_at IS NULL", (refuel_id,)).fetchone()
                if not existing:
                    raise LookupError("Refuel record not found.")

                expected = "draft" if confirming else "confirmed"
                if (existing["status"] or "confirmed") != expected or (confirming and existing["source"] != "auto"):
                    raise sqlite3.IntegrityError("Fill state changed")
                if str(payload.get("edit_revision")) != str(existing["edit_revision"]):
                    raise sqlite3.IntegrityError("Fill changed")

            def _has(k: str) -> bool:
                return k in payload

            if existing is not None and not _has("liters_actual"):
                liters = existing["liters_actual"]
            else:
                liters = _opt_nonneg(payload, "liters_actual")
            if existing is not None and not _has("cost_inr"):
                cost = existing["cost_inr"]
            else:
                cost = _opt_nonneg(payload, "cost_inr")
            if existing is not None and not _has("price_per_l"):
                price = existing["price_per_l"]
            else:
                price = _opt_nonneg(payload, "price_per_l")
            if existing is not None and not _has("discount"):
                discount = float(existing["discount"] or 0.0)
            else:
                discount = _opt_nonneg(payload, "discount") or 0.0

            if existing is not None and (_has("cost_inr") or _has("liters_actual")) and not _has("price_per_l") and cost is not None and liters:
                price = None
            if liters is not None and liters == 0:
                raise ValueError("liters_actual must be greater than 0.")
            if price is not None and price == 0:
                raise ValueError("price_per_l must be greater than 0.")
            if cost is None and liters is not None and price is not None:
                cost = round(liters * price, 2)
            if price is None and cost is not None and cost > 0 and liters is not None and liters > 0:
                price = round(cost / liters, 2)
            if liters is None and cost is not None and cost > 0 and price is not None and price > 0:
                liters = round(cost / price, 2)
            validate_purchase(liters, cost, price)
            if discount > 0 and cost is None:
                raise ValueError("discount requires cost_inr.")
            if cost is not None and discount > cost:
                raise ValueError("discount cannot exceed cost_inr.")

            if existing is not None and (not _has("event_time") or payload.get("event_time") in (None, "")):
                event_time = str(existing["event_time"]).strip()
            else:
                event_time = str(payload.get("event_time") or _now_str()).strip()
            event_time = fuel_time(event_time)

            odo = existing["odometer_km"] if (existing is not None and not _has("odometer_km")) else _opt_nonneg(payload, "odometer_km")
            has_fb = _has("fuel_before_pct") and payload.get("fuel_before_pct") not in (None, "")
            has_fa = _has("fuel_after_pct") and payload.get("fuel_after_pct") not in (None, "")
            fb = int(payload["fuel_before_pct"]) if has_fb else None
            fa = int(payload["fuel_after_pct"]) if has_fa else None
            if fb is not None and not (0 <= fb <= 100):
                raise ValueError("fuel_before_pct must be between 0 and 100.")
            if fa is not None and not (0 <= fa <= 100):
                raise ValueError("fuel_after_pct must be between 0 and 100.")

            if existing is not None and not _has("full_tank"):
                full_tank = int(existing["full_tank"] if existing["full_tank"] is not None else 1)
            else:
                full_tank = 1 if payload.get("full_tank") in (None, "", True, 1, "1", "true") else (0 if payload.get("full_tank") in (False, 0, "0", "false") else -1)
            if full_tank not in (0, 1):
                raise ValueError("full_tank must be 0 or 1.")

            if existing is not None and not _has("missed_prev"):
                missed_prev = int(bool(existing["missed_prev"]))
            else:
                missed_prev = 1 if payload.get("missed_prev") in (True, 1, "1", "true") else 0

            if existing is not None and (not _has("fuel_type") or payload.get("fuel_type") in (None, "")):
                f_type = str(existing["fuel_type"] or "Petrol").strip()
            else:
                f_type = str(payload.get("fuel_type") or "Petrol").strip()

            if existing is not None and not _has("weather_temp_c"):
                w_temp = existing["weather_temp_c"]
            else:
                w_temp = float(payload["weather_temp_c"]) if payload.get("weather_temp_c") not in (None, "") else None
            if w_temp is not None and not math.isfinite(w_temp):
                raise ValueError("weather_temp_c must be a finite number.")

            w_desc = existing["weather_desc"] if (existing is not None and not _has("weather_desc")) else ((payload.get("weather_desc") or "").strip() or None)
            lat = existing["lat"] if (existing is not None and not _has("lat")) else _opt_coord(payload, "lat", -90.0, 90.0)
            lon = existing["lon"] if (existing is not None and not _has("lon")) else _opt_coord(payload, "lon", -180.0, 180.0)
            station = existing["station"] if (existing is not None and not _has("station")) else ((payload.get("station") or "").strip() or None)
            city = existing["city"] if (existing is not None and not _has("city")) else ((payload.get("city") or "").strip() or None)
            notes = existing["notes"] if (existing is not None and not _has("notes")) else ((payload.get("notes") or "").strip() or None)
            vid_raw = payload.get("vehicle_id")
            vid = int(vid_raw) if vid_raw not in (None, "") else None

            if existing and vid is not None and vid != (existing["vehicle_id"] or 1):
                raise ValueError("Cannot move a fill to another vehicle.")
            eff_vid = vid if vid is not None else ((existing["vehicle_id"] or 1) if existing else 1)
            car = conn.execute("SELECT tank_capacity_l FROM vehicles WHERE id=?", (eff_vid,)).fetchone()
            if not car:
                raise ValueError("Unknown vehicle.")
            if liters and car[0] and liters > car[0] and str(payload.get("allow_over_capacity")) != "1":
                raise ValueError("Volume exceeds tank capacity. Confirm the extra volume.")
            if (lat is None) != (lon is None):
                raise ValueError("Provide both coordinates or clear both.")
            validate_odometer(conn, eff_vid, event_time, odo, refuel_id)
            before = fb if has_fb or not existing else existing["fuel_before_pct"]
            after = fa if has_fa or not existing else existing["fuel_after_pct"]
            if before is not None and after is not None and after < before:
                raise ValueError("Fuel level cannot decrease after a fill.")
            if confirming and matching_fill(conn, event_time, odo, eff_vid):
                raise ValueError("A matching fill exists. Review it before dismissing this suggestion.")
            if refuel_id is not None:
                eff_fb = fb if has_fb else existing["fuel_before_pct"]
                eff_fa = fa if has_fa else existing["fuel_after_pct"]
                eff_added = (eff_fa - eff_fb) if (eff_fa is not None and eff_fb is not None) else existing["added_pct"]
                cur = write_once(conn, operation,
                    """
                    UPDATE refuel_events SET
                        vehicle_id=?, event_time=?, odometer_km=?, fuel_before_pct=?, fuel_after_pct=?,
                        added_pct=?, liters_actual=?, cost_inr=?, price_per_l=?, discount=?,
                        full_tank=?, missed_prev=?, fuel_type=?, lat=?, lon=?, city=?,
                        station=?, notes=?, weather_temp_c=?, weather_desc=?, status='confirmed', edit_revision=edit_revision+1
                    WHERE id=? AND deleted_at IS NULL AND edit_revision=? AND COALESCE(status,'confirmed')=?
                    """,
                    (
                        eff_vid, event_time, odo, eff_fb, eff_fa,
                        eff_added,
                        round(liters, 2) if liters is not None else None,
                        round(cost, 2) if cost is not None else None,
                        round(price, 2) if price is not None else None,
                        round(discount, 2),
                        full_tank, missed_prev, f_type, lat, lon, city,
                        station, notes, w_temp, w_desc, refuel_id, payload.get("edit_revision"), expected,
                    ),
                    attachment=attachment, target_id=refuel_id,
                )
                if not cur.rowcount:
                    raise sqlite3.IntegrityError("Stale refuel revision")
                rid = refuel_id
            else:
                eff_vid = vid if vid is not None else 1
                cur = write_once(conn, operation,
                    """
                    INSERT INTO refuel_events (
                        vehicle_id, event_time, source, odometer_km, fuel_before_pct, fuel_after_pct,
                        added_pct, liters_actual, cost_inr, price_per_l, discount,
                        full_tank, missed_prev, fuel_type, lat, lon, city,
                        station, notes, weather_temp_c, weather_desc
                    ) VALUES (?, ?, 'manual', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        eff_vid, event_time, odo, fb, fa,
                        (fa - fb) if (fa is not None and fb is not None) else None,
                        round(liters, 2) if liters is not None else None,
                        round(cost, 2) if cost is not None else None,
                        round(price, 2) if price is not None else None,
                        round(discount, 2),
                        full_tank, missed_prev, f_type, lat, lon, city,
                        station, notes, w_temp, w_desc,
                    ),
                    attachment=attachment,
                )
                rid = cur.lastrowid
            return dict(conn.execute("SELECT * FROM refuel_events WHERE id = ?", (rid,)).fetchone())

    def save_cost(self, payload: Dict[str, Any], cost_id: Optional[int] = None, *, operation=None) -> Dict[str, Any]:
        with self._lock, self._connect() as conn:
            existing = None
            if cost_id is not None:
                existing = conn.execute("SELECT * FROM costs WHERE id = ? AND deleted_at IS NULL", (cost_id,)).fetchone()
                if not existing:
                    raise LookupError("Cost record not found.")

            def _has(k: str) -> bool:
                return k in payload

            title = str(existing["title"] if (existing is not None and not _has("title")) else (payload.get("title") or "")).strip()
            if not title:
                raise ValueError("Title is required.")
            if existing is not None and not _has("amount"):
                amount = float(existing["amount"] or 0.0)
            else:
                amount = float(payload.get("amount") or 0.0)
            if not math.isfinite(amount) or amount < 0:
                raise ValueError("amount must be a non-negative finite number.")
            if existing is not None and (not _has("event_time") or payload.get("event_time") in (None, "")):
                event_time = str(existing["event_time"]).strip()
            else:
                event_time = str(payload.get("event_time") or _now_str()).strip()
            if len(event_time) == 16:
                event_time += ":00"
            if _parse_dt(event_time) is None:
                raise ValueError("event_time must be a valid YYYY-MM-DD HH:MM:SS date/time.")
            odo = existing["odometer_km"] if (existing is not None and not _has("odometer_km")) else _opt_nonneg(payload, "odometer_km")
            cat_id = int(existing["category_id"] or 1) if (existing is not None and not _has("category_id")) else int(payload.get("category_id") or 1)
            is_income = int(bool(existing["is_income"])) if (existing is not None and not _has("is_income")) else (1 if payload.get("is_income") in (True, 1, "1", "true") else 0)
            notes = existing["notes"] if (existing is not None and not _has("notes")) else ((payload.get("notes") or "").strip() or None)
            rep_odo = int(existing["repeat_odo"] or 0) if (existing is not None and not _has("repeat_odo")) else (max(0, int(payload["repeat_odo"])) if payload.get("repeat_odo") not in (None, "") else 0)
            rep_mo = int(existing["repeat_months"] or 0) if (existing is not None and not _has("repeat_months")) else (max(0, int(payload["repeat_months"])) if payload.get("repeat_months") not in (None, "") else 0)
            rem_odo = existing["remind_odo"] if (existing is not None and not _has("remind_odo")) else _opt_nonneg(payload, "remind_odo")
            if existing is not None and not _has("remind_date"):
                rem_date = existing["remind_date"]
            else:
                rem_date = (payload.get("remind_date") or "").strip() or None
                if rem_date is not None:
                    if _parse_dt(f"{rem_date[:10]} 00:00:00") is None:
                        raise ValueError("remind_date must be a valid YYYY-MM-DD date.")
                    rem_date = rem_date[:10]
            vid_raw = payload.get("vehicle_id")
            vid = int(vid_raw) if vid_raw not in (None, "") else None

            if not conn.execute("SELECT 1 FROM cost_categories WHERE id = ?", (cat_id,)).fetchone():
                raise ValueError("Invalid category_id.")
            if cost_id is not None:
                eff_vid = vid if vid is not None else (existing["vehicle_id"] or 1)
                cur = write_once(conn, operation,
                    """
                    UPDATE costs SET vehicle_id=?, title=?, event_time=?, odometer_km=?, category_id=?,
                        amount=?, is_income=?, notes=?, repeat_odo=?, repeat_months=?, remind_odo=?, remind_date=?, edit_revision=edit_revision+1
                    WHERE id=? AND deleted_at IS NULL AND edit_revision=COALESCE(?,edit_revision)
                    """,
                    (eff_vid, title, event_time, odo, cat_id, round(amount, 2), is_income, notes, rep_odo, rep_mo, rem_odo, rem_date, cost_id, payload.get("edit_revision")),
                    target_id=cost_id,
                )
                if not cur.rowcount:
                    raise sqlite3.IntegrityError("Stale cost revision")
                cid = cost_id
            else:
                eff_vid = vid if vid is not None else 1
                cur = write_once(conn, operation,
                    """
                    INSERT INTO costs (vehicle_id, title, event_time, odometer_km, category_id, amount,
                        is_income, notes, repeat_odo, repeat_months, remind_odo, remind_date, external_guid)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (eff_vid, title, event_time, odo, cat_id, round(amount, 2), is_income, notes, rep_odo, rep_mo, rem_odo, rem_date, f"manual:{uuid.uuid4()}"),
                )
                cid = cur.lastrowid
            return dict(conn.execute("SELECT * FROM costs WHERE id = ?", (cid,)).fetchone())

    def delete_cost(self, cost_id: int) -> bool:
        with self._lock, self._connect() as conn:
            return conn.execute("UPDATE costs SET deleted_at = ? WHERE id = ? AND deleted_at IS NULL", (_now_str(), cost_id)).rowcount > 0

    def add_cost_category(self, name: str, color: str = "#64748B") -> Dict[str, Any]:
        import re
        nm = name.strip()
        if not nm:
            raise ValueError("Category name required.")
        if len(nm) > 40:
            raise ValueError("Category name must be 40 characters or fewer.")
        safe_color = color.strip() if isinstance(color, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", color.strip()) else "#8b5cf6"
        with self._lock, self._connect() as conn:
            dup = conn.execute("SELECT 1 FROM cost_categories WHERE LOWER(name) = LOWER(?)", (nm,)).fetchone()
            if dup:
                raise ValueError(f"Category '{nm}' already exists.")
            nxt = (conn.execute("SELECT MAX(id) AS m FROM cost_categories").fetchone()["m"] or 0) + 1
            conn.execute("INSERT INTO cost_categories (id, name, priority, color) VALUES (?, ?, ?, ?)", (nxt, nm, nxt, safe_color))
            return dict(conn.execute("SELECT * FROM cost_categories WHERE id = ?", (nxt,)).fetchone())

    def save_external_trip(self, payload: Dict[str, Any], trip_id: Optional[int] = None, *, operation=None) -> Dict[str, Any]:
        with self._lock, self._connect() as conn:
            if trip_id is not None:
                existing = conn.execute("SELECT * FROM external_trips WHERE id = ? AND deleted_at IS NULL", (trip_id,)).fetchone()
                if not existing:
                    raise LookupError("Trip record not found.")
                existing = dict(existing)
                if payload.get("source", existing["source"]) != existing["source"]:
                    raise LookupError("Trip source mismatch.")
                if "vehicle_id" in payload and int(payload["vehicle_id"]) != existing["vehicle_id"]:
                    raise LookupError("Trip vehicle mismatch.")
                check_revision(existing, payload.get("revision"))
                start_time, end_time = existing["start_time"], existing["end_time"]
                dist_km = _opt_nonneg(payload, "distance_km") if "distance_km" in payload else existing["distance_km"]
                dur_min = _opt_nonneg(payload, "duration_min") if "duration_min" in payload else existing["duration_min"]
                if "trip_cost" in payload:
                    cost = None if payload["trip_cost"] in (None, "") else _opt_nonneg(payload, "trip_cost")
                else:
                    cost = existing["trip_cost"]
                max_spd = _opt_nonneg(payload, "max_speed_kmh") if "max_speed_kmh" in payload else existing["max_speed_kmh"]
                s_lat = _opt_coord(payload, "start_lat", -90.0, 90.0) if "start_lat" in payload else existing["start_lat"]
                s_lon = _opt_coord(payload, "start_lon", -180.0, 180.0) if "start_lon" in payload else existing["start_lon"]
                e_lat = _opt_coord(payload, "end_lat", -90.0, 90.0) if "end_lat" in payload else existing["end_lat"]
                e_lon = _opt_coord(payload, "end_lon", -180.0, 180.0) if "end_lon" in payload else existing["end_lon"]
                check_coordinates(s_lat, s_lon, e_lat, e_lon)
                cat_id = int(payload["category_id"]) if payload.get("category_id") not in (None, "") else existing["category_id"]
                if "title" in payload and payload.get("title") not in (None, ""):
                    title = str(payload["title"]).strip() or existing["title"]
                else:
                    title = existing["title"]
                if "label" in payload:
                    label = str(payload.get("label") or "").strip() or None
                else:
                    label = title if existing["label"] == existing["title"] else existing["label"]
                notes = payload["notes"] if "notes" in payload else existing["notes"]
                start_name = payload["start_name"] if "start_name" in payload else existing["start_name"]
                end_name = payload["end_name"] if "end_name" in payload else existing["end_name"]
                if {"start_time", "end_time", "duration_min", "distance_km"} & payload.keys():
                    end = payload.get("end_time", None if "duration_min" in payload else end_time)
                    start_time, end_time, dur_min = trip_times(
                        payload.get("start_time", start_time), end,
                        dur_min if "duration_min" in payload else None, dist_km)
                    avg_spd = round((dist_km or 0) * 60 / dur_min, 1) if dur_min else None
                else:
                    avg_spd = existing["avg_speed_kmh"]
                cost_r = round(cost, 2) if cost is not None else None
                dist_r = round(dist_km, 2) if dist_km is not None else 0.0
                cost_km = round(cost_r / dist_r, 2) if (cost_r is not None and dist_r > 0) else None
                # Compare the original values atomically even across separate workers.
                guard = " AND ".join(f"{k} IS ?" for k in EDIT_FIELDS)
                cur = conn.execute(
                    """
                    UPDATE external_trips SET title=?, label=?, notes=?, start_name=?, end_name=?,
                        start_lat=?, start_lon=?, end_lat=?, end_lon=?,
                        start_time=?, end_time=?, distance_km=?, duration_min=?, avg_speed_kmh=?,
                        max_speed_kmh=?, trip_cost=?, trip_cost_km=?, category_id=?
                    WHERE id=? AND deleted_at IS NULL
                    """ + " AND " + guard,
                    (
                        title, label, notes,
                        start_name, end_name,
                        s_lat, s_lon, e_lat, e_lon,
                        start_time, end_time,
                        dist_r,
                        round(dur_min, 1) if dur_min is not None else 0.0,
                        avg_spd, max_spd,
                        cost_r, cost_km,
                        cat_id, trip_id, *(existing[k] for k in EDIT_FIELDS),
                    ),
                )
                if cur.rowcount == 0:
                    raise TripConflict
                tid = trip_id
            else:
                vehicles = [r["id"] for r in conn.execute("SELECT id FROM vehicles WHERE is_active=1").fetchall()]
                vehicle = payload.get("vehicle_id")
                if vehicle in ("", None) and len(vehicles) == 1:
                    vehicle = vehicles[0]
                if not str(vehicle).isdigit() or int(vehicle) not in vehicles:
                    raise ValueError("Select an existing vehicle.")
                dist_km = _opt_nonneg(payload, "distance_km") or 0.0
                start_time, end_time, dur_min = trip_times(
                    payload.get("start_time") or _now_str(), payload.get("end_time"),
                    _opt_nonneg(payload, "duration_min"), dist_km)
                raw_cost = payload.get("trip_cost")
                cost = None if raw_cost in (None, "") else _opt_nonneg(payload, "trip_cost")
                max_spd = _opt_nonneg(payload, "max_speed_kmh")
                s_lat = _opt_coord(payload, "start_lat", -90.0, 90.0)
                s_lon = _opt_coord(payload, "start_lon", -180.0, 180.0)
                e_lat = _opt_coord(payload, "end_lat", -90.0, 90.0)
                e_lon = _opt_coord(payload, "end_lon", -180.0, 180.0)
                check_coordinates(s_lat, s_lon, e_lat, e_lon)
                cat_id = int(payload["category_id"]) if payload.get("category_id") not in (None, "") else 1
                title = (payload.get("title") or payload.get("label") or "Manual Drive").strip()
                if not title:
                    raise ValueError("Trip title required.")
                avg_spd = round(dist_km * 60 / dur_min, 1) if dur_min else None
                cost_r = round(cost, 2) if cost is not None else None
                dist_r = round(dist_km, 2)
                cost_km = round(cost_r / dist_r, 2) if (cost_r is not None and dist_r > 0) else None
                cur = write_once(conn, operation,
                    """
                    INSERT INTO external_trips (
                        vehicle_id, source, title, label, notes, start_name, end_name,
                        start_lat, start_lon, end_lat, end_lon, start_time, end_time,
                        distance_km, duration_min, avg_speed_kmh, max_speed_kmh,
                        trip_cost, trip_cost_km, category_id, external_guid
                    ) SELECT id, 'manual', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                      FROM vehicles WHERE id=? AND is_active=1
                      AND (? OR (SELECT COUNT(*) FROM vehicles WHERE is_active=1)=1)
                    """,
                    (
                        title, title, payload.get("notes"),
                        payload.get("start_name"), payload.get("end_name"),
                        s_lat, s_lon, e_lat, e_lon,
                        start_time, end_time, dist_r, round(dur_min, 1), avg_spd,
                        max_spd, cost_r, cost_km, cat_id, f"manual:{uuid.uuid4()}",
                        int(vehicle), int(payload.get("vehicle_id") not in (None, "")),
                    ),
                )
                if cur.rowcount == 0:
                    raise ValueError("Vehicle selection changed. Select a vehicle again.")
                tid = cur.lastrowid
            return dict(conn.execute("SELECT * FROM external_trips WHERE id = ?", (tid,)).fetchone())

    def get_external_trip(self, trip_id: int) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            r = conn.execute("SELECT * FROM external_trips WHERE id = ? AND deleted_at IS NULL", (trip_id,)).fetchone()
            if not r:
                return None
            d = dict(r)
            pts = []
            if d.get("start_lat") is not None and d.get("start_lon") is not None:
                pts.append({"lat": d["start_lat"], "lon": d["start_lon"], "location_time": d["start_time"], "name": d.get("start_name") or "Start"})
            if d.get("end_lat") is not None and d.get("end_lon") is not None:
                pts.append({"lat": d["end_lat"], "lon": d["end_lon"], "location_time": d["end_time"], "name": d.get("end_name") or "End"})
            d["points"] = pts
            d["route_kind"] = "endpoints" if pts else "none"
            d["snapshots"] = []
            d["driving_modes"] = []
            return d

    def delete_external_trip(self, trip_id: int) -> bool:
        with self._lock, self._connect() as conn:
            return conn.execute("UPDATE external_trips SET deleted_at = ? WHERE id = ? AND deleted_at IS NULL", (_now_str(), trip_id)).rowcount > 0

    def save_reminder(self, payload: Dict[str, Any], reminder_id: Optional[int] = None, *, operation=None) -> Dict[str, Any]:
        with self._lock, self._connect() as conn:
            if reminder_id is not None:
                existing = conn.execute(
                    "SELECT * FROM reminders WHERE id=? AND deleted_at IS NULL",
                    (reminder_id,),
                ).fetchone()
                if not existing:
                    raise LookupError("Reminder not found.")
                title = str(existing["title"] if "title" not in payload else (payload.get("title") or "")).strip()
                if not title:
                    raise ValueError("Reminder title required.")
                category = existing["category"] if "category" not in payload else (payload.get("category") or "Service")
                due_odo = existing["due_odo_km"] if "due_odo_km" not in payload else _opt_nonneg(payload, "due_odo_km")
                if "due_date" not in payload:
                    due_date = existing["due_date"]
                else:
                    due_date = (payload.get("due_date") or "").strip() or None
                    if due_date is not None and _parse_dt(f"{due_date[:10]} 00:00:00") is None:
                        raise ValueError("due_date must be a valid YYYY-MM-DD date.")
                    due_date = due_date[:10] if due_date else None
                if due_odo is None and due_date is None:
                    raise ValueError("Provide at least due_odo_km or due_date.")
                rep_km = int(existing["repeat_km"] or 0) if "repeat_km" not in payload else (max(0, int(payload["repeat_km"])) if payload.get("repeat_km") not in (None, "") else 0)
                rep_mo = int(existing["repeat_months"] or 0) if "repeat_months" not in payload else (max(0, int(payload["repeat_months"])) if payload.get("repeat_months") not in (None, "") else 0)
                completed = int(bool(existing["completed"])) if "completed" not in payload else (1 if payload.get("completed") in (True, 1, "1", "true") else 0)
                notes = existing["notes"] if "notes" not in payload else ((payload.get("notes") or "").strip() or None)
                conn.execute(
                    """
                    UPDATE reminders SET title=?, category=?, due_odo_km=?, due_date=?,
                        repeat_km=?, repeat_months=?, completed=?, notes=?
                    WHERE id=? AND deleted_at IS NULL
                    """,
                    (title, category, due_odo, due_date, rep_km, rep_mo, completed, notes, reminder_id),
                )
                rid = reminder_id
            else:
                title = str(payload.get("title") or "").strip()
                if not title:
                    raise ValueError("Reminder title required.")
                due_odo = _opt_nonneg(payload, "due_odo_km")
                due_date = (payload.get("due_date") or "").strip() or None
                if due_date is not None and _parse_dt(f"{due_date[:10]} 00:00:00") is None:
                    raise ValueError("due_date must be a valid YYYY-MM-DD date.")
                due_date = due_date[:10] if due_date else None
                if due_odo is None and due_date is None:
                    raise ValueError("Provide at least due_odo_km or due_date.")
                cur = write_once(conn, operation,
                    """
                    INSERT INTO reminders (vehicle_id, title, category, due_odo_km, due_date, repeat_km, repeat_months, completed, notes, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                    """,
                    (
                        int(payload.get("vehicle_id") or 1), title, payload.get("category") or "Service",
                        due_odo, due_date,
                        max(0, int(payload["repeat_km"])) if payload.get("repeat_km") not in (None, "") else 0,
                        max(0, int(payload["repeat_months"])) if payload.get("repeat_months") not in (None, "") else 0,
                        (payload.get("notes") or "").strip() or None,
                        _now_str(),
                    ),
                )
                rid = cur.lastrowid
            return dict(conn.execute("SELECT * FROM reminders WHERE id = ?", (rid,)).fetchone())

    def delete_reminder(self, reminder_id: int) -> bool:
        with self._lock, self._connect() as conn:
            return conn.execute("UPDATE reminders SET deleted_at = ? WHERE id = ? AND deleted_at IS NULL", (_now_str(), reminder_id)).rowcount > 0

    def save_fav_station(self, payload: Dict[str, Any], station_id: Optional[int] = None) -> Dict[str, Any]:
        with self._lock, self._connect() as conn:
            if station_id is not None:
                existing = conn.execute(
                    "SELECT * FROM fav_stations WHERE id = ? AND deleted_at IS NULL",
                    (station_id,),
                ).fetchone()
                if not existing:
                    raise LookupError("Station not found.")
                name = str(existing["name"] if "name" not in payload else (payload.get("name") or "")).strip()
                if not name:
                    raise ValueError("Station name required.")
                lat = existing["lat"] if "lat" not in payload else _opt_coord(payload, "lat", -90.0, 90.0)
                lon = existing["lon"] if "lon" not in payload else _opt_coord(payload, "lon", -180.0, 180.0)
                if (lat is None) != (lon is None):
                    raise ValueError("Provide both lat and lon, or leave both empty.")
                last_price = existing["last_price_l"] if "last_price_l" not in payload else _opt_nonneg(payload, "last_price_l")
                conn.execute(
                    "UPDATE fav_stations SET name=?, brand=?, lat=?, lon=?, address=?, notes=?, last_price_l=? WHERE id=? AND deleted_at IS NULL",
                    (
                        name,
                        existing["brand"] if "brand" not in payload else (payload.get("brand") or None),
                        lat, lon,
                        existing["address"] if "address" not in payload else payload.get("address"),
                        existing["notes"] if "notes" not in payload else payload.get("notes"),
                        last_price,
                        station_id,
                    ),
                )
                sid = station_id
            else:
                name = str(payload.get("name") or "").strip()
                if not name:
                    raise ValueError("Station name required.")
                lat = _opt_coord(payload, "lat", -90.0, 90.0)
                lon = _opt_coord(payload, "lon", -180.0, 180.0)
                if (lat is None) != (lon is None):
                    raise ValueError("Provide both lat and lon, or leave both empty.")
                last_price = _opt_nonneg(payload, "last_price_l")
                if lat is not None and lon is not None:
                    dup = conn.execute(
                        "SELECT 1 FROM fav_stations WHERE deleted_at IS NULL AND LOWER(name) = LOWER(?) AND lat IS NOT NULL AND lon IS NOT NULL AND ABS(lat - ?) < 0.001 AND ABS(lon - ?) < 0.001",
                        (name, lat, lon),
                    ).fetchone()
                else:
                    dup = conn.execute(
                        "SELECT 1 FROM fav_stations WHERE deleted_at IS NULL AND LOWER(name) = LOWER(?) AND lat IS NULL AND lon IS NULL",
                        (name,),
                    ).fetchone()
                if dup:
                    raise ValueError("This station is already saved in Favorites.")
                cur = conn.execute(
                    "INSERT INTO fav_stations (name, brand, lat, lon, address, notes, last_price_l, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        name, payload.get("brand") or None,
                        lat, lon,
                        payload.get("address"), payload.get("notes"),
                        last_price,
                        _now_str(),
                    ),
                )
                sid = cur.lastrowid
            return dict(conn.execute("SELECT * FROM fav_stations WHERE id = ?", (sid,)).fetchone())

    def delete_fav_station(self, station_id: int) -> bool:
        with self._lock, self._connect() as conn:
            return conn.execute("UPDATE fav_stations SET deleted_at = ? WHERE id = ? AND deleted_at IS NULL", (_now_str(), station_id)).rowcount > 0

    def save_vehicle(self, payload: Dict[str, Any], vehicle_id: Optional[int] = None) -> Dict[str, Any]:
        with self._lock, self._connect() as conn:
            if vehicle_id is not None:
                existing = conn.execute("SELECT * FROM vehicles WHERE id=?", (vehicle_id,)).fetchone()
                if not existing:
                    raise LookupError("Vehicle not found.")
                name = str(existing["name"] if "name" not in payload else (payload.get("name") or "")).strip()
                if not name:
                    raise ValueError("Vehicle name required.")
                if "tank_capacity_l" not in payload:
                    tank_l = float(existing["tank_capacity_l"] or 45.0)
                else:
                    tank_raw = _opt_nonneg(payload, "tank_capacity_l")
                    if tank_raw is not None:
                        if tank_raw <= 0 or tank_raw > 200:
                            raise ValueError("tank_capacity_l must be greater than 0 and <= 200.")
                        tank_l = tank_raw
                    else:
                        tank_l = 45.0
                if "year" not in payload:
                    year = int(existing["year"] or 2026)
                else:
                    yr_raw = payload.get("year")
                    year = int(yr_raw) if yr_raw not in (None, "") else 2026
                if not (1950 <= year <= 2100):
                    raise ValueError("year must be between 1950 and 2100.")
                conn.execute(
                    "UPDATE vehicles SET name=?, make=?, model=?, year=?, plate=?, tank_capacity_l=?, fuel_type_default=?, insurance=?, description=? WHERE id=?",
                    (
                        name,
                        existing["make"] if "make" not in payload else (payload.get("make") or "Hyundai"),
                        existing["model"] if "model" not in payload else (payload.get("model") or ""),
                        year,
                        existing["plate"] if "plate" not in payload else (payload.get("plate") or ""),
                        tank_l,
                        existing["fuel_type_default"] if "fuel_type_default" not in payload else (payload.get("fuel_type_default") or "Petrol"),
                        existing["insurance"] if "insurance" not in payload else (payload.get("insurance") or ""),
                        existing["description"] if "description" not in payload else (payload.get("description") or ""),
                        vehicle_id,
                    ),
                )
                vid = vehicle_id
            else:
                name = str(payload.get("name") or "").strip()
                if not name:
                    raise ValueError("Vehicle name required.")
                tank_raw = _opt_nonneg(payload, "tank_capacity_l")
                if tank_raw is not None:
                    if tank_raw <= 0 or tank_raw > 200:
                        raise ValueError("tank_capacity_l must be greater than 0 and <= 200.")
                    tank_l = tank_raw
                else:
                    tank_l = 45.0
                yr_raw = payload.get("year")
                year = int(yr_raw) if yr_raw not in (None, "") else 2026
                if not (1950 <= year <= 2100):
                    raise ValueError("year must be between 1950 and 2100.")
                cur = conn.execute(
                    "INSERT INTO vehicles (name, make, model, year, plate, tank_capacity_l, fuel_type_default, insurance, description, is_active) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
                    (
                        name, payload.get("make") or "Hyundai", payload.get("model") or "",
                        year, payload.get("plate") or "",
                        tank_l, payload.get("fuel_type_default") or "Petrol",
                        payload.get("insurance") or "", payload.get("description") or "",
                    ),
                )
                vid = cur.lastrowid
            return dict(conn.execute("SELECT * FROM vehicles WHERE id = ?", (vid,)).fetchone())

    def add_attachment(self, target_type: str, target_id: int, stored_filename: str, original_name: str, mime_type: str) -> Dict[str, Any]:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO attachments (target_type, target_id, filename, original_name, mime_type, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (target_type, target_id, stored_filename, original_name, mime_type, _now_str()),
            )
            return dict(conn.execute("SELECT * FROM attachments WHERE id = ?", (cur.lastrowid,)).fetchone())

    def delete_attachment(self, att_id: int) -> Optional[str]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT filename FROM attachments WHERE id = ? AND deleted_at IS NULL", (att_id,)).fetchone()
            if not row:
                return None
            conn.execute("UPDATE attachments SET deleted_at = ? WHERE id = ?", (_now_str(), att_id))
            return row["filename"]

    def list_geofences(self) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM geofences WHERE deleted_at IS NULL ORDER BY name ASC").fetchall()]

    def save_geofence(self, payload: Dict[str, Any], *, operation=None) -> Dict[str, Any]:
        name = str(payload.get("name") or "").strip()
        if not name or payload.get("lat") is None or payload.get("lon") is None:
            raise ValueError("name, lat, and lon are required.")
        lat = _opt_coord(payload, "lat", -90.0, 90.0)
        lon = _opt_coord(payload, "lon", -180.0, 180.0)
        if lat is None or lon is None:
            raise ValueError("lat and lon are required.")
        radius_m = max(50, min(5000, int(payload.get("radius_m") or 250)))
        cat = str(payload.get("category") or "place").strip()
        with self._lock, self._connect() as conn:
            cur = write_once(conn, operation,
                "INSERT INTO geofences (name, lat, lon, radius_m, category, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (name, lat, lon, radius_m, cat, _now_str()),
            )
            return dict(conn.execute("SELECT * FROM geofences WHERE id = ?", (cur.lastrowid,)).fetchone())

    def update_geofence(self, gf_id: int, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM geofences WHERE id = ? AND deleted_at IS NULL", (gf_id,)).fetchone()
            if not row:
                return None
            existing = dict(row)
            name = str(payload.get("name") if "name" in payload else existing["name"] or "").strip()
            if not name:
                raise ValueError("name is required.")
            lat = _opt_coord(payload, "lat", -90.0, 90.0) if "lat" in payload else existing["lat"]
            lon = _opt_coord(payload, "lon", -180.0, 180.0) if "lon" in payload else existing["lon"]
            if lat is None or lon is None:
                raise ValueError("lat and lon are required.")
            raw_rad = payload.get("radius_m") if "radius_m" in payload and payload.get("radius_m") not in (None, "") else existing["radius_m"]
            radius_m = max(50, min(5000, int(raw_rad or 250)))
            cat = str(payload.get("category") if "category" in payload else existing["category"] or "place").strip()
            conn.execute(
                "UPDATE geofences SET name = ?, lat = ?, lon = ?, radius_m = ?, category = ? WHERE id = ? AND deleted_at IS NULL",
                (name, lat, lon, radius_m, cat, gf_id),
            )
            return dict(conn.execute("SELECT * FROM geofences WHERE id = ?", (gf_id,)).fetchone())

    def delete_geofence(self, gf_id: int) -> bool:
        with self._lock, self._connect() as conn:
            return conn.execute("UPDATE geofences SET deleted_at = ? WHERE id = ? AND deleted_at IS NULL", (_now_str(), gf_id)).rowcount > 0

    def export_costs_csv(self, vehicle_id: Optional[int] = None) -> str:
        import csv, io
        buf = io.StringIO()
        with self._lock, self._connect() as conn:
            sql = (
                "SELECT c.id, c.vehicle_id, c.event_time, c.title, cc.name AS category, c.odometer_km, "
                "c.amount, c.is_income, c.repeat_odo, c.repeat_months, c.remind_odo, c.remind_date, c.notes "
                "FROM costs c LEFT JOIN cost_categories cc ON cc.id = c.category_id "
                "WHERE c.deleted_at IS NULL"
            )
            params: Tuple[Any, ...] = ()
            if vehicle_id is not None:
                sql += " AND COALESCE(c.vehicle_id, 1) = ?"
                params = (int(vehicle_id),)
            sql += " ORDER BY c.event_time DESC"
            rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
        fields = ["id", "vehicle_id", "event_time", "title", "category", "odometer_km", "amount", "is_income", "repeat_odo", "repeat_months", "remind_odo", "remind_date", "notes"]
        w = csv.DictWriter(buf, fieldnames=fields)
        w.writeheader()
        w.writerows([{k: _csv_safe(v) for k, v in r.items()} for r in rows])
        return buf.getvalue()
