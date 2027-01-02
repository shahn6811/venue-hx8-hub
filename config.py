from pathlib import Path
import os

APP_NAME = "Venue HX8 Hub"
APP_VERSION = "3.3.0"
SCHEMA_VERSION = 3

BASE_DIR = Path(__file__).resolve().parent
_DEFAULT_DATA_DIR = Path("/tmp/venue_data") if os.environ.get("VERCEL") else (BASE_DIR / "data")
DATA_DIR = Path(os.environ.get("TELEMETRY_DATA_DIR") or _DEFAULT_DATA_DIR)
TELEMETRY_DB_FILE = DATA_DIR / "telemetry.db"
TELEMETRY_LOG_FILE = DATA_DIR / "telemetry_export.json"
FUELIO_SEED_CSV = DATA_DIR / "fuelio_import_seed.csv"

UPLOADS_DIR = DATA_DIR / "uploads"
DOCUMENTS_DIR = DATA_DIR / "documents"
BACKUPS_DIR = DATA_DIR / "backups"
BACKUPS_DAILY_DIR = BACKUPS_DIR / "daily"
BACKUPS_WEEKLY_DIR = BACKUPS_DIR / "weekly"
BACKUPS_PREMIGRATION_DIR = BACKUPS_DIR / "pre_migration"
LOGS_DIR = DATA_DIR / "logs"

HOST = os.environ.get("TELEMETRY_HOST", "127.0.0.1")
PORT = int(os.environ.get("TELEMETRY_PORT") or os.environ.get("PORT") or "5000")
DEBUG = os.environ.get("TELEMETRY_DEBUG", "false").lower() in ("1", "true", "yes")

# Authoritative 12V battery wake & remote-start safety policy (server-enforced).
MIN_WAKE_12V_PCT = 65
DAILY_WAKE_BUDGET = 6
STALE_12V_MAX_HOURS = 24
# Experimental manual-only GET /location probe guardrails (server-enforced).
LOCATE_COOLDOWN_S = 300
DAILY_LOCATE_BUDGET = 6

DEFAULT_SETTINGS = {
    "auto_poll_enabled": True,
    "driving_interval_s": 25,
    "idle_interval_s": 180,
    "parked_interval_s": 180,
    "sleep_interval_s": 600,
    "force_cooldown_s": 120,
    "tank_capacity_l": float(os.environ.get("TANK_CAPACITY_LITERS", "45.0")),
    "journey_gap_min": 20,
    "refuel_jump_pct": 8,
    "low_12v_alert_pct": 75,
    "high_dust_alert": 100,
    "monthly_budget_inr": 10000.0,
    "reimburse_rate_per_km": 12.0,
    "merge_stop_gap_min": 6,
    "track_business_mileage": False,
    "notify_quiet_hours": True,
}

LEGACY_JSONL_FILE = Path(r"C:\Users\Administrator\Desktop\venue_log.jsonl")
LEGACY_DESKTOP_JSON_FILE = Path(r"C:\Users\Administrator\Desktop\venue-ccs2-telemetry\data\telemetry_logs.json")
