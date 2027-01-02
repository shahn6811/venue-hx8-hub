"""
Direct Hyundai Bluelink India (CCS2) client backed by hyundai_kia_connect_api.

Reads credentials from environment variables or Windows User registry
(HKCU\\Environment) so updated passwords are picked up automatically without
ever logging, storing, or exposing credentials, tokens, or VINs.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import logging
import math
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional

import requests

try:
    import winreg  # type: ignore[import-not-found]
except ImportError:
    winreg = None

from hyundai_kia_connect_api import ClimateRequestOptions, VehicleManager, const
from hyundai_kia_connect_api.exceptions import APIError, AuthenticationError, RequestTimeoutError

# Silence noisy library logs that dump raw payloads (including VIN / coordinates).
logging.getLogger("hyundai_kia_connect_api").setLevel(logging.CRITICAL)
logger = logging.getLogger("venue_hub")

from time_utils import IST

_SENSITIVE_KEYS = {
    "vin", "vinid", "token", "accesstoken", "refreshtoken",
    "password", "pin", "authorization", "cookie", "key", "deviceid",
}


_EXC_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,39}$")


def _safe_exc_name(exc: BaseException) -> str:
    """Return a sanitized exception class name only (never message, URL, or payload)."""
    name = type(exc).__name__
    return name if _EXC_NAME_RE.match(name) else "Error"


_RES_CODE_RE = re.compile(r"(?<!\d)(\d{4})(?!\d)")


def _safe_res_code(exc: BaseException) -> str:
    m = _RES_CODE_RE.search(str(exc))
    return m.group(1) if m else ""


class RemoteCommandRejectedError(RuntimeError):
    """Raised when Hyundai Bluelink rejects a remote command, carrying sanitized metadata only."""

    def __init__(self, message: str, *, exc_type: str = "APIError", res_code: str = "") -> None:
        super().__init__(message)
        self.exc_type = exc_type if _EXC_NAME_RE.match(exc_type) else "APIError"
        self.res_code = res_code if (res_code.isascii() and res_code.isdigit() and 3 <= len(res_code) <= 6) else ""


class RemotePinRejectedError(RuntimeError):
    """Raised when Hyundai Bluelink rejects a PIN after the provider request executed."""


def _read_env_or_user_reg(name: str, default: str = "") -> str:
    """Prefer Windows User registry (always fresh) over process env fallback."""
    if winreg is not None and os.environ.get("VENUE_DISABLE_WINREG") != "1":
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as key:
                val, _ = winreg.QueryValueEx(key, name)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        except OSError:
            pass
    return os.environ.get(name, default).strip()


def _dig(obj: Any, *keys: str, default: Any = None) -> Any:
    cur = obj
    for k in keys:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(k)
        if cur is None:
            return default
    return cur


def _sanitize(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            k: _sanitize(v)
            for k, v in obj.items()
            if str(k).lower().replace("_", "").replace("-", "") not in _SENSITIVE_KEYS
        }
    if isinstance(obj, list):
        return [_sanitize(item) for item in obj]
    return obj


def _parse_vehicle_timestamp(veh: Dict[str, Any], root: Dict[str, Any]) -> Optional[str]:
    """Convert Hyundai CCU UTC timestamp (YYYYMMDDHHMMSS.000) to IST string."""
    date_str = veh.get("Date")
    if isinstance(date_str, str) and len(date_str) >= 14:
        clean = date_str[:14]
        try:
            dt_utc = datetime.strptime(clean, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
            offset_val = veh.get("Offset")
            if offset_val not in (None, "", "0", 0):
                try:
                    dt_utc = dt_utc - timedelta(hours=float(offset_val))
                except ValueError:
                    pass
            return dt_utc.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass

    last_ms = root.get("lastUpdateTime")
    if isinstance(last_ms, (int, float)) and last_ms > 1_000_000_000_000:
        try:
            dt_ist = datetime.fromtimestamp(last_ms / 1000.0, tz=timezone.utc).astimezone(IST)
        except (OverflowError, OSError, ValueError):
            return None
        return dt_ist.strftime("%Y-%m-%d %H:%M:%S")

    return None


def _to_float(val: Any) -> Optional[float]:
    if val in (None, "", "-"):
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


def _to_int(val: Any) -> Optional[int]:
    f = _to_float(val)
    return int(round(f)) if f is not None else None


def _clean_pressure(val: Any) -> Optional[float]:
    f = _to_float(val)
    if f is None or f >= 250 or f < 0:
        return None
    return round(f, 1)


def _parse_live_location_time(loc_dt: Any, *, now_utc: Optional[datetime] = None) -> tuple[Optional[str], str]:
    """Normalize GET /location timestamps safely across UTC vs IST (never shift by +5h30m blindly)."""
    has_tz = False
    try:
        if isinstance(loc_dt, datetime):
            dt = loc_dt
            has_tz = dt.tzinfo is not None
        elif isinstance(loc_dt, dict):
            fields = ("Year", "Mon", "Day", "Hour", "Min", "Sec")
            dt = datetime(*(int(loc_dt[key]) for key in fields))
        elif isinstance(loc_dt, str):
            stamp = loc_dt.strip()
            if stamp.isascii() and stamp.isdigit() and len(stamp) in (14, 17):
                dt = datetime.strptime(stamp[:14], "%Y%m%d%H%M%S")
            elif stamp[:14].isdigit() and stamp[14:15] == "." and stamp[15:].isdigit():
                dt = datetime.strptime(stamp[:14], "%Y%m%d%H%M%S")
            elif len(stamp) >= 15 and ("T" in stamp or " " in stamp):
                dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                has_tz = dt.tzinfo is not None
            else:
                return (None, "invalid")
        else:
            return (None, "invalid")
        now_u = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        now_i = now_u.astimezone(IST)
        if dt.year <= 2001:
            return (None, "invalid")
        if has_tz:
            dt_i = dt.astimezone(IST)
            if dt_i > now_i + timedelta(minutes=5):
                return (None, "invalid_future")
            return (dt_i.strftime("%Y-%m-%d %H:%M:%S"), "explicit")
        dt_as_utc = dt.replace(tzinfo=timezone.utc)
        dt_as_ist = dt.replace(tzinfo=IST)
        utc_diff = abs((now_u - dt_as_utc).total_seconds())
        ist_diff = abs((now_i - dt_as_ist).total_seconds())
        if dt_as_ist > now_i + timedelta(minutes=5) and dt_as_utc <= now_u + timedelta(minutes=5):
            return (dt_as_utc.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S"), "utc")
        if utc_diff <= 1800 and ist_diff > 7200:
            return (dt_as_utc.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S"), "utc")
        if ist_diff <= 1800:
            return (dt_as_ist.strftime("%Y-%m-%d %H:%M:%S"), "ist")
        if dt_as_ist <= now_i + timedelta(minutes=5):
            return (dt_as_ist.strftime("%Y-%m-%d %H:%M:%S"), "assumed_ist")
        return (None, "invalid_future")
    except (KeyError, TypeError, ValueError, OverflowError):
        return (None, "invalid")


def _format_location_time(loc_dt: Any) -> Optional[str]:
    """Normalize Indian GPS timestamps. Reject undated or malformed fixes."""
    try:
        if isinstance(loc_dt, datetime):
            dt = loc_dt
        elif isinstance(loc_dt, dict):
            fields = ("Year", "Mon", "Day", "Hour", "Min", "Sec")
            dt = datetime(*(int(loc_dt[key]) for key in fields))
        elif isinstance(loc_dt, str):
            stamp = loc_dt.strip()
            if stamp.isascii() and stamp.isdigit() and len(stamp) in (14, 17):
                dt = datetime.strptime(stamp[:14], "%Y%m%d%H%M%S")
            elif stamp[:14].isdigit() and stamp[14:15] == "." and stamp[15:].isdigit():
                dt = datetime.strptime(stamp[:14], "%Y%m%d%H%M%S")
            elif len(stamp) >= 15 and ("T" in stamp or " " in stamp):
                dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            else:
                return None
        else:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST)
        if dt.year <= 2001 or dt.astimezone(IST) > datetime.now(IST) + timedelta(minutes=5):
            return None
        return dt.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S")
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def _gps_number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (ValueError, OverflowError):
        return None


def _vehicle_fix(vehicle: Any, root: dict, park: Optional[dict] = None):
    """Select one whole, dated fix. Never borrow status time or another fix's speed."""
    candidates = []

    def add(source, stamp, latitude, longitude, alt=None, heading=None, speed=None):
        ts = _format_location_time(stamp)
        lat, lon = _gps_number(latitude), _gps_number(longitude)
        if (not ts or lat is None or lon is None or abs(lat) > 90 or abs(lon) > 180
                or (abs(lat) <= 0.001 and abs(lon) <= 0.001)):
            return
        alt, heading, speed = map(_gps_number, (alt, heading, speed))
        candidates.append((source, {
            "location_time": ts, "lat": lat, "lon": lon, "alt_m": alt if alt is not None and -500 <= alt <= 9000 else None,
            "heading_deg": heading if heading is not None and 0 <= heading < 360 else None,
            "gps_speed_kmh": speed if speed is not None and 0 <= speed <= 350 else None,
        }))

    for path in (("Location",), ("state", "Location"), ("state", "Vehicle", "Location")):
        loc = _dig(root, *path)
        add("status", _dig(loc, "TimeStamp"), _dig(loc, "GeoCoord", "Latitude"),
            _dig(loc, "GeoCoord", "Longitude"), _dig(loc, "GeoCoord", "Altitude"),
            _dig(loc, "Heading"), _dig(loc, "Speed", "Value"))

    for source, loc in (("status", root.get("vehicleLocation")), ("park", park)):
        loc = _dig(loc, "gpsDetail") or loc
        add(source, _dig(loc, "time"), _dig(loc, "coord", "lat"), _dig(loc, "coord", "lon"),
            _dig(loc, "coord", "alt"), _dig(loc, "head"), _dig(loc, "speed", "value"))

    add("previous", getattr(vehicle, "location_last_updated_at", None),
        getattr(vehicle, "location_latitude", None), getattr(vehicle, "location_longitude", None))
    return max(candidates, key=lambda item: item[1]["location_time"], default=("none", None))


def _extract_snapshot(vehicle: Any, mode: str) -> Dict[str, Any]:
    root = vehicle.data if isinstance(vehicle.data, dict) else {}
    veh = _dig(root, "state", "Vehicle", default={}) or {}

    vehicle_time = _parse_vehicle_timestamp(veh, root)
    fetched_at = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")

    drivetrain = veh.get("Drivetrain") or {}
    fuel_sys = drivetrain.get("FuelSystem") or {}
    avg_econ = fuel_sys.get("AverageFuelEconomy") or {}
    chassis = veh.get("Chassis") or {}
    axle = chassis.get("Axle") or {}
    cabin = veh.get("Cabin") or {}
    hvac = cabin.get("HVAC") or {}
    body = veh.get("Body") or {}
    electronics = veh.get("Electronics") or {}
    battery = electronics.get("Battery") or {}
    power_supply = electronics.get("PowerSupply") or {}
    auto_cut = electronics.get("AutoCut") or {}
    lights = body.get("Lights") or {}

    def _door_bit(obj: Any, key: str) -> Optional[bool]:
        value = obj.get(key) if isinstance(obj, dict) else None
        return bool(value) if value in (0, 1) else None

    def _door_locked(obj: Any) -> Optional[bool]:
        value = _door_bit(obj, "Lock")
        return None if value is None else not value

    door_raw = cabin.get("Door") or {}
    # India Venue HX8 is Right-Hand Drive (RHD): Row1.Driver = Front Right, Row1.Passenger = Front Left!
    doors = {
        "front_left": {
            "open": _door_bit(_dig(door_raw, "Row1", "Passenger"), "Open"),
            "locked": _door_locked(_dig(door_raw, "Row1", "Passenger")),
            "role": "Passenger",
        },
        "front_right": {
            "open": _door_bit(_dig(door_raw, "Row1", "Driver"), "Open"),
            "locked": _door_locked(_dig(door_raw, "Row1", "Driver")),
            "role": "Driver",
        },
        "rear_left": {
            "open": _door_bit(_dig(door_raw, "Row2", "Left"), "Open"),
            "locked": _door_locked(_dig(door_raw, "Row2", "Left")),
            "role": "Rear Left",
        },
        "rear_right": {
            "open": _door_bit(_dig(door_raw, "Row2", "Right"), "Open"),
            "locked": _door_locked(_dig(door_raw, "Row2", "Right")),
            "role": "Rear Right",
        },
    }
    openings = [d["open"] for d in doors.values()]
    doors_ok = False if True in openings else (None if None in openings else True)
    reported_locks = [d["locked"] for d in doors.values() if d["locked"] is not None]
    all_locked = False if False in reported_locks else (True if len(reported_locks) == 4 else None)

    win_raw = cabin.get("Window") or {}
    windows = {
        "front_left": {
            "open": bool(_dig(win_raw, "Row1", "Passenger", "Open", default=0)),
            "level": _to_int(_dig(win_raw, "Row1", "Passenger", "OpenLevel", default=0)) or 0,
        },
        "front_right": {
            "open": bool(_dig(win_raw, "Row1", "Driver", "Open", default=0)),
            "level": _to_int(_dig(win_raw, "Row1", "Driver", "OpenLevel", default=0)) or 0,
        },
        "rear_left": {
            "open": bool(_dig(win_raw, "Row2", "Left", "Open", default=0)),
            "level": _to_int(_dig(win_raw, "Row2", "Left", "OpenLevel", default=0)) or 0,
        },
        "rear_right": {
            "open": bool(_dig(win_raw, "Row2", "Right", "Open", default=0)),
            "level": _to_int(_dig(win_raw, "Row2", "Right", "OpenLevel", default=0)) or 0,
        },
    }
    any_window_open = any(w["open"] or w["level"] > 0 for w in windows.values())

    tires = {
        "front_left": {
            "low": bool(_dig(axle, "Row1", "Left", "Tire", "PressureLow", default=0)),
            "pressure": _clean_pressure(_dig(axle, "Row1", "Left", "Tire", "Pressure")),
        },
        "front_right": {
            "low": bool(_dig(axle, "Row1", "Right", "Tire", "PressureLow", default=0)),
            "pressure": _clean_pressure(_dig(axle, "Row1", "Right", "Tire", "Pressure")),
        },
        "rear_left": {
            "low": bool(_dig(axle, "Row2", "Left", "Tire", "PressureLow", default=0)),
            "pressure": _clean_pressure(_dig(axle, "Row2", "Left", "Tire", "Pressure")),
        },
        "rear_right": {
            "low": bool(_dig(axle, "Row2", "Right", "Tire", "PressureLow", default=0)),
            "pressure": _clean_pressure(_dig(axle, "Row2", "Right", "Tire", "Pressure")),
        },
    }

    # Note: wheel speed appears on Row1.Left.Tire.WheelSpeed in Venue HX8 CCS2.
    wheel_speed = _to_float(_dig(axle, "Row1", "Left", "Tire", "WheelSpeed"))
    if wheel_speed is not None:
        wheel_speed = round(wheel_speed, 2)

    _, fix = _vehicle_fix(vehicle, root, root.get("_india_park"))

    lamp_warnings = {
        "headlamp_system": bool(_dig(lights, "Front", "HeadLamp", "SystemWarning", default=0)),
        "fl_low": bool(_dig(lights, "Front", "Left", "Low", "Warning", default=0)),
        "fr_low": bool(_dig(lights, "Front", "Right", "Low", "Warning", default=0)),
        "rl_stop": bool(_dig(lights, "Rear", "Left", "StopLamp", "Warning", default=0)),
        "rr_stop": bool(_dig(lights, "Rear", "Right", "StopLamp", "Warning", default=0)),
        "tail_alert": bool(_dig(lights, "TailLamp", "Alert", default=0)),
        "hazard_alert": bool(_dig(lights, "Hazard", "Alert", default=0)),
        "discharge_alert": bool(_dig(lights, "DischargeAlert", "State", default=0)),
    }

    sleep_mode = _to_int(_dig(veh, "RemoteControl", "SleepMode", default=0)) or 0
    driving_ready_raw = veh.get("DrivingReady")
    driving_ready = bool(driving_ready_raw) if driving_ready_raw is not None else None
    ignition1 = _to_int(power_supply.get("Ignition1"))
    accessory = _to_int(power_supply.get("Accessory"))
    parking_pos = _to_int(_dig(drivetrain, "Transmission", "ParkingPosition"))

    return {
        "vehicle_time": vehicle_time,
        "fetched_at": fetched_at,
        "source": mode,
        "odometer_km": round(_to_float(drivetrain.get("Odometer")) or 0.0, 1)
        if drivetrain.get("Odometer") is not None
        else None,
        "fuel_pct": _to_int(fuel_sys.get("FuelLevel")),
        "low_fuel_warning": bool(fuel_sys.get("LowFuelWarning", 0)),
        "range_km": _to_int(_dig(fuel_sys, "DTE", "Total")),
        "avg_drive_kml": round(_to_float(avg_econ.get("Drive")), 1)
        if _to_float(avg_econ.get("Drive")) is not None
        else None,
        "avg_refuel_kml": round(_to_float(avg_econ.get("AfterRefuel")), 1)
        if _to_float(avg_econ.get("AfterRefuel")) is not None
        else None,
        "avg_accum_kml": round(_to_float(avg_econ.get("Accumulated")), 1)
        if _to_float(avg_econ.get("Accumulated")) is not None
        else None,
        "green_avg_kml": round(_to_float(_dig(veh, "Green", "DrivingHistory", "Average")), 1)
        if _to_float(_dig(veh, "Green", "DrivingHistory", "Average")) is not None
        else None,
        "battery_12v_pct": _to_int(battery.get("Level")),
        "battery_warning_level": _to_int(_dig(battery, "Charging", "WarningLevel")),
        "battery_pre_warning": bool(auto_cut.get("BatteryPreWarning", 0)),
        "power_state_alert": _to_int(_dig(battery, "PowerStateAlert", "ClassC", default=0)) or 0,
        "autocut_power_mode": _to_int(auto_cut.get("PowerMode")),
        "fob_low_battery": bool(_dig(electronics, "FOB", "LowBattery", default=0)),
        "sleep_mode": sleep_mode,
        "ignition1": ignition1,
        "accessory": accessory,
        "driving_ready": driving_ready,
        "parking_position": parking_pos,
        "driving_mode": _dig(chassis, "DrivingMode", "State"),
        "wheel_speed_kmh": wheel_speed,
        "oil_level_warning": bool(_dig(drivetrain, "InternalCombustionEngine", "OilLevelWarning", default=0)),
        "brake_fluid_warning": bool(_dig(chassis, "Brake", "Fluid", "Warning", default=0)),
        "washer_fluid_low": bool(_dig(body, "Windshield", "Front", "WasherFluid", "LevelLow", default=0)),
        "tire_pressure_low": bool(_dig(axle, "Tire", "PressureLow", default=0)),
        "doors_ok": doors_ok,
        "all_locked": all_locked,
        "any_window_open": any_window_open,
        "sunroof_open": bool(_dig(body, "Sunroof", "Glass", "Open", default=0)),
        "trunk_open": bool(_dig(body, "Trunk", "Open", default=0)),
        "hood_open": bool(_dig(body, "Hood", "Open", default=0)),
        "hvac_temp_c": _to_float(_dig(hvac, "Row1", "Driver", "Temperature", "Value")),
        "hvac_blower": _to_int(_dig(hvac, "Row1", "Driver", "Blower", "SpeedLevel")),
        "fine_dust_pm": _to_int(_dig(hvac, "Vent", "FineDust", "State")),
        "fine_dust_level": _to_int(_dig(hvac, "Vent", "FineDust", "Level")),
        "air_cleaning": bool(_dig(hvac, "Vent", "AirCleaning", "Indicator", default=0)),
        "remote_available": bool(_dig(veh, "Service", "ConnectedCar", "RemoteControl", "Available", default=0)),
        "ota_status": _to_int(_dig(veh, "ConnectedService", "OTA", "ControllerStatus", default=0)) or 0,
        "ccu_version": veh.get("Version"),
        "doors": doors,
        "windows": windows,
        "tires": tires,
        "lamp_warnings": lamp_warnings,
        "location": fix,
        "raw_vehicle": _sanitize(veh),
    }


VALID_REMOTE_ACTIONS = (
    "lock",
    "unlock",
    "start_engine",
    "stop_engine",
    "lights",
    "lights_horn",
)


class BluelinkClient:
    """Thread-safe wrapper around Hyundai Bluelink India VehicleManager."""

    def __init__(self, get_meta=None, set_meta=None) -> None:
        self._lock = threading.Lock()
        self._vm: Optional[VehicleManager] = None
        self._last_creds_fingerprint: Optional[tuple[str, str, str, str]] = None
        self._last_maintenance_fetch = 0.0
        self._cached_maintenance: List[Dict[str, Any]] = []
        self._auth_fail_streak = 0
        self._circuit_open_until = 0.0
        self._get_meta = get_meta
        self._set_meta = set_meta

    def set_meta_callbacks(self, get_meta, set_meta) -> None:
        with self._lock:
            self._get_meta = get_meta
            self._set_meta = set_meta

    def _load_circuit_state(self) -> tuple[int, float]:
        streak, open_until = self._auth_fail_streak, self._circuit_open_until
        if self._get_meta is not None:
            try:
                raw = self._get_meta("bluelink_circuit", None)
                if isinstance(raw, dict):
                    streak = max(streak, int(raw.get("fail_streak") or 0))
                    open_until = max(open_until, float(raw.get("open_until") or 0.0))
            except Exception as exc:
                logger.warning("Failed to load Bluelink circuit state: %s", type(exc).__name__)
        return streak, open_until

    def _save_circuit_state(self, streak: int, open_until: float) -> None:
        self._auth_fail_streak = streak
        self._circuit_open_until = open_until
        if self._set_meta is not None:
            try:
                self._set_meta("bluelink_circuit", {"fail_streak": streak, "open_until": open_until})
            except Exception as exc:
                logger.warning("Failed to persist Bluelink circuit state: %s", type(exc).__name__)

    def _load_credentials(self) -> tuple[str, str, str, str, str]:
        region_name = _read_env_or_user_reg("BLUELINK_REGION", "India")
        brand_name = _read_env_or_user_reg("BLUELINK_BRAND", "Hyundai")
        username = _read_env_or_user_reg("BLUELINK_USERNAME")
        password = _read_env_or_user_reg("BLUELINK_PASSWORD")
        pin = _read_env_or_user_reg("BLUELINK_PIN")
        if not username or not password:
            raise RuntimeError(
                "Missing BLUELINK_USERNAME or BLUELINK_PASSWORD environment variables."
            )
        return region_name, brand_name, username, password, pin

    def _record_auth_failure(self) -> None:
        self._vm = None
        streak, open_until = self._load_circuit_state()
        streak += 1
        if streak >= 3:
            open_until = time.time() + 600
        self._save_circuit_state(streak, open_until)

    def _check_circuit_breaker(self) -> None:
        _, open_until = self._load_circuit_state()
        now_ts = time.time()
        if open_until > now_ts:
            rem = int(open_until - now_ts)
            raise RuntimeError(
                f"Bluelink auth circuit breaker open ({rem}s remaining) to protect your Hyundai account from lockouts. Check BLUELINK_PASSWORD and click Refresh once fixed."
            )

    def _ensure_vm(self) -> VehicleManager:
        if os.environ.get("VENUE_DISABLE_LIVE_VEHICLE") == "1":
            raise RuntimeError("Live vehicle connections are disabled in this environment.")
        region_name, brand_name, username, password, pin = self._load_credentials()
        pw_digest = hashlib.sha256(password.encode("utf-8")).hexdigest()
        fp = (region_name, brand_name, username, pw_digest)
        if self._vm is None or self._last_creds_fingerprint != fp:
            region = next((k for k, v in const.REGIONS.items() if v == region_name), None)
            brand = next((k for k, v in const.BRANDS.items() if v == brand_name), None)
            if region is None:
                raise ValueError(f"Unsupported BLUELINK_REGION: {region_name!r}")
            if brand is None:
                raise ValueError(f"Unsupported BLUELINK_BRAND: {brand_name!r}")
            if self._last_creds_fingerprint is not None and self._last_creds_fingerprint != fp:
                # Credentials changed — allow immediate re-attempt even if breaker was open.
                self._save_circuit_state(0, 0.0)
            self._vm = VehicleManager(
                region=region,
                brand=brand,
                username=username,
                password=password,
                pin=pin,
                geocode_api_enable=False,
            )
            self._last_creds_fingerprint = fp
        return self._vm

    def reset_session(self) -> None:
        with self._lock:
            self._vm = None
            self._last_creds_fingerprint = None

    def _timeout(self, seconds):
        remaining = getattr(self, "_deadline", float("inf")) - time.monotonic()
        if remaining < 1:
            raise TimeoutError("Provider time budget exhausted")
        return min(seconds, remaining)

    def _fetch_maintenance(self, vm: VehicleManager, vid: str, ccs2: int, force: bool = False) -> List[Dict[str, Any]]:
        now = time.monotonic()
        if not force and self._cached_maintenance and (now - self._last_maintenance_fetch) < 12 * 3600:
            return self._cached_maintenance
        try:
            api = vm.api
            url = f"{api.SPA_API_URL}vehicles/{vid}/setting/alert/maintenance"
            headers = api._get_authenticated_headers(vm.token, ccs2)
            resp = api.session.get(url, headers=headers, timeout=self._timeout(15))
            if resp.status_code != 200:
                logger.warning("Bluelink maintenance alert returned HTTP %s", resp.status_code)
                return self._cached_maintenance
            data = resp.json()
            items = _dig(data, "resMsg", "mainList", default=[]) or []
            parsed = []
            for item in items:
                item_id = str(item.get("itemId") or "").strip()
                if not item_id:
                    continue
                cfg = item.get("items") or {}
                parsed.append({
                    "item_name": item_id,
                    "enabled": bool(item.get("enable", True)),
                    "interval_km": _to_int(cfg.get("distValue")) or 0,
                    "interval_months": _to_int(cfg.get("termValue")) or 0,
                })
            if parsed:
                self._cached_maintenance = parsed
                self._last_maintenance_fetch = now
        except Exception as exc:
            logger.warning("Bluelink maintenance alert fetch failed (%s)", type(exc).__name__)
        return self._cached_maintenance

    def _fetch_location_safe(
        self,
        api: Any,
        token: Any,
        vehicle: Any,
        ccs2: int,
        diag_out: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """The India client reads parked GPS. Do not send the EU /location request."""
        diag = diag_out if diag_out is not None else {}
        url = f"{api.SPA_API_URL}vehicles/{vehicle.id}/location/park"
        try:
            resp = api.session.get(url, headers=api._get_authenticated_headers(token, ccs2), timeout=self._timeout(15))
            try:
                data = resp.json()
            except ValueError:
                data = None
            code = str(_dig(data, "resCode", default=""))
            if code.isascii() and code.isdigit() and 3 <= len(code) <= 6:
                diag["park_code"] = code
            if resp.status_code != 200:
                diag["park_status"] = f"http_{resp.status_code}"
                return None
            if not isinstance(data, dict) or data.get("retCode") == "F" or data.get("error"):
                diag["park_status"] = "rejected" if isinstance(data, dict) else "invalid_response"
                return None
            msg = data.get("resMsg")
            loc = _dig(msg, "gpsDetail") or msg
            _, fix = _vehicle_fix(None, {}, loc)
            if not fix:
                diag["park_status"] = "no_valid_fix"
                return None
            diag.update(park_status="ok", park_time=fix["location_time"])
            return loc
        except Exception as exc:
            logger.warning("Parking lookup failed (%s)", type(exc).__name__)
            diag["park_status"] = "lookup_failed"
            return None

    def _safe_ccs2_call(self, vm: VehicleManager, vehicle: Any, force: bool) -> None:
        """Explicit status refresh may return an acknowledgement. Never repeat it for GPS."""
        diag: Dict[str, Any] = getattr(self, "_last_gps_diag", None)
        if not isinstance(diag, dict):
            diag = {}
            self._last_gps_diag = diag

        api = vm.api
        ccs2 = getattr(vehicle, "ccu_ccs2_protocol_support", 1) or 1
        headers = api._get_authenticated_headers(vm.token, ccs2)
        suffix = "/ccs2/carstatus" if force else "/ccs2/carstatus/latest"
        url = f"{api.SPA_API_URL}vehicles/{vehicle.id}{suffix}"
        resp = api.session.get(url, headers=headers, timeout=self._timeout(30 if force else 20))
        if resp.status_code in (401, 403):
            raise AuthenticationError(f"HTTP {resp.status_code} from Hyundai Bluelink")
        if resp.status_code == 429:
            raise APIError("HTTP 429 rate limit from Hyundai Bluelink")
        if resp.status_code >= 500:
            raise APIError(f"HTTP {resp.status_code} from Hyundai Bluelink")
        try:
            data = resp.json()
        except ValueError:
            if resp.status_code >= 400:
                raise APIError(f"Vehicle status HTTP {resp.status_code}") from None
            raise
        if resp.status_code >= 400:
            # A failed status request is neither a GPS error nor an async acknowledgement.
            code = str(_dig(data, "resCode", default=""))
            if code == "7501":
                raise AuthenticationError("Bluelink auth error (resCode=7501)")
            detail = f" (resCode={code})" if code.isascii() and code.isdigit() and 3 <= len(code) <= 6 else ""
            raise APIError(f"Vehicle status HTTP {resp.status_code}{detail}")
        if not isinstance(data, dict):
            raise ValueError("Non-object JSON from Hyundai Bluelink")

        ret_code = str(data.get("retCode") or "")
        res_code = str(data.get("resCode") or "")
        if not (res_code.isascii() and res_code.isdigit() and 3 <= len(res_code) <= 6):
            res_code = ""
        res_msg = data.get("resMsg")
        err_field = data.get("error")

        if err_field:
            err_str = str(err_field)
            if "token" in err_str.lower() and "expired" in err_str.lower():
                raise AuthenticationError("Bluelink token expired")
            raise APIError("Bluelink returned an error envelope.")

        if ret_code == "F":
            if res_code == "7501":
                raise AuthenticationError(f"Bluelink auth error (resCode={res_code})")
            raise APIError(
                f"Hyundai Bluelink rejected request (resCode={res_code or 'unknown'})."
            )

        if isinstance(res_msg, dict) and res_msg:
            api._update_vehicle_properties(vehicle, res_msg)
            park = self._fetch_location_safe(api, vm.token, vehicle, ccs2, diag_out=diag)
            # Preserve embedded GPS separately; the SDK's setter can overwrite it and
            # accepts only compact timestamps, even when an offset ISO fix is valid.
            if isinstance(getattr(vehicle, "data", None), dict):
                vehicle.data["_india_park"] = park
            source, fix = _vehicle_fix(vehicle, res_msg, park)
            diag.update(mode="last_known", selected=source,
                        fix_time=fix["location_time"] if fix else None)
            return

        logger.warning("CCS2 omitted status (code=%s)", res_code or "none")
        if force:
            # Async wake accepted or empty ack — NEVER send a second wake!
            # Read cached vehicle status once. GPS remains an independent parking lookup.
            diag["async_ack"] = True
            time.sleep(2.0)
            self._safe_ccs2_call(vm, vehicle, force=False)
            return
        raise KeyError("resMsg")

    def _primary_id(self, vm):
        # One physical vehicle per database. Never switch silently on provider reorder.
        ids = list(vm.vehicles)
        if not ids:
            raise RuntimeError("No vehicle available")
        if not self._get_meta or not self._set_meta:
            return ids[0]
        fingerprints = {hashlib.sha256(str(k).encode()).hexdigest(): k for k in ids}
        pinned = self._get_meta("primary_vehicle_digest", "")
        if not pinned:
            if len(ids) != 1:
                raise RuntimeError("Select a single primary vehicle before syncing this database")
            pinned = next(iter(fingerprints))
            self._set_meta("primary_vehicle_digest", pinned)
        if pinned not in fingerprints:
            raise RuntimeError("Primary vehicle unavailable. Sync paused to protect existing history.")
        return fingerprints[pinned]

    def _run_fetch(self, vm: VehicleManager, force: bool) -> None:
        api = getattr(vm, "api", None)
        use_safe_ccs2 = (
            isinstance(getattr(api, "SPA_API_URL", None), str)
            and hasattr(api, "_get_authenticated_headers")
            and hasattr(api, "_update_vehicle_properties")
            and bool(getattr(vm, "vehicles", None))
        )
        # The hub stores only the primary vehicle. Keep GPS diagnostics and
        # commands scoped to that same vehicle even on multi-car accounts.
        if not vm.vehicles:
            raise RuntimeError("No primary vehicle available.")
        vehicle = vm.vehicles[self._primary_id(vm)]
        if use_safe_ccs2 and getattr(vehicle, "ccu_ccs2_protocol_support", 0):
            self._safe_ccs2_call(vm, vehicle, force=force)
        elif force:
            vm.force_refresh_vehicle_state(vehicle.id)
        else:
            vm.update_vehicle_with_cached_state(vehicle.id)

    def fetch_telemetry(self, force: bool = False, refresh_maintenance: bool = False) -> Dict[str, Any]:
        """
        Fetch cached (non-intrusive) or forced (wake-car) telemetry.
        Never retries force=True on timeout/connection drop to avoid double-waking the 12V modem.
        """
        with self._lock:
            self._last_gps_diag = {}
            self._deadline = time.monotonic() + 40
            self._check_circuit_breaker()
            vm = self._ensure_vm()
            try:
                vm.check_and_refresh_token()
            except AuthenticationError as exc:
                self._record_auth_failure()
                raise RuntimeError(
                    "Hyundai Bluelink login failed. Verify your password or check the Bluelink mobile app for prompts (e.g., expired password)."
                ) from exc

            try:
                self._run_fetch(vm, force=force)
                if any(self._load_circuit_state()):
                    self._save_circuit_state(0, 0.0)
            except AuthenticationError as exc:
                self._record_auth_failure()
                raise RuntimeError("Hyundai Bluelink session expired — auth backoff updated.") from exc
            except APIError as exc:
                if "429" in str(exc) or "rate" in str(exc).lower():
                    streak, _ = self._load_circuit_state()
                    self._save_circuit_state(streak, time.time() + 300)
                raise RuntimeError(f"Hyundai Bluelink API error: {exc}") from exc
            except (ConnectionError, OSError, TimeoutError, KeyError, ValueError) as exc:
                if force:
                    self._vm = None
                    if isinstance(exc, (KeyError, ValueError)):
                        raise RuntimeError(
                            f"Hyundai Bluelink returned an incomplete response ({exc}) during Wake Car — NOT auto-retrying to protect the 12V battery."
                        ) from exc
                    raise RuntimeError(
                        "Connection dropped during Wake Car — NOT auto-retrying to prevent double-waking the 12V modem. Wait and check Refresh (cached) first."
                    ) from exc
                self._timeout(1)
                logger.warning("Transient cached fetch error (%s), retrying once", type(exc).__name__)
                self._vm = None
                try:
                    vm = self._ensure_vm()
                    vm.check_and_refresh_token()
                    self._run_fetch(vm, force=False)
                    self._save_circuit_state(0, 0.0)
                except AuthenticationError as auth_exc:
                    self._record_auth_failure()
                    raise RuntimeError("Hyundai Bluelink login failed during retry.") from auth_exc
                except APIError as api_exc:
                    if "429" in str(api_exc) or "rate" in str(api_exc).lower():
                        streak, _ = self._load_circuit_state()
                        self._save_circuit_state(streak, time.time() + 300)
                    raise RuntimeError(f"Hyundai Bluelink API error during retry: {api_exc}") from api_exc
                except (KeyError, ValueError) as shape_exc:
                    raise RuntimeError(
                        f"Hyundai Bluelink returned an incomplete response ({shape_exc}) — upstream cloud cache may be temporarily unavailable. Will retry on next cycle."
                    ) from shape_exc

            if not vm.vehicles:
                raise RuntimeError("No vehicles returned for this Bluelink account.")

            vid = self._primary_id(vm)
            vehicle = vm.vehicles[vid]
            mode = "force" if force else "cached"
            snapshot = _extract_snapshot(vehicle, mode=mode)
            if not snapshot["vehicle_time"]:
                raise RuntimeError("Vehicle observation time unavailable")
            self._last_gps_diag["fix_time"] = (snapshot.get("location") or {}).get("location_time")
            maintenance = self._fetch_maintenance(
                vm,
                vid,
                getattr(vehicle, "ccu_ccs2_protocol_support", 1) or 1,
                force=refresh_maintenance,
            )
            return {
                "snapshot": snapshot,
                "maintenance": maintenance,
                "gps_diag": dict(getattr(self, "_last_gps_diag", {}) or {}),
                "vehicle_meta": {
                    "name": getattr(vehicle, "name", "Venue") or "Venue",
                    "model": getattr(vehicle, "model", "Venue HX8") or "Venue HX8",
                    "engine_type": str(getattr(vehicle, "engine_type", "ICE")).split(".")[-1],
                    "ccs2_support": bool(getattr(vehicle, "ccu_ccs2_protocol_support", 1)),
                },
            }

    def fetch_official_trips(self, yyyymm: Optional[str] = None) -> Dict[str, Any]:
        """Query Hyundai India /tripinfo while honoring the auth circuit breaker."""
        target_month = yyyymm or datetime.now(IST).strftime("%Y%m")
        with self._lock:
            self._check_circuit_breaker()
            try:
                vm = self._ensure_vm()
                vm.check_and_refresh_token()
                if not vm.vehicles:
                    return {"month": target_month, "days": [], "available": False}
                vid = self._primary_id(vm)
                vehicle = vm.vehicles[vid]
                vm.update_month_trip_info(vid, target_month)
                mt = getattr(vehicle, "month_trip_info", None)
                days = mt.day_list if mt and mt.day_list else []
                return {
                    "month": target_month,
                    "day_count": len(days),
                    "available": len(days) > 0,
                }
            except AuthenticationError as exc:
                self._record_auth_failure()
                raise RuntimeError("Hyundai Bluelink auth failed during tripinfo probe.") from exc

    def pin_configured(self) -> bool:
        """Return True iff server-side BLUELINK_PIN is set (never exposes value)."""
        return bool(_read_env_or_user_reg("BLUELINK_PIN"))

    def execute_remote_command(
        self,
        action: str,
        *,
        temp_c: float = 25.0,
        duration_min: int = 5,
        ac_mode: str = "on",
        defrost: bool = False,
        rear_heat: bool = False,
        pin_override: Optional[str] = None,
        last_known_temp_c: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Execute one explicit user-confirmed Hyundai Bluelink remote command.
        Never retries, never logs or stores PINs, and honors the auth circuit breaker.
        """
        act = str(action or "").strip().lower()
        if act not in VALID_REMOTE_ACTIONS:
            raise ValueError(f"Unsupported remote action: {act!r}")
        ac = str(ac_mode or "on").strip().lower()
        if ac not in ("on", "off", "last"):
            raise ValueError("ac_mode must be 'on', 'off', or 'last'.")
        if not isinstance(duration_min, int) or isinstance(duration_min, bool) or not (1 <= duration_min <= 10):
            raise ValueError("duration_min must be an integer between 1 and 10.")
        try:
            t_val = float(temp_c)
        except (TypeError, ValueError) as exc:
            raise ValueError("temp_c must be a valid number.") from exc
        if not math.isfinite(t_val):
            raise ValueError("temp_c must be finite.")
        # Hyundai India KiaUvoApiIN.temperature_range is 14.0..29.5 C in 0.5 C steps.
        target_temp = round(max(14.0, min(29.5, round(t_val * 2.0) / 2.0)), 1)
        if ac == "last":
            base_last = last_known_temp_c if isinstance(last_known_temp_c, (int, float)) and math.isfinite(last_known_temp_c) else 22.0
            target_temp = round(max(14.0, min(29.5, round(float(base_last) * 2.0) / 2.0)), 1)

        pin_clean: Optional[str] = None
        if pin_override is not None and str(pin_override).strip() != "":
            p = str(pin_override).strip()
            if not (p.isascii() and p.isdigit() and 4 <= len(p) <= 6):
                raise ValueError("Bluelink PIN must be 4 to 6 digits.")
            pin_clean = p

        with self._lock:
            self._deadline = time.monotonic() + 25
            self._check_circuit_breaker()
            vm = self._ensure_vm()
            try:
                vm.check_and_refresh_token()
            except AuthenticationError as exc:
                self._record_auth_failure()
                raise RuntimeError("Hyundai Bluelink login failed. Verify credentials.") from exc
            if not vm.vehicles:
                raise RuntimeError("No primary vehicle available.")
            vid = self._primary_id(vm)
            needs_pin = act in ("lock", "unlock", "stop_engine", "lights", "lights_horn")
            token = getattr(vm, "token", None)
            prev_pin = getattr(token, "pin", None) if token is not None else None
            prev_ctrl = getattr(token, "control_token", None) if token is not None else None
            prev_exp = getattr(token, "control_token_expiry", 0) if token is not None else 0
            effective_pin = pin_clean or prev_pin or _read_env_or_user_reg("BLUELINK_PIN")
            if needs_pin and not effective_pin:
                raise ValueError("Enter your 4-digit Bluelink PIN (or configure BLUELINK_PIN on the server).")

            # Apply transient PIN override safely without persisting it anywhere.
            swapped_pin = False
            if token is not None and pin_clean:
                token.pin = pin_clean
                token.control_token = None
                token.control_token_expiry = 0
                swapped_pin = True

            try:
                if act == "lock":
                    vm.lock(vid)
                    summary = "Lock command sent."
                elif act == "unlock":
                    vm.unlock(vid)
                    summary = "Unlock command sent."
                elif act == "lights":
                    vm.start_hazard_lights(vid)
                    summary = "Hazard lights command sent."
                elif act == "lights_horn":
                    vm.start_hazard_lights_and_horn(vid)
                    summary = "Lights & horn command sent."
                elif act == "stop_engine":
                    vm.stop_climate(vid)
                    summary = "Stop engine / climate command sent."
                else:
                    opts = ClimateRequestOptions(
                        set_temp=target_temp,
                        duration=duration_min,
                        defrost=bool(defrost),
                        climate=(ac != "off"),
                        heating=1 if rear_heat else 0,
                    )
                    vm.start_climate(vid, opts)
                    mode_lbl = "AC Off" if ac == "off" else f"{target_temp:.1f}°C ({'Last Temp' if ac == 'last' else 'AC On'})"
                    extras = [x for x, on in (("Front Defog", defrost), ("Rear Heat", rear_heat)) if on]
                    extra_txt = f" · {', '.join(extras)}" if extras else ""
                    summary = f"Start engine sent · {mode_lbl} · {duration_min}m{extra_txt}."
                return {"ok": True, "action": act, "outcome": "sent", "summary": summary}
            except AuthenticationError as exc:
                self._record_auth_failure()
                raise RuntimeError("Bluelink authentication failed — command rejected.") from exc
            except RequestTimeoutError as exc:
                self._vm = None
                exc_name = _safe_exc_name(exc)
                raise TimeoutError(
                    f"Remote command outcome unknown ({exc_name}). Check vehicle status before retrying."
                ) from exc
            except APIError as exc:
                if "429" in str(exc) or "rate" in str(exc).lower():
                    streak, _ = self._load_circuit_state()
                    self._save_circuit_state(streak, time.time() + 300)
                msg = str(exc)
                if "pin" in msg.lower():
                    raise RemotePinRejectedError("PIN verification failed. Double-check your Bluelink PIN.") from exc
                exc_name = _safe_exc_name(exc)
                res_code = _safe_res_code(exc)
                suffix = f" ({exc_name}, code {res_code})" if res_code else f" ({exc_name})"
                raise RemoteCommandRejectedError(
                    f"Hyundai Bluelink rejected the remote command{suffix}.",
                    exc_type=exc_name,
                    res_code=res_code,
                ) from exc
            except (ConnectionError, OSError, TimeoutError) as exc:
                self._vm = None
                raise TimeoutError("Remote command outcome unknown (connection dropped). Check vehicle status before retrying.") from exc
            finally:
                if swapped_pin and token is not None:
                    token.pin = prev_pin
                    token.control_token = prev_ctrl
                    token.control_token_expiry = prev_exp

    def probe_live_location(self) -> Dict[str, Any]:
        """Single zero-retry experimental GET /vehicles/{id}/location call for Hyundai India."""
        with self._lock:
            self._deadline = time.monotonic() + 105
            self._check_circuit_breaker()
            vm = self._ensure_vm()
            try:
                vm.check_and_refresh_token()
            except AuthenticationError:
                self._record_auth_failure()
                return {"ok": False, "outcome": "auth_error", "http_status": 401, "res_code": "", "tz_detected": "",
                        "error": "Hyundai Bluelink login failed. Verify credentials."}
            if not vm.vehicles:
                return {"ok": False, "outcome": "no_vehicle", "http_status": None, "res_code": "", "tz_detected": "",
                        "error": "No primary vehicle available."}
            vid = self._primary_id(vm)
            vehicle = vm.vehicles[vid]
            api = vm.api
            ccs2 = getattr(vehicle, "ccu_ccs2_protocol_support", 1) or 1
            url = f"{api.SPA_API_URL}vehicles/{vehicle.id}/location"
            read_timeout = self._timeout(90)
            connect_timeout = min(10.0, read_timeout)
            t0 = time.monotonic()
            try:
                resp = api.session.get(
                    url,
                    headers=api._get_authenticated_headers(vm.token, ccs2),
                    timeout=(connect_timeout, read_timeout),
                )
            except (TimeoutError, requests.exceptions.Timeout, RequestTimeoutError) as exc:
                elapsed_s = round(max(0.0, time.monotonic() - t0), 1)
                self._vm = None
                exc_name = _safe_exc_name(exc)
                logger.warning("Live GPS locate timeout (%s, %.1fs)", exc_name, elapsed_s)
                return {"ok": False, "outcome": "timeout", "http_status": None, "res_code": "", "tz_detected": "",
                        "exc_type": exc_name, "elapsed_s": elapsed_s,
                        "error": f"Hyundai India GET /location timed out ({exc_name} after {elapsed_s:.1f}s) — paused 15m, NOT auto-retrying."}
            except Exception as exc:
                elapsed_s = round(max(0.0, time.monotonic() - t0), 1)
                if isinstance(exc, (requests.exceptions.ConnectionError, OSError)):
                    self._vm = None
                exc_name = _safe_exc_name(exc)
                logger.warning("Live GPS locate transport error (%s, %.1fs)", exc_name, elapsed_s)
                return {"ok": False, "outcome": "transport_error", "http_status": None, "res_code": "", "tz_detected": "",
                        "exc_type": exc_name, "elapsed_s": elapsed_s,
                        "error": f"Live GPS locate failed ({exc_name} after {elapsed_s:.1f}s) — NOT auto-retrying."}

            elapsed_s = round(max(0.0, time.monotonic() - t0), 1)
            status = int(getattr(resp, "status_code", 0) or 0)
            try:
                data = resp.json()
            except ValueError:
                data = None
            raw_code = str(_dig(data, "resCode", default="")) if isinstance(data, dict) else ""
            res_code = raw_code if (raw_code.isascii() and raw_code.isdigit() and 3 <= len(raw_code) <= 6) else ""
            if status in (401, 403) or res_code == "7501":
                self._record_auth_failure()
                return {"ok": False, "outcome": "auth_error", "http_status": status, "res_code": res_code, "tz_detected": "",
                        "elapsed_s": elapsed_s,
                        "error": f"Live GPS locate auth rejected (HTTP {status})."}
            if status == 429:
                return {"ok": False, "outcome": "rate_limited", "http_status": 429, "res_code": res_code, "tz_detected": "",
                        "elapsed_s": elapsed_s,
                        "error": "Hyundai rate-limited live GPS locate (HTTP 429). Paused 30m."}
            if status in (404, 405, 501):
                return {"ok": False, "outcome": "unsupported", "http_status": status, "res_code": res_code, "tz_detected": "",
                        "elapsed_s": elapsed_s,
                        "error": f"Live GPS endpoint not supported on India CCS2 (HTTP {status}). Paused 24h."}
            if status != 200 or not isinstance(data, dict):
                return {"ok": False, "outcome": "http_error", "http_status": status, "res_code": res_code, "tz_detected": "",
                        "elapsed_s": elapsed_s,
                        "error": f"Live GPS locate returned HTTP {status}."}
            if data.get("retCode") == "F" or data.get("error"):
                return {"ok": False, "outcome": "rejected", "http_status": status, "res_code": res_code, "tz_detected": "",
                        "elapsed_s": elapsed_s,
                        "error": f"Hyundai rejected live GPS locate (resCode={res_code or 'unknown'}). Paused 15m."}
            msg = data.get("resMsg")
            loc = _dig(msg, "gpsDetail") or msg if isinstance(msg, dict) else None
            if not isinstance(loc, dict):
                return {"ok": False, "outcome": "no_valid_fix", "http_status": status, "res_code": res_code, "tz_detected": "",
                        "elapsed_s": elapsed_s,
                        "error": "Hyundai returned HTTP 200 with no GPS payload."}
            fix_time, tz_detected = _parse_live_location_time(_dig(loc, "time"))
            lat, lon = _gps_number(_dig(loc, "coord", "lat")), _gps_number(_dig(loc, "coord", "lon"))
            if (not fix_time or lat is None or lon is None or abs(lat) > 90 or abs(lon) > 180
                    or (abs(lat) <= 0.001 and abs(lon) <= 0.001)):
                return {"ok": False, "outcome": "no_valid_fix", "http_status": status, "res_code": res_code, "tz_detected": tz_detected,
                        "elapsed_s": elapsed_s,
                        "error": f"Hyundai returned HTTP 200 without a valid dated fix (tz={tz_detected})."}
            alt, heading, speed = map(_gps_number, (_dig(loc, "coord", "alt"), _dig(loc, "head"), _dig(loc, "speed", "value")))
            fix = {
                "location_time": fix_time,
                "lat": lat,
                "lon": lon,
                "alt_m": alt if alt is not None and -500 <= alt <= 9000 else None,
                "heading_deg": heading if heading is not None and 0 <= heading < 360 else None,
                "gps_speed_kmh": speed if speed is not None and 0 <= speed <= 350 else None,
            }
            return {"ok": True, "outcome": "ok", "http_status": status, "res_code": res_code, "tz_detected": tz_detected,
                    "elapsed_s": elapsed_s, "fix": fix}
