from datetime import datetime
import json
import random
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional
import urllib.request
import urllib.error

from config import EXTERNAL_TELEMETRY_URL, TANK_CAPACITY_LITERS

DEFAULT_LOGS: List[Dict[str, Any]] = [
    {
        "time": "2026-11-28 09:15:00",
        "odometer_km": 2742.0,
        "fuel_pct": 18,
        "range_km": 108,
        "avg_refuel_kml": 13.8,
        "battery_12v_pct": 88,
        "battery_12v_v": 12.6,
        "sleep_mode": 1,
        "doors_ok": True,
        "entry_type": "real",
    },
    {
        "time": "2026-11-28 09:40:00",
        "odometer_km": 2743.5,
        "fuel_pct": 62,
        "range_km": 382,
        "avg_refuel_kml": 15.1,
        "battery_12v_pct": 91,
        "battery_12v_v": 12.8,
        "sleep_mode": 0,
        "doors_ok": True,
        "entry_type": "real",
    },
    {
        "time": "2026-11-30 21:45:00",
        "odometer_km": 2918.4,
        "fuel_pct": 47,
        "range_km": 285,
        "avg_refuel_kml": 14.6,
        "battery_12v_pct": 87,
        "battery_12v_v": 12.5,
        "sleep_mode": 1,
        "doors_ok": True,
        "entry_type": "real",
    },
    {
        "time": "2026-11-30 22:02:10",
        "odometer_km": 2926.2,
        "fuel_pct": 45,
        "range_km": 273,
        "avg_refuel_kml": 14.4,
        "battery_12v_pct": 86,
        "battery_12v_v": 12.5,
        "sleep_mode": 1,
        "doors_ok": True,
        "entry_type": "real",
    },
    {
        "time": "2026-11-30 22:08:53",
        "odometer_km": 2926.2,
        "fuel_pct": 45,
        "range_km": 273,
        "avg_refuel_kml": None,
        "battery_12v_pct": 86,
        "battery_12v_v": 12.4,
        "sleep_mode": 1,
        "doors_ok": True,
        "entry_type": "real",
    },
    {
        "time": "2026-11-30 22:11:13",
        "odometer_km": 2926.2,
        "fuel_pct": 45,
        "range_km": 273,
        "avg_refuel_kml": 14.4,
        "battery_12v_pct": 86,
        "battery_12v_v": 12.4,
        "sleep_mode": 1,
        "doors_ok": True,
        "entry_type": "real",
    },
]


def fetch_external_telemetry() -> Optional[Dict[str, Any]]:
    """
    Optional connector hook for real CCS2 / Bluelink telemetry.
    Set EXTERNAL_TELEMETRY_URL in environment (e.g. http://127.0.0.1:8080/status)
    to pull live JSON from your local vehicle bridge instead of using simulated polls.
    """
    if not EXTERNAL_TELEMETRY_URL:
        return None
    try:
        req = urllib.request.Request(EXTERNAL_TELEMETRY_URL, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=4.0) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                if isinstance(data, dict) and "odometer_km" in data:
                    data["entry_type"] = "real"
                    return data
    except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError):
        return None
    return None


class TelemetryStore:
    def __init__(self, db_path: Path, json_mirror_path: Optional[Path] = None) -> None:
        self.db_path = db_path
        self.json_mirror_path = json_mirror_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS telemetry_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    time TEXT NOT NULL,
                    odometer_km REAL NOT NULL,
                    fuel_pct INTEGER NOT NULL,
                    range_km INTEGER NOT NULL,
                    avg_refuel_kml REAL,
                    battery_12v_pct INTEGER NOT NULL,
                    battery_12v_v REAL,
                    sleep_mode INTEGER NOT NULL DEFAULT 1,
                    doors_ok INTEGER NOT NULL DEFAULT 1,
                    entry_type TEXT NOT NULL DEFAULT 'real'
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS app_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
            """)
            count = conn.execute("SELECT COUNT(*) FROM telemetry_logs").fetchone()[0]
            if count == 0:
                seed_rows = DEFAULT_LOGS
                seed_updated = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                seed_source = "cached"
                if self.json_mirror_path and self.json_mirror_path.exists():
                    try:
                        raw = json.loads(self.json_mirror_path.read_text(encoding="utf-8"))
                        if isinstance(raw.get("logs"), list) and raw["logs"]:
                            seed_rows = raw["logs"]
                            seed_updated = raw.get("updated_at", seed_updated)
                            seed_source = raw.get("source", seed_source)
                    except (OSError, json.JSONDecodeError):
                        pass

                for row in seed_rows:
                    self._insert_row(conn, row)
                self._set_meta(conn, "updated_at", seed_updated)
                self._set_meta(conn, "source", seed_source)
        self._sync_json_mirror()

    def _set_meta(self, conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            "INSERT INTO app_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def _get_meta(self, conn: sqlite3.Connection, key: str, default: str) -> str:
        row = conn.execute("SELECT value FROM app_meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def _insert_row(self, conn: sqlite3.Connection, entry: Dict[str, Any]) -> None:
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        avg_val = entry.get("avg_refuel_kml")
        if avg_val in (None, "", "-"):
            avg_norm = None
        else:
            avg_norm = round(float(avg_val), 1)

        volt_val = entry.get("battery_12v_v")
        volt_norm = None if volt_val in (None, "", "-") else round(float(volt_val), 2)

        entry_type = str(entry.get("entry_type") or "real").lower()
        if entry_type not in ("real", "simulated"):
            entry_type = "real"

        conn.execute(
            """
            INSERT INTO telemetry_logs (
                time, odometer_km, fuel_pct, range_km, avg_refuel_kml,
                battery_12v_pct, battery_12v_v, sleep_mode, doors_ok, entry_type
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(entry.get("time") or now_str),
                round(float(entry["odometer_km"]), 1),
                int(entry["fuel_pct"]),
                int(entry["range_km"]),
                avg_norm,
                int(entry["battery_12v_pct"]),
                volt_norm,
                int(entry.get("sleep_mode", 1)),
                1 if bool(entry.get("doors_ok", True)) else 0,
                entry_type,
            ),
        )

    def _fetch_all_logs(self, conn: sqlite3.Connection) -> List[Dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT id, time, odometer_km, fuel_pct, range_km, avg_refuel_kml,
                   battery_12v_pct, battery_12v_v, sleep_mode, doors_ok, entry_type
            FROM telemetry_logs
            ORDER BY time ASC, id ASC
            """
        ).fetchall()
        return [
            {
                "id": r["id"],
                "time": r["time"],
                "odometer_km": r["odometer_km"],
                "fuel_pct": r["fuel_pct"],
                "range_km": r["range_km"],
                "avg_refuel_kml": r["avg_refuel_kml"],
                "battery_12v_pct": r["battery_12v_pct"],
                "battery_12v_v": r["battery_12v_v"],
                "sleep_mode": r["sleep_mode"],
                "doors_ok": bool(r["doors_ok"]),
                "entry_type": r["entry_type"],
            }
            for r in rows
        ]

    def _sync_json_mirror(self) -> None:
        if not self.json_mirror_path:
            return
        with self._connect() as conn:
            logs = self._fetch_all_logs(conn)
            updated_at = self._get_meta(conn, "updated_at", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            source = self._get_meta(conn, "source", "cached")
        payload = {
            "vehicle": "Hyundai Venue HX8 (CCS2)",
            "updated_at": updated_at,
            "source": source,
            "logs": logs,
        }
        tmp_path = self.json_mirror_path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp_path.replace(self.json_mirror_path)

    def _compute_analytics(self, logs: List[Dict[str, Any]]) -> Dict[str, Any]:
        if not logs:
            return {
                "refuel_count": 0,
                "last_refuel": None,
                "since_refuel_km": 0.0,
                "since_refuel_fuel_used_pct": 0,
                "since_refuel_liters_est": 0.0,
                "since_refuel_avg_kml": None,
                "parked_drain_pct": 0,
                "parked_hours": 0.0,
                "wake_alerts": 0,
            }

        last_refuel_idx = None
        refuel_count = 0
        for idx in range(1, len(logs)):
            fuel_jump = logs[idx]["fuel_pct"] - logs[idx - 1]["fuel_pct"]
            if fuel_jump >= 12:
                refuel_count += 1
                last_refuel_idx = idx

        latest = logs[-1]
        if last_refuel_idx is not None:
            ref_row = logs[last_refuel_idx]
            since_km = round(max(0.0, latest["odometer_km"] - ref_row["odometer_km"]), 1)
            fuel_used_pct = max(0, ref_row["fuel_pct"] - latest["fuel_pct"])
            liters_used = round((fuel_used_pct / 100.0) * TANK_CAPACITY_LITERS, 1)
            calc_avg = round(since_km / liters_used, 1) if liters_used > 0.5 and since_km > 1.0 else latest.get("avg_refuel_kml")
            last_refuel_info = {
                "time": ref_row["time"],
                "odometer_km": ref_row["odometer_km"],
                "fuel_pct": ref_row["fuel_pct"],
                "added_pct": ref_row["fuel_pct"] - logs[last_refuel_idx - 1]["fuel_pct"],
            }
        else:
            first_row = logs[0]
            since_km = round(max(0.0, latest["odometer_km"] - first_row["odometer_km"]), 1)
            fuel_used_pct = max(0, first_row["fuel_pct"] - latest["fuel_pct"])
            liters_used = round((fuel_used_pct / 100.0) * TANK_CAPACITY_LITERS, 1)
            calc_avg = latest.get("avg_refuel_kml")
            last_refuel_info = None

        # Parked 12V drain across contiguous sleep_mode == 1 tail
        sleep_streak_start = None
        for idx in range(len(logs) - 1, -1, -1):
            if logs[idx]["sleep_mode"] == 1:
                sleep_streak_start = idx
            else:
                break

        parked_drain_pct = 0
        parked_hours = 0.0
        if sleep_streak_start is not None and sleep_streak_start < len(logs) - 1:
            start_row = logs[sleep_streak_start]
            parked_drain_pct = max(0, start_row["battery_12v_pct"] - latest["battery_12v_pct"])
            try:
                t0 = datetime.strptime(start_row["time"], "%Y-%m-%d %H:%M:%S")
                t1 = datetime.strptime(latest["time"], "%Y-%m-%d %H:%M:%S")
                parked_hours = round(max(0.0, (t1 - t0).total_seconds() / 3600.0), 1)
            except ValueError:
                parked_hours = 0.0

        wake_alerts = sum(1 for r in logs if r["sleep_mode"] != 1 and r["doors_ok"])

        return {
            "refuel_count": refuel_count,
            "last_refuel": last_refuel_info,
            "since_refuel_km": since_km,
            "since_refuel_fuel_used_pct": fuel_used_pct,
            "since_refuel_liters_est": liters_used,
            "since_refuel_avg_kml": calc_avg,
            "parked_drain_pct": parked_drain_pct,
            "parked_hours": parked_hours,
            "wake_alerts": wake_alerts,
            "external_connector_configured": bool(EXTERNAL_TELEMETRY_URL),
        }

    def get_snapshot(self, refresh: bool = False, live: bool = False) -> Dict[str, Any]:
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            if refresh and live:
                external = fetch_external_telemetry()
                if external is not None:
                    external.setdefault("time", now_str)
                    self._insert_row(conn, external)
                    self._set_meta(conn, "updated_at", now_str)
                    self._set_meta(conn, "source", "live")
                else:
                    logs = self._fetch_all_logs(conn)
                    last = logs[-1] if logs else DEFAULT_LOGS[-1]
                    drove = random.random() > 0.55
                    delta_km = round(random.uniform(0.3, 3.2), 1) if drove else 0.0
                    next_odo = round(float(last["odometer_km"]) + delta_km, 1)
                    next_range = max(15, int(round(int(last["range_km"]) - delta_km * 0.95)))
                    next_fuel = max(5, min(100, int(round((next_range / 606.0) * 100))))
                    base_avg = last.get("avg_refuel_kml") or 14.4
                    next_avg = round(float(base_avg) + (random.uniform(-0.3, 0.4) if drove else 0.0), 1)
                    next_batt = max(50, min(100, int(last["battery_12v_pct"]) - (1 if random.random() > 0.85 else 0)))
                    base_v = last.get("battery_12v_v") or 12.5
                    next_v = round(max(11.6, min(14.4, float(base_v) + (0.9 if drove else -0.02))), 2)

                    self._insert_row(conn, {
                        "time": now_str,
                        "odometer_km": next_odo,
                        "fuel_pct": next_fuel,
                        "range_km": next_range,
                        "avg_refuel_kml": next_avg,
                        "battery_12v_pct": next_batt,
                        "battery_12v_v": next_v,
                        "sleep_mode": 0 if drove else 1,
                        "doors_ok": bool(last.get("doors_ok", True)),
                        "entry_type": "simulated",
                    })
                    self._set_meta(conn, "updated_at", now_str)
                    self._set_meta(conn, "source", "simulated")
            elif refresh:
                self._set_meta(conn, "updated_at", now_str)
                self._set_meta(conn, "source", "cached")

            logs_sorted = self._fetch_all_logs(conn)
            updated_at = self._get_meta(conn, "updated_at", now_str)
            source = self._get_meta(conn, "source", "cached")

        self._sync_json_mirror()
        analytics = self._compute_analytics(logs_sorted)
        return {
            "vehicle": "Hyundai Venue HX8 (CCS2)",
            "storage": "sqlite+json",
            "updated_at": updated_at,
            "source": source,
            "latest": logs_sorted[-1] if logs_sorted else None,
            "analytics": analytics,
            "logs": logs_sorted,
        }

    def append_entry(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            self._insert_row(conn, entry)
            self._set_meta(conn, "updated_at", now_str)
            self._set_meta(conn, "source", entry.get("entry_type", "live"))
        self._sync_json_mirror()
        return self.get_snapshot(refresh=False, live=False)

    def delete_simulated_entries(self) -> Dict[str, Any]:
        with self._connect() as conn:
            conn.execute("DELETE FROM telemetry_logs WHERE entry_type = 'simulated'")
            self._set_meta(conn, "updated_at", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            self._set_meta(conn, "source", "cached")
        self._sync_json_mirror()
        return self.get_snapshot(refresh=False, live=False)
