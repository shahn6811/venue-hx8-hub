from __future__ import annotations

from datetime import datetime, timedelta
import gzip
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import secrets
import sqlite3
import tempfile
import threading
import time
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlparse
import uuid

from flask import g, Flask, Response, after_this_request, jsonify, redirect, render_template, request, send_file, send_from_directory, session, stream_with_context
from werkzeug.utils import secure_filename

from ai_assistant import (
    active_model_list,
    ai_configured,
    check_ai_rate_limit,
    compute_proactive_insights,
    default_model_id,
    list_available_models,
    provider_status,
    run_chat_json,
    sanitize_model_id,
    stream_chat_events,
)
from bluelink_client import BluelinkClient, RemotePinRejectedError
from config import (
    APP_NAME,
    APP_VERSION,
    DAILY_LOCATE_BUDGET,
    DEBUG,
    FUELIO_SEED_CSV,
    HOST,
    LOCATE_COOLDOWN_S,
    LOGS_DIR,
    MIN_WAKE_12V_PCT,
    PORT,
    STALE_12V_MAX_HOURS,
    TELEMETRY_DB_FILE,
    TELEMETRY_LOG_FILE,
)
from db_manager import preflight, DatabaseManager, is_turso_enabled, online_sqlite_backup
from external_apis import (
    fetch_air_quality,
    fetch_enhanced_road_route,
    fetch_nearby_stations,
    fetch_nominatim_search,
    fetch_osrm_road_route,
    fetch_stations_on_route,
    fetch_weather,
    set_external_cache_backend,
)
from features import get_feature_flags, get_feature_registry_with_state, normalize_flags
from india_features import compute_india_insights
from fuelio_store import FuelioStore
from logger_setup import setup_logger
from notifier import (
    CarAlertEvaluator,
    _in_quiet_hours,
    build_test_alert,
    channel_status as notifier_channels,
    get_alert_types,
    is_configured as notifier_configured,
    is_valid_expo_token,
    send_notification,
)
from poller import AdaptivePoller
from reports import REPORT_CATALOG, render_report_html
from smart_analytics import compute_smart_insights
from smart_features import (
    build_service_brief,
    compute_trip_plan,
    compute_trip_split,
    evaluate_valet_rules, can_anchor,
    ocr_receipt_image,
    parse_fastag_sms,
    parse_receipt_text,
    render_service_brief_html,
)
from itsdangerous import BadData, URLSafeTimedSerializer
from hybrid_gps import read_live_phone_trip, read_track, save_points, prune_tracks
from telemetry_store import TelemetryStore
from scripts.recovery import digest_json
from time_utils import IST, parse_dt
from trip_rules import TripConflict, revision
from vault_store import CarSuperAppStore

logger = setup_logger(LOGS_DIR)
STARTED_AT = time.time()
BUILD_SHA = (os.environ.get("VERCEL_GIT_COMMIT_SHA") or os.environ.get("GITHUB_SHA") or "").strip()[:7] or "local"

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024  # 25 MB for PDFs / receipt photos / backups
_passcode_cfg = os.environ.get("VENUE_PASSCODE", "").strip()
_flask_secret_env = os.environ.get("FLASK_SECRET_KEY", "").strip()
if _passcode_cfg and not _flask_secret_env:
    log_fn = logger.critical if os.environ.get("VERCEL") else logger.warning
    log_fn(
        "FLASK_SECRET_KEY is not set; using derived fallback. Set a strong random FLASK_SECRET_KEY in production env vars."
    )
app.secret_key = (
    _flask_secret_env
    or hashlib.sha256(f"venue-hx8-session:{_passcode_cfg or 'local'}".encode("utf-8")).hexdigest()
)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=bool(os.environ.get("VERCEL") or os.environ.get("VENUE_FORCE_SECURE_COOKIE") == "1"),
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
)

# Initialize stores & run startup integrity + versioned migrations (with pre-migration backup!)
preflight(TELEMETRY_DB_FILE)
store = TelemetryStore(TELEMETRY_DB_FILE, TELEMETRY_LOG_FILE)
fuelio = FuelioStore(TELEMETRY_DB_FILE, seed_csv_path=FUELIO_SEED_CSV)
db_mgr = DatabaseManager(TELEMETRY_DB_FILE)
vault = CarSuperAppStore(db_mgr)
client = BluelinkClient(
    get_meta=lambda k, d=None: store.get_runtime_meta(k, d),
    set_meta=lambda k, v: store.set_runtime_meta(k, v),
)
poller = AdaptivePoller(client, store)
alert_evaluator = CarAlertEvaluator(
    get_meta=lambda k, d=None: store.get_runtime_meta(k, d),
    set_meta=lambda k, v: store.set_runtime_meta(k, v),
)

_SENTRY_INITIALIZED = False


def _ext_cache_get(key: str):
    try:
        with db_mgr._lock, db_mgr.connect() as conn:
            row = conn.execute(
                "SELECT expires_at, payload_json FROM external_api_cache WHERE cache_key = ?",
                (key,),
            ).fetchone()
            if row and float(row["expires_at"]) > time.time():
                return (float(row["expires_at"]), json.loads(row["payload_json"]))
    except Exception:
        pass
    return None


def _ext_cache_set(key: str, expires_at: float, payload: Any) -> None:
    try:
        raw = json.dumps(payload)
        if len(raw) > 512_000:
            return
        with db_mgr._lock, db_mgr.connect() as conn:
            conn.execute(
                "INSERT INTO external_api_cache (cache_key, expires_at, payload_json) VALUES (?, ?, ?) "
                "ON CONFLICT(cache_key) DO UPDATE SET expires_at=excluded.expires_at, payload_json=excluded.payload_json",
                (key, float(expires_at), raw),
            )
            conn.execute("DELETE FROM external_api_cache WHERE expires_at < ?", (time.time(),))
    except Exception:
        pass


set_external_cache_backend(_ext_cache_get, _ext_cache_set)


def _get_expo_push_tokens() -> list[str]:
    if not get_feature_flags(store.get_runtime_meta).get("expo_push_alerts"):
        return []
    raw = store.get_runtime_meta("expo_push_tokens", [])
    if not isinstance(raw, list):
        return []
    return [t for t in raw if isinstance(t, str) and is_valid_expo_token(t)][:10]


def _sentry_sdk_installed() -> bool:
    import importlib.util
    return importlib.util.find_spec("sentry_sdk") is not None


def _get_integration_status() -> dict[str, bool]:
    """Boolean readiness flags only — never exposes secret values."""
    return {
        "open_meteo_aqi": True,
        "overpass_mirrors": True,
        "carto_tiles": bool(os.environ.get("CARTO_BASEMAPS_API_KEY", "").strip()),
        "geoapify": bool(os.environ.get("GEOAPIFY_API_KEY", "").strip()),
        "locationiq": bool(os.environ.get("LOCATIONIQ_API_KEY", "").strip()),
        "ors": bool(os.environ.get("ORS_API_KEY", "").strip()),
        "gemini_ocr": bool(os.environ.get("GEMINI_API_KEY", "").strip()),
        "gemini_ai": ai_configured(),
        "groq_ai": bool(os.environ.get("GROQ_API_KEY", "").strip()),
        "openrouter_ai": bool(os.environ.get("OPENROUTER_API_KEY", "").strip()),
        "ocr_space": bool(os.environ.get("OCR_SPACE_API_KEY", "").strip()),
        "expo_push": True,
        "expo_push_tokens": len(_get_expo_push_tokens()) > 0,
        "sentry_dsn": bool(os.environ.get("SENTRY_DSN", "").strip()),
        "sentry_sdk": _sentry_sdk_installed(),
    }


def _scrub_sentry_event(event: dict[str, Any], _hint: Any = None) -> dict[str, Any]:
    redact_keys = {
        "vin", "vinid", "token", "accesstoken", "refreshtoken", "passcode", "password",
        "pin", "authorization", "cookie", "set-cookie", "x-fastag-key", "fastag_key",
        "lat", "lon", "latitude", "longitude", "api_key", "apikey", "secret", "deviceid",
    }

    def _scrub(obj: Any, depth: int = 0) -> Any:
        if depth > 8:
            return "[TRUNCATED]"
        if isinstance(obj, dict):
            out = {}
            for k, v in obj.items():
                norm_k = str(k).lower()
                if norm_k in redact_keys or norm_k.replace("_", "").replace("-", "") in redact_keys:
                    out[k] = "[REDACTED]"
                else:
                    out[k] = _scrub(v, depth + 1)
            return out
        if isinstance(obj, list):
            return [_scrub(item, depth + 1) for item in obj]
        return obj

    req = event.get("request")
    if isinstance(req, dict):
        req.pop("query_string", None)
        event["request"] = _scrub(req)
    for section in ("extra", "breadcrumbs", "contexts", "exception"):
        if section in event and event[section] is not None:
            event[section] = _scrub(event[section])
    return event


def _maybe_init_sentry() -> bool:
    global _SENTRY_INITIALIZED
    if _SENTRY_INITIALIZED:
        return True
    dsn = os.environ.get("SENTRY_DSN", "").strip()
    if not dsn or not get_feature_flags(store.get_runtime_meta).get("sentry_telemetry"):
        return False
    try:
        import sentry_sdk  # type: ignore[import-not-found]
        sentry_sdk.init(dsn=dsn, send_default_pii=False, traces_sample_rate=0.05, before_send=_scrub_sentry_event)
        _SENTRY_INITIALIZED = True
        return True
    except Exception:
        return False


_maybe_init_sentry()


_DEFAULT_EMERGENCY_CARD = {
    "rsa_name": "Hyundai Road Side Assistance",
    "rsa_phone": "1800-11-4645",
    "insurer_name": "",
    "insurer_phone": "",
    "policy_number": "",
    "towing_phone": "",
    "ice_name": "",
    "ice_phone": "",
    "blood_group": "",
    "notes": "",
}


def _evaluate_proactive_alerts() -> None:
    valet_raw = store.get_runtime_meta("valet_mode", {})
    valet_enabled = isinstance(valet_raw, dict) and valet_raw.get("enabled")
    expo_tokens = _get_expo_push_tokens()
    has_notifier = notifier_configured(expo_tokens)
    if not valet_enabled and not has_notifier:
        return
    dash = _build_dashboard(limit=30, light=True)
    if valet_enabled:
        ev_res = evaluate_valet_rules(valet_raw, dash.get("latest"))
        store.set_runtime_meta("valet_mode", ev_res["cfg"])
        if has_notifier:
            for v in ev_res["violations"]:
                send_notification(v["title"], v["body"], priority=v["priority"], expo_tokens=expo_tokens)
    if not has_notifier:
        return
    s = dash.get("settings") or {}
    alert_evaluator.evaluate(
        latest=dash.get("latest"),
        smart=dash.get("smart"),
        draft_refuels=(dash.get("fuelio") or {}).get("draft_refuels") or [],
        reminders=(dash.get("fuelio") or {}).get("reminders") or [],
        low_12v_pct=int(s.get("low_12v_alert_pct") or 75),
        quiet_hours=bool(s.get("notify_quiet_hours", True)),
        expo_tokens=expo_tokens,
        high_dust_alert=int(s.get("high_dust_alert") or 100),
    )


poller.set_alert_callback(_evaluate_proactive_alerts)

ALLOWED_UPLOAD_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".pdf", ".heic"}
API_TOKEN = os.environ.get("VENUE_API_TOKEN", "").strip()
_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_PUBLIC_API_PATHS = {"/api/health", "/api/auth/login", "/api/webhooks/fastag"}
_MOBILE_TOKEN_TTL_S = 90 * 24 * 3600
_SIGNED_URL_TTL_S = 300
_PASSCODE_MAX_IP_FAILS = 8
_PASSCODE_IP_LOCKOUT_S = 15 * 60
_ADMIN_API_PATHS = {
    "/api/backup/restore",
    "/api/trash/purge",
    "/api/export/db",
    "/api/export/backup",
    "/api/export/json",
    "/api/export/blobs",
    "/api/backup/verified",
    "/api/backup/zip",
    "/api/webhooks/fastag/rotate-key",
    "/api/auth/revoke-all",
}
_SIGNED_PATH_ALLOW_PREFIXES = (
    "/api/reports/generate/",
    "/api/reports/service-brief",
    "/api/documents/file/",
)
_MAGIC_SIGNATURES = {
    ".png": (b"\x89PNG\r\n\x1a\n", "image/png"),
    ".jpg": (b"\xff\xd8\xff", "image/jpeg"),
    ".jpeg": (b"\xff\xd8\xff", "image/jpeg"),
    ".gif": (b"GIF8", "image/gif"),
    ".pdf": (b"%PDF-", "application/pdf"),
}


def start_background_services() -> None:
    prune_tracks(db_mgr)
    db_mgr.maybe_daily_backup(keep_days=30)
    db_mgr.maybe_weekly_zip_backup(keep_weeks=12)
    if (
        not os.environ.get("VERCEL")
        and (not DEBUG or os.environ.get("WERKZEUG_RUN_MAIN") == "true")
    ):
        if os.environ.get("VENUE_DISABLE_POLLER") != "1":
            poller.start()
        if not is_turso_enabled():
            def maintain_backups():
                while True:
                    time.sleep(3600)
                    db_mgr.maybe_daily_backup()
                    db_mgr.maybe_weekly_zip_backup()
            threading.Thread(target=maintain_backups, daemon=True, name="backup-rotation").start()


def _is_loopback(addr: str) -> bool:
    return addr in ("127.0.0.1", "::1")


def _int_arg(name: str, default: int, lo: int, hi: int) -> int:
    raw = request.args.get(name)
    if raw is None or raw == "":
        return default
    try:
        v = int(raw)
    except ValueError as exc:
        raise ValueError(f"Query parameter '{name}' must be an integer.") from exc
    return max(lo, min(hi, v))


def _validate_lat_lon(lat_raw: Any, lon_raw: Any) -> tuple[float, float]:
    lat, lon = float(lat_raw), float(lon_raw)
    if not (math.isfinite(lat) and math.isfinite(lon)):
        raise ValueError("lat and lon must be finite numbers.")
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        raise ValueError("lat must be in [-90, 90] and lon in [-180, 180].")
    return lat, lon


def _validate_upload_bytes(ext: str, stream) -> str:
    head = stream.read(16)
    stream.seek(0)
    if ext == ".webp":
        if not (len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP"):
            raise ValueError("Invalid WEBP file content.")
        return "image/webp"
    if ext == ".heic":
        if not (len(head) >= 12 and head[4:8] == b"ftyp"):
            raise ValueError("Invalid HEIC file content.")
        return "image/heic"
    sig = _MAGIC_SIGNATURES.get(ext)
    if not sig or not head.startswith(sig[0]):
        raise ValueError(f"File content does not match extension {ext}.")
    return sig[1]


def _json_dict() -> dict[str, Any]:
    raw = request.get_json(silent=True)
    return raw if isinstance(raw, dict) else {}


def _serve_safe_file(directory: Path, filename: str, kind: str = "upload") -> Response:
    safe_name = Path(filename).name
    if not db_mgr.is_file_active(kind, safe_name):
        return jsonify({"error": "File not found."}), 404
    ext = Path(safe_name).suffix.lower()
    as_att = ext in (".pdf", ".heic")
    fp = directory / safe_name
    blob = db_mgr.get_file_blob(safe_name)
    if not blob and fp.is_file():
        resp = send_from_directory(directory, safe_name, as_attachment=as_att)
    else:
        if not blob:
            return jsonify({"error": "File not found."}), 404
        import io
        resp = send_file(
            io.BytesIO(bytes(blob["data"])),
            mimetype=blob.get("mime_type") or "application/octet-stream",
            as_attachment=as_att,
            download_name=blob.get("original_name") or safe_name,
        )
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Content-Security-Policy"] = "default-src 'none'; img-src 'self'; sandbox"
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


def _get_client_ip() -> str:
    # Trust proxy headers only when deployed behind a known reverse proxy (Vercel or explicit opt-in).
    if os.environ.get("VERCEL"):
        vercel_fwd = (request.headers.get("X-Vercel-Forwarded-For") or "").strip()
        if vercel_fwd:
            parts = [p.strip() for p in vercel_fwd.split(",") if p.strip()]
            if parts:
                return parts[0][:64]
    if os.environ.get("VERCEL") or os.environ.get("VENUE_TRUST_PROXY") == "1":
        real_ip = (request.headers.get("X-Real-IP") or "").strip()
        if real_ip:
            return real_ip[:64]
        fwd = (request.headers.get("X-Forwarded-For") or "").strip()
        if fwd:
            parts = [p.strip() for p in fwd.split(",") if p.strip()]
            if parts:
                return parts[-1][:64]
    return (request.remote_addr or "unknown")[:64]


def _get_token_epoch() -> int:
    try:
        return int(store.get_runtime_meta("auth_token_epoch", 0) or 0)
    except (ValueError, TypeError):
        return 0


def _mobile_token_key(passcode: str, epoch: int | None = None) -> bytes:
    secret = str(app.secret_key or "")
    ep = _get_token_epoch() if epoch is None else epoch
    return hashlib.sha256(f"venue-mobile-v1:{secret}:{passcode}:ep{ep}".encode("utf-8")).digest()


def _issue_mobile_token(passcode: str, ttl_s: int = _MOBILE_TOKEN_TTL_S) -> str:
    exp = int(time.time()) + ttl_s
    jti = secrets.token_hex(8)
    payload = f"vm1.{exp}.{jti}"
    sig = hmac.new(_mobile_token_key(passcode), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _extract_bearer_token() -> str:
    auth = request.headers.get("Authorization", "")
    return auth[7:].strip() if auth.startswith("Bearer ") else request.headers.get("X-Venue-Token", "").strip()


def _revoke_token_jti(provided: str) -> bool:
    parts = provided.split(".")
    if len(parts) != 4 or parts[0] != "vm1":
        return False
    _, exp_s, jti, _ = parts
    try:
        exp = int(exp_s)
    except ValueError:
        return False
    now_i = int(time.time())
    with db_mgr._lock, db_mgr.connect() as conn:
        if hasattr(conn, "execute_batch"):
            conn.execute_batch([
                ("DELETE FROM revoked_tokens WHERE exp <= ?", (now_i,)),
                ("INSERT OR REPLACE INTO revoked_tokens (jti, exp) VALUES (?, ?)", (jti, exp)),
            ])
        else:
            conn.execute("DELETE FROM revoked_tokens WHERE exp <= ?", (now_i,))
            conn.execute("INSERT OR REPLACE INTO revoked_tokens (jti, exp) VALUES (?, ?)", (jti, exp))
    return True


def _is_jti_revoked(jti: str) -> bool:
    with db_mgr._lock, db_mgr.connect() as conn:
        row = conn.execute("SELECT 1 FROM revoked_tokens WHERE jti = ? LIMIT 1", (jti,)).fetchone()
        return row is not None


def _verify_mobile_token(provided: str) -> bool:
    passcode = os.environ.get("VENUE_PASSCODE", "").strip()
    if not passcode or not provided.startswith("vm1."):
        return False
    parts = provided.split(".")
    if len(parts) != 4:
        return False
    _, exp_s, jti, sig = parts
    if not jti:
        return False
    msg = f"vm1.{exp_s}.{jti}"
    try:
        exp = int(exp_s)
    except ValueError:
        return False
    if exp <= int(time.time()):
        return False
    expected = hmac.new(_mobile_token_key(passcode), msg.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return False
    if jti and _is_jti_revoked(jti):
        return False
    return True


def _safe_next_url(raw: str) -> str:
    candidate = (raw or "").strip()
    if (
        not candidate
        or not candidate.startswith("/")
        or candidate.startswith("//")
        or "\\" in candidate
        or "\r" in candidate
        or "\n" in candidate
        or candidate.startswith(("/login", "/logout"))
    ):
        return "/"
    return candidate


def _canonical_query(items) -> str:
    filtered = sorted((k, v) for k, v in items if k not in ("exp", "sig"))
    return urlencode(filtered)


def _sign_download_path(path: str, query: str = "", ttl_s: int = _SIGNED_URL_TTL_S) -> tuple[str, int]:
    exp = int(time.time()) + ttl_s
    ep = _get_token_epoch()
    key = hashlib.sha256(f"venue-signed-dl:{app.secret_key}:ep{ep}".encode("utf-8")).digest()
    target = f"{path}?{query}" if query else path
    sig = hmac.new(key, f"{target}|{exp}".encode("utf-8"), hashlib.sha256).hexdigest()
    return sig, exp


def _verify_signed_download(path: str) -> bool:
    if request.method != "GET":
        return False
    if not path.startswith(_SIGNED_PATH_ALLOW_PREFIXES):
        return False
    sig = (request.args.get("sig") or "").strip()
    exp_s = (request.args.get("exp") or "").strip()
    if not sig or not exp_s or not (exp_s.isascii() and exp_s.isdigit()):
        return False
    exp = int(exp_s)
    if exp <= int(time.time()):
        return False
    ep = _get_token_epoch()
    key = hashlib.sha256(f"venue-signed-dl:{app.secret_key}:ep{ep}".encode("utf-8")).digest()
    canon = _canonical_query(request.args.items(multi=True))
    target = f"{path}?{canon}" if canon else path
    expected = hmac.new(key, f"{target}|{exp}".encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def _check_passcode_lockout(ip: str) -> int:
    now = time.time()
    with db_mgr._lock, db_mgr.connect() as conn:
        row = conn.execute("SELECT locked_until FROM auth_lockouts WHERE ip = ?", (ip,)).fetchone()
        if not row:
            return 0
        ip_lock = float(row["locked_until"] or 0.0)
        return int(ip_lock - now) + 1 if ip_lock > now else 0


def _record_passcode_failure(ip: str) -> int:
    now = time.time()
    with db_mgr._lock, db_mgr.connect() as conn:
        conn.execute("DELETE FROM auth_lockouts WHERE locked_until <= ? AND (? - last_fail) >= 3600", (now, now))
        conn.execute(
            "INSERT INTO auth_lockouts (ip, fails, locked_until, last_fail) VALUES (?, 1, 0, ?) "
            "ON CONFLICT(ip) DO UPDATE SET fails = fails + 1, last_fail = excluded.last_fail",
            (ip, now),
        )
        row = conn.execute("SELECT fails FROM auth_lockouts WHERE ip = ?", (ip,)).fetchone()
        fails = int(row["fails"] or 0) if row else 1
        if fails >= _PASSCODE_MAX_IP_FAILS:
            ip_lock = now + _PASSCODE_IP_LOCKOUT_S
            conn.execute("UPDATE auth_lockouts SET fails = 0, locked_until = ? WHERE ip = ?", (ip_lock, ip))
            return int(_PASSCODE_IP_LOCKOUT_S)
    return 0


def _clear_passcode_failures(ip: str) -> None:
    with db_mgr._lock, db_mgr.connect() as conn:
        conn.execute("DELETE FROM auth_lockouts WHERE ip = ?", (ip,))


def _has_valid_api_token() -> bool:
    provided = _extract_bearer_token()
    if not provided:
        return False
    token = os.environ.get("VENUE_API_TOKEN", API_TOKEN).strip()
    if token and hmac.compare_digest(provided, token):
        return True
    return _verify_mobile_token(provided)


def _phone_signer():
    credential = os.environ.get("VENUE_PASSCODE", "").strip() or os.environ.get("VENUE_API_TOKEN", API_TOKEN).strip()
    return URLSafeTimedSerializer(_mobile_token_key(credential), salt="phone-upload-v1")


def _valid_phone_upload(ticket):
    try:
        data = _phone_signer().loads(ticket, max_age=30*86400)
        return data["exp"] > time.time() and not _is_jti_revoked(data["jti"])
    except (BadData, TypeError, KeyError):
        return False


@app.before_request
def _security_guard():
    path = request.path

    def _is_cross_site_request() -> str | None:
        sfs = (request.headers.get("Sec-Fetch-Site") or "").lower()
        if sfs == "cross-site":
            return "Cross-site request blocked."
        origin = request.headers.get("Origin")
        if origin:
            origin_host = urlparse(origin).netloc.lower()
            allowed_hosts = {request.host.lower()}
            if os.environ.get("VERCEL") or os.environ.get("VENUE_TRUST_PROXY") == "1":
                fwd_host = (request.headers.get("X-Forwarded-Host") or "").split(",")[0].strip().lower()
                if fwd_host:
                    allowed_hosts.add(fwd_host)
            if origin_host and origin_host not in allowed_hosts:
                return "Origin mismatch blocked."
        return None

    if not path.startswith("/static/") and session.get("venue_auth") and session.get("auth_epoch", 0) != _get_token_epoch():
        session.clear()
    if path.startswith("/static/") or path in ("/login", "/favicon.ico", "/manifest.webmanifest", "/sw.js", "/api/health", "/api/auth/login", "/api/webhooks/fastag"):
        if path in ("/login", "/api/auth/login") and request.method == "POST":
            if _is_cross_site_request():
                return jsonify({"error": "Cross-site login blocked."}), 403
        return None

    passcode = os.environ.get("VENUE_PASSCODE", "").strip()
    token = os.environ.get("VENUE_API_TOKEN", API_TOKEN).strip()
    if path.startswith("/api/tracking") or path == "/api/phone-history":
        if not passcode and not token and (os.environ.get("VERCEL") or not _is_loopback(request.remote_addr or "")):
            return jsonify(error="Protect the hub before sharing phone trips."), 403
    ticket = request.headers.get("X-Phone-Upload", "")
    upload = bool(path == "/api/tracking" and request.method == "POST" and ticket)
    if upload and not _valid_phone_upload(ticket):
        return jsonify(error="Tracking access expired. Enable tracking again."), 401
    if passcode and not upload and not (path == "/logout" and request.method == "POST"):
        authed = (
            bool(session.get("venue_auth"))
            or (path.startswith("/api/") and (_has_valid_api_token() or _verify_signed_download(path)))
        )
        if not authed:
            if path.startswith("/api/"):
                return jsonify({"error": "Authentication required."}), 401
            nxt = _safe_next_url(request.full_path.rstrip("?"))
            return redirect(f"/login?next={quote(nxt, safe='/?=&')}" if nxt != "/" else "/login")

    if not path.startswith("/api/"):
        if path == "/logout" and request.method in _UNSAFE_METHODS:
            csrf_err = _is_cross_site_request()
            if csrf_err:
                return jsonify({"error": csrf_err}), 403
        return None

    if token and not upload and not session.get("venue_auth"):
        if not (_has_valid_api_token() or _verify_signed_download(path)):
            return jsonify({"error": "Unauthorized — provide valid Bearer token."}), 401
    elif not token and not passcode and not _is_loopback(request.remote_addr or "") and path in _ADMIN_API_PATHS:
        return jsonify({"error": "Set VENUE_API_TOKEN before invoking admin/backup endpoints from non-loopback clients."}), 403

    if path.startswith("/api/tracking") and not get_feature_flags(store.get_runtime_meta)["hybrid_gps"]:
        return jsonify(error="Phone trips are disabled in Features."), 403

    if request.method in _UNSAFE_METHODS:
        csrf_err = _is_cross_site_request()
        if csrf_err:
            return jsonify({"error": csrf_err}), 403
    return None


# -------------------- Performance: Gzip & Cache Headers --------------------
@app.after_request
def _optimize_response(resp: Response) -> Response:
    if getattr(g, "operation", None) and 200 <= resp.status_code < 300:
        resp.headers["X-Venue-Receipt"] = request.headers["Idempotency-Key"].strip()
    # Security & PWA hygiene headers
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("Permissions-Policy", "geolocation=(self), camera=(self), microphone=()")
    if os.environ.get("VERCEL") or request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower() == "https":
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if resp.mimetype == "text/html" and not resp.headers.get("Content-Security-Policy"):
        carto_csp = (
            " https://basemaps.cartocdn.com https://*.basemaps.cartocdn.com"
            if os.environ.get("CARTO_BASEMAPS_API_KEY", "").strip() and request.args.get("demo") != "1"
            else ""
        )
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; "
            f"img-src 'self' data: blob: https://tile.openstreetmap.org https://*.tile.openstreetmap.org{carto_csp}; "
            "font-src 'self' data:; "
            "connect-src 'self'; "
            "frame-ancestors 'none'; base-uri 'self'"
        )

    if request.path == "/" and request.args.get("demo") == "1" and resp.mimetype == "text/html":
        policy = resp.headers["Content-Security-Policy"]
        resp.headers["Content-Security-Policy"] = policy.replace("connect-src 'self'", "connect-src 'none'") + "; form-action 'none'"

    if request.path.startswith("/api/") and request.path != "/api/health":
        resp.headers["Cache-Control"] = "private, no-store"
    if request.path.startswith("/static/vendor/"):
        resp.headers.setdefault("Cache-Control", "public, max-age=86400")
    elif request.path.startswith("/static/"):
        if request.path.endswith("sw.js") or request.path.endswith((".js", ".css")):
            resp.headers["Cache-Control"] = "no-cache, must-revalidate"
        else:
            resp.headers.setdefault("Cache-Control", "public, max-age=3600")
    elif resp.mimetype == "text/html":
        resp.headers["Cache-Control"] = "no-cache, must-revalidate"

    # Gzip compress compressible responses > 1 KB when supported
    compressible = resp.mimetype in ("application/json", "text/html", "text/css", "application/javascript", "text/javascript", "image/svg+xml", "application/manifest+json")
    if compressible:
        resp.vary.add("Accept-Encoding")
    accept_enc = request.headers.get("Accept-Encoding", "")
    if (
        "gzip" in accept_enc
        and resp.status_code == 200
        and not resp.is_streamed
        and not resp.direct_passthrough
        and "Content-Encoding" not in resp.headers
        and compressible
    ):
        data = resp.get_data()
        if len(data) > 1024:
            if request.path.startswith("/static/"):
                etag = f'"{hashlib.md5(data).hexdigest()}"'
                if request.headers.get("If-None-Match") == etag:
                    return Response(status=304, headers={"Vary": "Accept-Encoding", "ETag": etag})
                resp.headers["ETag"] = etag
            compressed = gzip.compress(data, compresslevel=5)
            resp.set_data(compressed)
            resp.headers["Content-Encoding"] = "gzip"
            resp.headers["Content-Length"] = str(len(compressed))
    return resp


@app.errorhandler(Exception)
def _handle_unexpected(exc: Exception):
    from werkzeug.exceptions import HTTPException
    if isinstance(exc, HTTPException):
        return jsonify({"error": exc.description}), exc.code
    logger.error("Unhandled error on %s %s: %s", request.method, request.endpoint, type(exc).__name__)
    return jsonify({"error": "Internal server error."}), 500


def _offline_scope():
    """Single-owner hub identity, independent of login renewals and deployment IDs."""
    with db_mgr._lock, db_mgr.connect() as db:
        row = db.execute("SELECT value FROM app_meta WHERE key='offline_owner'").fetchone()
        if not row:
            db.execute("INSERT OR IGNORE INTO app_meta(key,value) VALUES ('offline_owner',?)", (uuid.uuid4().hex,))
            row = db.execute("SELECT value FROM app_meta WHERE key='offline_owner'").fetchone()
        return f"{row[0]}.{_get_token_epoch()}"


def _build_dashboard(limit: int = 300, period: str = "all", vehicle_id: int | None = None, light: bool = False, yir_year: str | None = None):
    # Read active vehicle tank capacity with a single lightweight query before computing payloads.
    with store._lock, store._connect() as _vc:
        primary = _vc.execute("SELECT id, tank_capacity_l FROM vehicles ORDER BY id ASC LIMIT 1").fetchone()
        if vehicle_id is None and primary:
            vehicle_id = primary["id"]
    # Bluelink telemetry always belongs to the primary vehicle.
    tank_override = float(primary["tank_capacity_l"]) if primary and primary["tank_capacity_l"] else None

    payload = store.get_dashboard_payload(
        limit_snapshots=limit,
        include_raw=False,
        tank_capacity_override=tank_override,
        light=light,
    )
    live_status = poller.get_status()
    payload["poller"].update(live_status)
    latest_odo = payload["latest"].get("odometer_km") if payload.get("latest") else None
    fuelio_data = fuelio.get_fuelio_payload(
        period=period, vehicle_id=vehicle_id,
        latest_odo_km=latest_odo if primary and primary["id"] == vehicle_id else None,
        latest_odo_time=(payload.get("latest") or {}).get("vehicle_time"),
        yir_year=yir_year,
    )
    payload["active_vehicle_id"] = vehicle_id
    payload["active_period"] = period
    payload["fuelio"] = fuelio_data
    geofences = fuelio.list_geofences()
    payload["geofences"] = geofences
    docs = vault.list_documents(vehicle_id=vehicle_id)
    tyres = vault.list_tyre_logs(vehicle_id=vehicle_id)
    payload["documents"] = docs
    payload["tyre_logs"] = tyres
    payload["obd"] = vault.get_obd_summary(limit=30)
    payload["backups"] = db_mgr.get_backup_summary()
    payload["trash_count"] = db_mgr.count_trash()
    expo_tokens = _get_expo_push_tokens()
    payload["app_meta"] = {
        "offline_scope": _offline_scope(),
        "name": APP_NAME,
        "version": APP_VERSION,
        "schema_version": db_mgr.schema_version,
        "passcode_enabled": bool(os.environ.get("VENUE_PASSCODE", "").strip()),
        "secret_key_configured": bool(os.environ.get("FLASK_SECRET_KEY", "").strip()),
        "single_bluelink_vehicle": True,
        "notifier_configured": bool(notifier_configured(expo_tokens)),
        "notifier_channels": notifier_channels(expo_tokens),
        "alert_types": get_alert_types(),
        "backup_copy_configured": bool(os.environ.get("BACKUP_COPY_DIR", "").strip()),
    }

    # Merge expiring documents into reminders list
    for doc in docs:
        if doc.get("expiry_date") and doc.get("status") in ("expired", "expiring_soon", "ok"):
            payload["fuelio"]["reminders"].append({
                "source": "document",
                "id": doc["id"],
                "title": f"{doc['doc_type']}: {doc['title']}",
                "category": "Glovebox",
                "due_odo_km": None,
                "due_date": doc["expiry_date"],
                "remaining_km": None,
                "remaining_days": doc["days_until_expiry"],
                "repeat_km": 0,
                "repeat_months": 0,
                "completed": False,
                "status": "overdue" if doc["status"] == "expired" else ("due_soon" if doc["status"] == "expiring_soon" else "ok"),
                "notes": doc.get("doc_number") or "",
            })

    s = payload.get("settings") or {}
    payload["smart"] = compute_smart_insights(
        payload,
        geofences=geofences,
        monthly_budget_inr=float(s.get("monthly_budget_inr") or 0.0),
        reimburse_rate_per_km=12.0 if s.get("reimburse_rate_per_km") is None else float(s["reimburse_rate_per_km"]),
    )
    payload["feature_flags"] = get_feature_flags(store.get_runtime_meta)
    payload["feature_registry"] = get_feature_registry_with_state(store.get_runtime_meta)
    payload["integration_status"] = _get_integration_status()
    payload["parking_note"] = store.get_runtime_meta("parking_note", None)
    raw_em = store.get_runtime_meta("emergency_card", {})
    payload["emergency_card"] = {**_DEFAULT_EMERGENCY_CARD, **(raw_em if isinstance(raw_em, dict) else {})}
    raw_valet = store.get_runtime_meta("valet_mode", {})
    payload["valet_mode"] = raw_valet if isinstance(raw_valet, dict) else {"enabled": False, "max_speed_kmh": 60, "radius_m": 500, "alerts": []}
    fw_key = str(store.get_runtime_meta("fastag_webhook_key", "") or "")
    payload["fastag_webhook"] = {
        "configured": bool(fw_key),
        "recent_count": sum(1 for c in (payload.get("fuelio", {}).get("costs") or []) if "fastag" in str(c.get("title", "")).lower()),
    }
    ov = store.get_runtime_meta("ownership_value", {})
    payload["ownership_value"] = ov if isinstance(ov, dict) else {"purchase_price_inr": 0, "current_value_inr": 0}
    payload["india"] = compute_india_insights(payload, store.get_runtime_meta)
    payload["remote_status"] = _get_remote_status()
    payload["locate_status"] = _get_locate_status()
    if payload["feature_flags"].get("hybrid_gps"):
        payload["live_phone_trip"] = read_live_phone_trip(db_mgr)
    else:
        payload["live_phone_trip"] = None
    _attach_geofence_place_names(payload.get("fuelio", {}).get("trips") or [], geofences)
    _attach_commute_clusters(payload.get("fuelio", {}).get("trips") or [])
    return payload


_REMOTE_COOLDOWN_S = 30
_REMOTE_CONFIRM_REQUIRED = {"unlock", "start_engine", "lights_horn"}
_REMOTE_12V_FLOOR_ACTIONS = {"start_engine"}
_remote_lock = threading.Lock()


def _get_remote_status() -> Dict[str, Any]:
    flags = get_feature_flags(store.get_runtime_meta)
    last_raw = store.get_runtime_meta("last_remote_at")
    rem = 0
    if last_raw:
        try:
            dt = parse_dt(str(last_raw))
            if dt is not None:
                elapsed = (datetime.now(IST) - dt).total_seconds()
                if 0 <= elapsed < _REMOTE_COOLDOWN_S:
                    rem = int(math.ceil(_REMOTE_COOLDOWN_S - elapsed))
        except Exception:
            pass
    return {
        "enabled": bool(flags.get("bluelink_remote_controls")),
        "pin_configured": bool(poller.client.pin_configured()),
        "cooldown_s": _REMOTE_COOLDOWN_S,
        "cooldown_remaining_s": rem,
        "battery_12v_safety": store.assess_12v_safety(),
        "recent": store.get_recent_events("remote_control", limit=6),
    }


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    rad = math.pi / 180.0
    a = math.sin(((lat1 - lat2) * rad) / 2.0) ** 2 + (
        math.cos(lat1 * rad) * math.cos(lat2 * rad) * math.sin(((lon1 - lon2) * rad) / 2.0) ** 2
    )
    return 12_742_000.0 * math.asin(min(1.0, math.sqrt(a)))


def _attach_geofence_place_names(trips: list[dict[str, Any]], geofences: list[dict[str, Any]]) -> None:
    """Pure local haversine matching against saved geofences (₹0, zero external APIs, no DB writes)."""
    valid_gfs = []
    for g in geofences or []:
        try:
            name = str(g.get("name") or "").strip()
            lat, lon = float(g["lat"]), float(g["lon"])
            radius = max(150.0, float(g.get("radius_m") or 250.0))
            if name and math.isfinite(lat) and math.isfinite(lon):
                valid_gfs.append((name, lat, lon, radius))
        except (KeyError, TypeError, ValueError):
            continue
    if not valid_gfs:
        return

    def _nearest(lat_raw: Any, lon_raw: Any) -> str | None:
        try:
            lat, lon = float(lat_raw), float(lon_raw)
            if not (math.isfinite(lat) and math.isfinite(lon)) or (abs(lat) < 1e-6 and abs(lon) < 1e-6):
                return None
        except (TypeError, ValueError):
            return None
        best_name = None
        best_d = float("inf")
        for name, glat, glon, rad in valid_gfs:
            d = _haversine_m(lat, lon, glat, glon)
            if d <= rad and d < best_d:
                best_d = d
                best_name = name
        return best_name

    for t in trips:
        if not t.get("start_name"):
            sn = _nearest(t.get("start_lat"), t.get("start_lon"))
            if sn:
                t["start_name"] = sn
                t["start_name_auto"] = True
        if not t.get("end_name"):
            en = _nearest(t.get("end_lat"), t.get("end_lon"))
            if en:
                t["end_name"] = en
                t["end_name_auto"] = True
        sn_final = str(t.get("start_name") or "").strip()
        en_final = str(t.get("end_name") or "").strip()
        cur_title = str(t.get("title") or "").strip()
        is_generic = (
            not cur_title
            or cur_title.startswith("Venue Drive #")
            or cur_title.startswith("Phone GPS Drive")
            or cur_title.startswith("Drive #")
        )
        if sn_final and en_final and sn_final.casefold() != en_final.casefold() and is_generic:
            t["title"] = f"{sn_final} → {en_final}"
            t["title_auto"] = True


def _attach_commute_clusters(trips: list[dict[str, Any]], radius_m: float = 350.0) -> None:
    """Group repeat drives sharing start/end within radius_m (pure local math, ₹0, zero DB writes)."""
    clusters: list[dict[str, Any]] = []
    for t in trips:
        if t.get("status") == "recovered" or t.get("quality") in ("sparse", "recovered"):
            continue
        dist = float(t.get("distance_km") or 0.0)
        if dist < 0.5:
            continue
        try:
            slat, slon = float(t["start_lat"]), float(t["start_lon"])
            elat, elon = float(t["end_lat"]), float(t["end_lon"])
            if not all(math.isfinite(x) for x in (slat, slon, elat, elon)):
                continue
            if (abs(slat) < 1e-6 and abs(slon) < 1e-6) or (abs(elat) < 1e-6 and abs(elon) < 1e-6):
                continue
            # Ignore stale/identical endpoint pins (e.g. lagged Bluelink parked GPS) so unrelated drives
            # do not falsely cluster into Repeat Run badges.
            if _haversine_m(slat, slon, elat, elon) < 250.0:
                continue
        except (KeyError, TypeError, ValueError):
            continue
        hit = None
        for cl in clusters:
            if (
                _haversine_m(slat, slon, cl["slat"], cl["slon"]) <= radius_m
                and _haversine_m(elat, elon, cl["elat"], cl["elon"]) <= radius_m
            ):
                hit = cl
                break
        if hit is None:
            hit = {
                "id": len(clusters) + 1,
                "slat": slat, "slon": slon, "elat": elat, "elon": elon,
                "items": [],
            }
            clusters.append(hit)
        hit["items"].append(t)

    for cl in clusters:
        items = cl["items"]
        if len(items) < 2:
            continue
        durs = [float(x["duration_min"]) for x in items if x.get("duration_min") is not None and float(x["duration_min"]) >= 1.0]
        kmls = [float(x["trip_avg_kml"]) for x in items if x.get("trip_avg_kml") is not None and float(x["trip_avg_kml"]) > 0]
        avg_min = round(sum(durs) / len(durs), 1) if durs else None
        avg_kml = round(sum(kmls) / len(kmls), 1) if kmls else None
        best_kml = round(max(kmls), 1) if kmls else None
        label = next(
            (
                f"{x['start_name']} → {x['end_name']}"
                for x in items
                if x.get("start_name") and x.get("end_name")
                and str(x["start_name"]).casefold() != str(x["end_name"]).casefold()
            ),
            f"Repeat route #{cl['id']}",
        )
        for x in items:
            cur_min = float(x["duration_min"]) if x.get("duration_min") is not None and float(x["duration_min"]) >= 1.0 else None
            x["cluster_id"] = cl["id"]
            x["cluster_count"] = len(items)
            x["cluster_label"] = label
            x["cluster_avg_min"] = avg_min
            x["cluster_avg_kml"] = avg_kml
            x["cluster_best_kml"] = best_kml
            x["cluster_delta_min"] = round(cur_min - avg_min) if (cur_min is not None and avg_min is not None) else None


# -------------------- PWA Root-Scope Routes --------------------
@app.get("/manifest.webmanifest")
def manifest():
    return send_from_directory(app.static_folder, "manifest.webmanifest", mimetype="application/manifest+json")


@app.get("/sw.js")
def service_worker():
    worker = (Path(app.static_folder) / "sw.js").read_text(encoding="utf-8")
    version = BUILD_SHA
    if version == "local":
        digest = hashlib.sha256(worker.encode())
        for asset in ("offline.html", "js/offline-page.js", "js/offline-pack.js",
                      "js/offline-queue.js", "js/session-lock.js", "icons/icon-192.png"):
            digest.update((Path(app.static_folder) / asset).read_bytes())
        version = digest.hexdigest()[:16]
    resp = Response(worker.replace("__BUILD__", version), mimetype="application/javascript")
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-cache, must-revalidate"
    return resp


@app.get("/favicon.ico")
def favicon():
    return send_from_directory(Path(app.static_folder) / "icons", "icon.svg", mimetype="image/svg+xml")


@app.route("/login", methods=["GET", "POST"])
def login_page():
    passcode = os.environ.get("VENUE_PASSCODE", "").strip()
    if not passcode:
        return redirect("/")
    next_url = _safe_next_url(request.form.get("next") or request.args.get("next") or "")
    error = ""
    status = 200
    retry_after = 0
    if request.method == "POST":
        ip = _get_client_ip()
        retry = _check_passcode_lockout(ip)
        if retry > 0:
            error = f"Too many attempts. Try again in {max(1, retry // 60)} min."
            status = 429
            retry_after = retry
        else:
            supplied = (request.form.get("passcode") or "").strip()
            if supplied and len(supplied) <= 256 and hmac.compare_digest(supplied, passcode):
                _clear_passcode_failures(ip)
                session.permanent = True
                session["venue_auth"] = True
                session["auth_epoch"] = _get_token_epoch()
                logger.info("AUDIT | web_login_success | ip=%s", ip)
                return redirect(next_url)
            time.sleep(0.35)
            retry = _record_passcode_failure(ip)
            logger.warning("AUDIT | web_login_failed | ip=%s | locked=%s", ip, retry > 0)
            error = f"Too many attempts. Try again in {max(1, retry // 60)} min." if retry > 0 else "Incorrect passcode."
            status = 429 if retry > 0 else 401
            retry_after = retry if retry > 0 else 0
    demo_enabled = os.environ.get("PUBLIC_DEMO_LINK", "").strip().lower() in ("1", "true", "yes")
    resp = app.make_response((render_template(
        "login.html",
        app_version=APP_VERSION,
        error=error,
        next_url=next_url,
        retry_after=retry_after,
        demo_enabled=demo_enabled,
    ), status))
    if retry_after > 0:
        resp.headers["Retry-After"] = str(int(retry_after))
    return resp


@app.post("/api/auth/login")
def api_auth_login():
    passcode = os.environ.get("VENUE_PASSCODE", "").strip()
    if not passcode:
        return jsonify({
            "ok": True,
            "auth_required": False,
            "token": "",
            "expires_in_s": 0,
        })
    ip = _get_client_ip()
    retry = _check_passcode_lockout(ip)
    if retry > 0:
        resp = jsonify({
            "ok": False,
            "error": f"Too many incorrect attempts. Try again in {max(1, retry // 60)} min.",
            "retry_after_s": retry,
        })
        resp.status_code = 429
        resp.headers["Retry-After"] = str(int(retry))
        return resp
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        body = {}
    raw_supplied = body.get("passcode") if "passcode" in body else request.form.get("passcode")
    supplied = (raw_supplied if isinstance(raw_supplied, str) else "").strip()
    if supplied and len(supplied) <= 256 and hmac.compare_digest(supplied, passcode):
        _clear_passcode_failures(ip)
        token = _issue_mobile_token(passcode)
        session.permanent = True
        session["venue_auth"] = True
        session["auth_epoch"] = _get_token_epoch()
        logger.info("AUDIT | api_login_success | ip=%s", ip)
        return jsonify({
            "ok": True,
            "auth_required": True,
            "token": token,
            "expires_in_s": _MOBILE_TOKEN_TTL_S,
        })
    time.sleep(0.35)
    retry = _record_passcode_failure(ip)
    logger.warning("AUDIT | api_login_failed | ip=%s | locked=%s", ip, retry > 0)
    if retry > 0:
        resp = jsonify({
            "ok": False,
            "error": f"Too many incorrect attempts. Try again in {max(1, retry // 60)} min.",
            "retry_after_s": retry,
        })
        resp.status_code = 429
        resp.headers["Retry-After"] = str(int(retry))
        return resp
    return jsonify({"ok": False, "error": "Incorrect passcode."}), 401


@app.post("/api/auth/logout")
def api_auth_logout():
    tok = _extract_bearer_token()
    revoked = _revoke_token_jti(tok) if tok else False
    session.clear()
    logger.info("AUDIT | api_logout | revoked_jti=%s", revoked)
    return jsonify({"ok": True, "revoked": revoked})


@app.post("/api/auth/revoke-all")
def api_auth_revoke_all():
    new_epoch = _get_token_epoch() + 1
    store.set_runtime_meta("auth_token_epoch", new_epoch)
    with db_mgr._lock, db_mgr.connect() as conn:
        conn.execute("DELETE FROM revoked_tokens")
    session.clear()
    logger.warning("AUDIT | revoke_all_tokens | new_epoch=%d", new_epoch)
    return jsonify({"ok": True, "epoch": new_epoch})


@app.post("/api/auth/signed-url")
def api_auth_signed_url():
    body = _json_dict()
    raw_path = str(body.get("path") or "").strip()
    if not raw_path.startswith(_SIGNED_PATH_ALLOW_PREFIXES) or ".." in raw_path or "\r" in raw_path or "\n" in raw_path:
        return jsonify({"error": "Path is not eligible for signed download links."}), 400
    parsed = urlparse(raw_path)
    clean_path = parsed.path
    if not clean_path.startswith(_SIGNED_PATH_ALLOW_PREFIXES):
        return jsonify({"error": "Invalid download path."}), 400
    canon = _canonical_query(parse_qsl(parsed.query, keep_blank_values=True))
    sig, exp = _sign_download_path(clean_path, canon)
    sep = "&" if canon else "?"
    rel = f"{clean_path}{('?' + canon) if canon else ''}{sep}exp={exp}&sig={sig}"
    return jsonify({"ok": True, "url": f"{_external_base_url()}{rel}", "expires_at": exp})


@app.route("/logout", methods=["POST"])
def logout_page():
    tok = _extract_bearer_token()
    if tok:
        _revoke_token_jti(tok)
    session.clear()
    logger.info("AUDIT | web_logout")
    if request.method == "POST" and "application/json" in (request.headers.get("Accept") or ""):
        resp = jsonify({"ok": True})
    else:
        resp = redirect("/login" if os.environ.get("VENUE_PASSCODE", "").strip() else "/")
    resp.headers["Clear-Site-Data"] = '"cache"'
    return resp


@app.get("/")
def index():
    carto_key = "" if request.args.get("demo") == "1" else os.environ.get("CARTO_BASEMAPS_API_KEY", "").strip()
    return render_template(
        "index.html",
        app_version=APP_VERSION,
        build_sha=BUILD_SHA,
        cloud_storage=is_turso_enabled(),
        carto_key=carto_key,
    )


@app.get("/phone-gps")
def phone_gps_page():
    if not get_feature_flags(store.get_runtime_meta)["hybrid_gps"]:
        return redirect("/")
    return render_template("phone_gps.html")


# -------------------- Health & Fast Modular Read APIs --------------------
@app.get("/api/health")
def api_health():
    ps = poller.get_status()
    passcode = os.environ.get("VENUE_PASSCODE", "").strip()
    if passcode and not session.get("venue_auth") and not _has_valid_api_token():
        return jsonify({
            "ok": db_mgr.integrity_status in ("ok", "turso-managed"),
            "app": APP_NAME,
            "version": APP_VERSION,
            "build_sha": BUILD_SHA,
            "uptime_s": round(time.time() - STARTED_AT, 1),
            "auth_required": True,
            "passcode_enabled": True,
        })
    return jsonify({
        "ok": db_mgr.integrity_status in ("ok", "turso-managed"),
        "app": APP_NAME,
        "version": APP_VERSION,
        "build_sha": BUILD_SHA,
        "storage": "turso" if is_turso_enabled() else "sqlite",
        "uptime_s": round(time.time() - STARTED_AT, 1),
        "weak_secret_key": bool(passcode and not _flask_secret_env),
        "notifier_configured": bool(notifier_configured(_get_expo_push_tokens())),
        "notifier_channels": notifier_channels(_get_expo_push_tokens()),
        "backup_copy_configured": bool(os.environ.get("BACKUP_COPY_DIR", "").strip()),
        "database": db_mgr.get_backup_summary(),
        "poller": {
            "state": ps["state"],
            "activity": ps["activity"],
            "last_heartbeat": ps.get("last_heartbeat"),
            "error_streak": ps["error_streak"],
            "last_error": ps["last_error"],
        },
    })


@app.get("/api/summary")
def api_summary():
    """Ultra-lightweight summary endpoint for quick polling & mobile startup."""
    payload = store.get_dashboard_payload(limit_snapshots=12, include_raw=False, light=True)
    ps = poller.get_status()
    return jsonify({
        "latest": payload["latest"],
        "poller": ps,
        "counts": {
            "snapshots": payload["analytics"]["total_snapshots"],
            "journeys": payload["analytics"]["total_journeys"],
            "alerts": len(payload["analytics"]["alerts"]),
        },
        "backups": db_mgr.get_backup_summary(),
    })


@app.get("/api/dashboard")
def api_dashboard():
    limit_raw = request.args.get("limit", "300")
    limit = 0 if limit_raw == "all" else max(50, min(5000, int(limit_raw) if (limit_raw.isascii() and limit_raw.isdigit()) else 300))
    period = request.args.get("period", "all")
    vid_raw = request.args.get("vehicle_id") or ""
    vid = int(vid_raw) if (vid_raw.isascii() and vid_raw.isdigit()) else None
    yir_raw = str(request.args.get("yir_year") or "").strip()
    yir_year = yir_raw if (yir_raw.isascii() and yir_raw.isdigit() and len(yir_raw) == 4) else None
    dashboard = _build_dashboard(limit=limit, period=period, vehicle_id=vid, yir_year=yir_year)
    if vid is not None and not any(v["id"] == vid for v in dashboard["fuelio"]["vehicles"]):
        return jsonify(error="Vehicle unavailable. Select a listed vehicle."), 404
    return jsonify(dashboard)


@app.get("/api/snapshots")
def api_snapshots_page():
    try:
        limit = _int_arg("limit", 50, 10, 200)
        offset = _int_arg("offset", 0, 0, 1_000_000)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    q = request.args.get("q", "")
    return jsonify(store.get_snapshots_page(limit=limit, offset=offset, query=q))


@app.get("/api/timeline")
def api_timeline():
    try:
        limit = _int_arg("limit", 60, 10, 200)
        offset = _int_arg("offset", 0, 0, 1_000_000)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    group_by = request.args.get("group_by", "day")
    kind = request.args.get("kind", "all")
    q = request.args.get("q", "")
    vid_raw = request.args.get("vehicle_id") or ""
    vid = int(vid_raw) if (vid_raw.isascii() and vid_raw.isdigit()) else None

    with store._lock, store._connect() as _vc:
        primary = _vc.execute("SELECT id FROM vehicles ORDER BY id ASC LIMIT 1").fetchone()
    is_primary = (vid is None) or (primary is not None and vid == int(primary["id"]))
    base = store.get_dashboard_payload(limit_snapshots=1, include_raw=False, light=True) if is_primary else {"latest": None, "events": []}
    f = fuelio.get_fuelio_payload(
        vehicle_id=vid,
        latest_odo_km=(base["latest"]["odometer_km"] if (is_primary and base.get("latest")) else None),
    )
    docs = vault.list_documents(vehicle_id=vid)
    tyres = vault.list_tyre_logs(vehicle_id=vid)
    return jsonify(vault.build_timeline(
        trips=f["trips"], refuels=f["refuels"], costs=f["costs"],
        events=(base["events"] if is_primary else []), documents=docs, tyre_logs=tyres,
        group_by=group_by, kind_filter=kind, query=q, offset=offset, limit=limit,
    ))


@app.get("/api/search")
def api_search():
    q = request.args.get("q", "").strip()
    if len(q) < 1:
        return jsonify({"results": []})
    return jsonify({"results": vault.global_search(q)})


@app.post("/api/geocode")
def api_geocode():
    body = _json_dict()
    if body.get("lat") is None or body.get("lon") is None:
        return jsonify({"error": "lat and lon are required."}), 400
    try:
        lat, lon = _validate_lat_lon(body["lat"], body["lon"])
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400
    if not get_feature_flags(store.get_runtime_meta)["external_location"]:
        return jsonify(place_name=None)
    return jsonify(vault.reverse_geocode(lat, lon))


@app.post("/api/poll")
def api_poll():
    body = request.get_json(silent=True)
    modes = {"force", "refresh_maintenance", "scheduled", "override_stale_12v"}
    if not isinstance(body, dict) or "force" not in body or set(body) - modes:
        return jsonify(error="Specify a valid poll mode."), 400
    for field in modes:
        if field in body and not isinstance(body[field], bool):
            return jsonify({"error": f"'{field}' must be a JSON boolean (true or false)."}), 400
    force = body.get("force", False)
    refresh_maint = body.get("refresh_maintenance", False)
    scheduled = body.get("scheduled", False)
    override_stale_12v = body.get("override_stale_12v", False)
    if scheduled and force:
        return jsonify({"error": "Scheduled polls must use cached status."}), 400
    if override_stale_12v and not force:
        return jsonify({"error": "override_stale_12v applies only to manual Wake requests."}), 400
    if scheduled:
        try:
            prune_tracks(db_mgr)
        except Exception:
            logger.warning("Phone history cleanup deferred")
    result = poller.poll_once(
        force=force,
        refresh_maintenance=refresh_maint,
        scheduled=scheduled,
        override_stale_12v=override_stale_12v,
    )
    if scheduled:
        # Never send personal dashboard fields to a scheduled job.
        ok = bool(result.get("ok"))
        return jsonify(ok=ok, skipped=bool(result.get("skipped")), mode="cached"), 200 if ok else 502
    # Always read committed valet changes and settled poller state.
    dash_out = _build_dashboard()
    # A status refresh may carry an older parking fix than the persisted pin.
    # Describe the actual dashboard fix instead of announcing a GPS regression.
    if result.get("gps_diag"):
        diag = dict(result["gps_diag"])
        persisted = (dash_out.get("latest") or {}).get("location_time")
        if persisted and persisted > (diag.get("fix_time") or ""):
            diag.update(fix_time=persisted, selected="previous")
        result = {**result, "gps_diag": diag}
    if result.get("ok"):
        code = 200
    elif result.get("blocked_reason") in ("low_12v", "stale_12v"):
        code = 409
    elif result.get("blocked_reason") == "daily_budget" or result.get("cooldown_remaining_s"):
        code = 429
    else:
        code = 502
    return jsonify({"result": result, "dashboard": dash_out}), code


# -------------------- Trips, Route Playback & Comparison --------------------
_TRIP_SOURCES = {"bluelink", "manual", "fuelio", "external"}


def _validate_trip_source(raw: Any) -> str:
    src = str(raw or "bluelink").strip().lower()
    if src not in _TRIP_SOURCES:
        raise ValueError("Invalid trip source.")
    return src


@app.errorhandler(TripConflict)
def _trip_conflict(_):
    return jsonify({"error": "Trip changed elsewhere. Reload it before saving."}), 409


def _enrich_trip_detail(detail: dict[str, Any], source: str) -> dict[str, Any]:
    detail["source"] = source
    detail["revision"] = revision(detail)
    if detail.get("trip_cost") is None:
        dist = float(detail.get("distance_km") or 0.0)
        est_rate = fuelio.estimate_cost_per_km(vehicle_id=detail.get("vehicle_id") or 1) if dist > 0 else None
        if est_rate is not None:
            detail["trip_cost"] = round(dist * est_rate, 2)
            detail["trip_cost_km"] = est_rate
            detail["trip_cost_estimated"] = True
        else:
            detail["trip_cost_estimated"] = False
    else:
        detail["trip_cost_estimated"] = False
    return detail


@app.get("/api/journeys/<int:journey_id>")
def api_journey_detail(journey_id: int):
    try:
        source = _validate_trip_source(request.args.get("source", "bluelink"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    detail = fuelio.get_external_trip(journey_id) if source != "bluelink" else store.get_journey_detail(journey_id)
    if not detail or detail.get("source", "bluelink") != source:
        return jsonify({"error": "Journey not found."}), 404
    return jsonify(_enrich_trip_detail(detail, source))


@app.get("/api/trips/compare")
def api_trips_compare():
    a_spec = request.args.get("a", "")
    b_spec = request.args.get("b", "")
    def load_one(spec: str):
        if ":" not in spec:
            return None
        src_raw, rid = spec.split(":", 1)
        if not (rid.isascii() and rid.isdigit()):
            return None
        src = src_raw.strip().lower()
        if src not in _TRIP_SOURCES:
            return None
        d = fuelio.get_external_trip(int(rid)) if src != "bluelink" else store.get_journey_detail(int(rid))
        return _enrich_trip_detail(d, src) if d and d.get("source", "bluelink") == src else None
    da, db = load_one(a_spec), load_one(b_spec)
    if not da or not db or (da["source"], da["id"]) == (db["source"], db["id"]):
        return jsonify({"error": "Select two valid trips (format source:id)."}), 400
    return jsonify({"a": da, "b": db})


@app.patch("/api/journeys/<int:journey_id>")
def api_journey_update(journey_id: int):
    body = _json_dict()
    try:
        source = _validate_trip_source(body.get("source", "bluelink"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if source != "bluelink":
        try:
            updated = fuelio.save_external_trip(body, trip_id=journey_id)
            _enrich_trip_detail(updated, source)
            return jsonify({"trip": updated, "dashboard": _build_dashboard()})
        except LookupError as exc:
            return jsonify({"error": str(exc)}), 404
        except (ValueError, TypeError) as exc:
            return jsonify({"error": str(exc)}), 400
    if any(body.get(k) is not None and not isinstance(body[k], str) for k in ("label", "notes")):
        return jsonify({"error": "Invalid trip text."}), 400
    hidden_val = bool(body["hidden"]) if "hidden" in body and body.get("hidden") is not None else None
    updated = store.update_journey_meta(
        journey_id,
        body.get("label"),
        body.get("notes"),
        hidden=hidden_val,
        update_label=("label" in body),
        update_notes=("notes" in body),
        expected_revision=body.get("revision"),
    )
    if not updated:
        return jsonify({"error": "Journey not found."}), 404
    _enrich_trip_detail(updated, source)
    return jsonify({**updated, "trip": updated, "dashboard": _build_dashboard()})


@app.post("/api/trips")
def api_trip_create():
    body = _json_dict()
    try:
        row = fuelio.save_external_trip(body, operation=g.operation)
        row["revision"] = revision(row)
        return jsonify({"trip": row, "dashboard": _build_dashboard()}), 201
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.delete("/api/trips/<int:trip_id>")
def api_trip_delete(trip_id: int):
    if not fuelio.delete_external_trip(trip_id):
        return jsonify({"error": "Trip not found."}), 404
    return jsonify({"ok": True, "dashboard": _build_dashboard()})


@app.post("/api/journeys/rebuild")
def api_journeys_rebuild():
    report = {}
    count = store.rebuild_journeys(report)
    return jsonify({"ok": True, "journey_count": count, **report, "dashboard": _build_dashboard()})


@app.get("/api/journeys/preview")
def journey_preview():
    gap = request.args.get("gap", type=float)
    merge = request.args.get("merge", type=float)
    if gap is None or merge is None or not 5 <= gap <= 120 or not 0 <= merge <= 15:
        return jsonify(error="Check journey and merge intervals."), 400
    return jsonify(store.preview_journeys(gap, merge))


@app.get("/api/journeys/<int:journey_id>/export.gpx")
def api_journey_gpx(journey_id: int):
    src = str(request.args.get("source", "bluelink") or "bluelink").strip().lower()
    if src != "bluelink":
        return jsonify({"error": "GPX export is only available for Bluelink journeys with GPS tracks."}), 400
    detail = store.get_journey_detail(journey_id)
    if not detail:
        return jsonify({"error": "Journey not found."}), 404
    if len(detail.get("points", [])) < 2:
        return jsonify({"error": "No GPS track available. GPX requires at least two recorded fixes."}), 400
    gpx = store.export_journey_gpx(journey_id)
    if not gpx:
        return jsonify({"error": "Journey not found."}), 404
    return Response(gpx, mimetype="application/gpx+xml", headers={"Content-Disposition": f'attachment; filename="venue_journey_{journey_id}.gpx"'})


@app.get("/api/journeys/<int:journey_id>/export.json")
def api_journey_json(journey_id: int):
    try:
        source = _validate_trip_source(request.args.get("source", "bluelink"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    detail = fuelio.get_external_trip(journey_id) if source != "bluelink" else store.get_journey_detail(journey_id)
    if not detail or detail.get("source", "bluelink") != source:
        return jsonify({"error": "Journey not found."}), 404
    return Response(json.dumps(_enrich_trip_detail(detail, source), indent=2), mimetype="application/json", headers={"Content-Disposition": f'attachment; filename="venue_trip_{journey_id}.json"'})


@app.get("/api/journeys/<int:journey_id>/route")
def api_journey_road_route(journey_id: int):
    try:
        source = _validate_trip_source(request.args.get("source", "bluelink"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    detail = fuelio.get_external_trip(journey_id) if source != "bluelink" else store.get_journey_detail(journey_id)
    if not detail or detail.get("source", "bluelink") != source:
        return jsonify({"error": "Journey not found."}), 404
    pts = [(p["lat"], p["lon"]) for p in (detail.get("points") or []) if p.get("lat") is not None and p.get("lon") is not None]
    fallback = {"points": pts, "estimated": False, "kind": detail["route_kind"]}
    if len(pts) < 2 or not get_feature_flags(store.get_runtime_meta)["external_location"]:
        return jsonify(fallback)
    try:
        result = fetch_osrm_road_route(pts)
        if result.get("estimated"):
            return jsonify({**result, "kind": "estimated"})
    except Exception:
        pass
    return jsonify({**fallback, "error": "Road estimate unavailable."})


# -------------------- Live Phone GPS & OBD-II Ingestion --------------------
@app.post("/api/tracking/permit")
def tracking_permit():
    # A background process only needs permission to submit GPS. The app's full
    # session stays in its original, locked-device-inaccessible secure store.
    token = _extract_bearer_token()
    if not token or not _has_valid_api_token():
        return jsonify(error="Sign in on this phone first."), 401
    expires = int(time.time()) + 30*86400
    parts = token.split(".")
    jti = secrets.token_hex(8)
    if len(parts) == 4 and parts[0] == "vm1" and parts[1].isdigit():
        expires = min(int(parts[1]), expires)
        jti = parts[2]
    return jsonify(permit=_phone_signer().dumps({"exp": expires, "jti": jti}), expires=expires)


@app.delete("/api/phone-history")
def delete_phone_history():
    if _json_dict().get("confirm") != "delete-phone-history":
        return jsonify(error="Confirm deletion of shared phone history."), 400
    with db_mgr._lock, db_mgr.connect() as conn:
        conn.execute("DELETE FROM phone_fixes")
        conn.execute("DELETE FROM legacy_phone_points")
    return jsonify(ok=True)


@app.route("/api/tracking", methods=["GET", "POST"])
def hybrid_tracking():
    try:
        if request.method == "POST":
            if (request.content_length or 0) > 32768:
                return jsonify(error="Phone batch too large."), 413
            return jsonify(save_points(db_mgr, _json_dict().get("points")))
        return jsonify(**read_track(db_mgr, request.args.get("trip"), _int_arg("offset", 0, 0, 100000)),
                       external_location=get_feature_flags(store.get_runtime_meta)["external_location"])
    except ValueError as exc:
        return jsonify(error=str(exc)), 400


@app.post("/api/location/push")
def api_location_push():
    if os.environ.get("VENUE_LEGACY_PHONE_UPLOAD") != "1":
        return jsonify(error="Legacy location uploads disabled"), 403
    body = _json_dict()
    if body.get("lat") is None or body.get("lon") is None:
        return jsonify({"error": "lat and lon are required."}), 400
    try:
        lat, lon = _validate_lat_lon(body["lat"], body["lon"])
        def _opt_fin(k: str, lo: float | None = None, hi: float | None = None):
            raw = body.get(k)
            if raw in (None, ""):
                return None
            v = float(raw)
            if not math.isfinite(v):
                raise ValueError(f"{k} must be a finite number.")
            if lo is not None and v < lo:
                raise ValueError(f"{k} must be >= {lo}.")
            if hi is not None and v > hi:
                raise ValueError(f"{k} must be <= {hi}.")
            return v
        res = store.record_external_gps_point(
            lat=lat, lon=lon,
            alt_m=_opt_fin("alt_m"),
            speed_kmh=_opt_fin("speed_kmh", lo=0.0, hi=350.0),
            heading_deg=_opt_fin("heading_deg", lo=0.0, hi=360.0),
            timestamp=body.get("timestamp"),
        )
        return jsonify(res), 201
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/api/obd/push")
def api_obd_push():
    body = _json_dict()
    try:
        return jsonify(vault.record_obd_sample(body)), 201
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.get("/api/obd")
def api_obd_get():
    try:
        limit = _int_arg("limit", 60, 1, 500)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(vault.get_obd_summary(limit=limit))


# -------------------- Fuel Log (incl. 10s Multipart Receipt & Draft Confirm) --------------------
def _save_refuel_payload(refuel_id: int | None = None):
    file_obj = None
    if request.content_type and "multipart/form-data" in request.content_type:
        body = dict(request.form)
        file_obj = request.files.get("file")
    else:
        body = _json_dict()
    # Validate attachment BEFORE writing the refuel row so bad uploads never leave orphan/duplicate fills.
    upload_spec = None
    if file_obj and file_obj.filename:
        orig = secure_filename(file_obj.filename)
        ext = Path(orig).suffix.lower() or ".jpg"
        if ext not in ALLOWED_UPLOAD_EXT:
            raise ValueError(f"Receipt file type {ext} not allowed.")
        safe_mime = _validate_upload_bytes(ext, file_obj.stream)
        raw_bytes = file_obj.read()
        upload_spec = (orig, ext, safe_mime, raw_bytes)
    attachment = None
    if upload_spec is not None:
        orig, ext, safe_mime, raw_bytes = upload_spec
        stored = f"{uuid.uuid4().hex}{ext}"
        if os.environ.get("VERCEL") or is_turso_enabled():
            db_mgr.put_file_blob(stored, "upload", raw_bytes, safe_mime, orig)
        else:
            db_mgr.uploads_dir.mkdir(parents=True, exist_ok=True)
            (db_mgr.uploads_dir / stored).write_bytes(raw_bytes)
        attachment = (stored, orig, safe_mime, datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"))
    try:
        row = fuelio.save_refuel_full(body, refuel_id=refuel_id, operation=g.operation, attachment=attachment,
                                      confirming=request.endpoint == "api_refuel_confirm")
        return row
    except Exception:
        if attachment:
            db_mgr.discard_unlinked_upload(stored, db_mgr.uploads_dir)
        raise


@app.post("/api/refuels")
def api_refuel_create():
    try:
        row = _save_refuel_payload(refuel_id=None)
        return jsonify({"refuel": row, "dashboard": _build_dashboard(vehicle_id=row["vehicle_id"])}), 201
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.patch("/api/refuels/<int:refuel_id>")
def api_refuel_update(refuel_id: int):
    try:
        row = _save_refuel_payload(refuel_id=refuel_id)
        return jsonify({"refuel": row, "dashboard": _build_dashboard(vehicle_id=row["vehicle_id"])})
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/api/refuels/<int:refuel_id>/confirm")
def api_refuel_confirm(refuel_id: int):
    try:
        row = _save_refuel_payload(refuel_id=refuel_id)
        return jsonify({"refuel": row, "dashboard": _build_dashboard(vehicle_id=row["vehicle_id"])})
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/api/refuels/<int:refuel_id>/dismiss")
def api_refuel_dismiss(refuel_id: int):
    if not fuelio.dismiss_draft_refuel(refuel_id, request.args.get("revision", -1)):
        return jsonify(error="Suggestion changed. Refresh and review."), 409
    return jsonify({"ok": True, "dashboard": _build_dashboard()})


@app.delete("/api/refuels/<int:refuel_id>")
def api_refuel_delete(refuel_id: int):
    with store._connect() as conn:
        target = conn.execute("SELECT vehicle_id FROM refuel_events WHERE id=?", (refuel_id,)).fetchone()
    if not target or not store.delete_refuel(refuel_id, request.args.get("revision", -1)):
        return jsonify(error="Fill changed. Refresh and review."), 409
    return jsonify({"ok": True, "dashboard": _build_dashboard(vehicle_id=target[0])})


@app.post("/api/weather")
def api_weather_lookup():
    body = _json_dict()
    if body.get("lat") is None or body.get("lon") is None:
        return jsonify({"error": "lat and lon are required."}), 400
    try:
        lat, lon = _validate_lat_lon(body["lat"], body["lon"])
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400
    try:
        return jsonify(fetch_weather(lat, lon, body.get("event_time")))
    except Exception as exc:
        return jsonify({"error": f"Weather lookup failed: {exc}"}), 502


# -------------------- Attachments (Receipt Photos — soft-deleted!) --------------------
@app.post("/api/attachments")
def api_upload_attachment():
    if "file" not in request.files:
        return jsonify({"error": "No file uploaded."}), 400
    f = request.files["file"]
    target_type = str(request.form.get("target_type") or "refuel").strip()
    if target_type not in ("refuel", "cost"):
        return jsonify({"error": "target_type must be 'refuel' or 'cost'."}), 400
    target_id_raw = str(request.form.get("target_id") or "")
    if not target_id_raw or not (target_id_raw.isascii() and target_id_raw.isdigit()):
        return jsonify({"error": "Valid target_id is required."}), 400
    target_id = int(target_id_raw)
    if not fuelio.target_exists(target_type, target_id):
        return jsonify({"error": f"{target_type} #{target_id} not found."}), 404
    orig = secure_filename(f.filename or "receipt.jpg")
    ext = Path(orig).suffix.lower() or ".jpg"
    if ext not in ALLOWED_UPLOAD_EXT:
        return jsonify({"error": f"File type {ext} not allowed."}), 400
    try:
        safe_mime = _validate_upload_bytes(ext, f.stream)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    stored = f"{uuid.uuid4().hex}{ext}"
    raw_bytes = f.read()
    try:
        if os.environ.get("VERCEL") or is_turso_enabled():
            db_mgr.put_file_blob(stored, "upload", raw_bytes, safe_mime, orig)
        else:
            db_mgr.uploads_dir.mkdir(parents=True, exist_ok=True)
            (db_mgr.uploads_dir / stored).write_bytes(raw_bytes)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    try:
        row = fuelio.add_attachment(target_type, target_id, stored, orig, safe_mime)
    except Exception:
        db_mgr.discard_unlinked_upload(stored, db_mgr.uploads_dir)
        raise
    return jsonify({"attachment": row, "dashboard": _build_dashboard()}), 201


@app.get("/api/uploads/<path:filename>")
def api_serve_upload(filename: str):
    return _serve_safe_file(db_mgr.uploads_dir, filename, kind="upload")


@app.delete("/api/attachments/<int:att_id>")
def api_delete_attachment(att_id: int):
    # Soft delete ONLY — physical file kept so Trash -> Restore brings it right back!
    if not fuelio.delete_attachment(att_id):
        return jsonify({"error": "Attachment not found."}), 404
    return jsonify({"ok": True, "dashboard": _build_dashboard()})


# -------------------- Digital Glovebox / Document Vault --------------------
@app.get("/api/documents")
def api_documents_list():
    vid_raw = request.args.get("vehicle_id") or ""
    vid = int(vid_raw) if (vid_raw.isascii() and vid_raw.isdigit()) else None
    return jsonify({"documents": vault.list_documents(vehicle_id=vid)})


@app.post("/api/documents")
def api_document_create():
    upload_spec = None
    if request.content_type and "multipart/form-data" in request.content_type:
        data = dict(request.form)
        f = request.files.get("file")
        if f and f.filename:
            orig = secure_filename(f.filename)
            ext = Path(orig).suffix.lower()
            if not ext:
                return jsonify({"error": "File must include an extension (.pdf, .png, .jpg, .webp, .gif, .heic)."}), 400
            if ext not in ALLOWED_UPLOAD_EXT:
                return jsonify({"error": f"File type {ext} not allowed."}), 400
            try:
                safe_mime = _validate_upload_bytes(ext, f.stream)
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
            upload_spec = (orig, ext, safe_mime, f.read())
    else:
        data = request.get_json(silent=True) or {}
    saved_path: Path | None = None
    saved_blob: str | None = None
    try:
        if upload_spec is not None:
            orig, ext, safe_mime, raw_bytes = upload_spec
            # Validate document metadata BEFORE writing bytes so bad payloads never leave orphans
            vault.validate_document_payload(data)
            stored = f"{uuid.uuid4().hex}{ext}"
            if os.environ.get("VERCEL") or is_turso_enabled():
                db_mgr.put_file_blob(stored, "document", raw_bytes, safe_mime, orig)
                saved_blob = stored
            else:
                db_mgr.documents_dir.mkdir(parents=True, exist_ok=True)
                saved_path = db_mgr.documents_dir / stored
                saved_path.write_bytes(raw_bytes)
            data["filename"] = stored
            data["original_name"] = orig
            data["mime_type"] = safe_mime
        doc = vault.save_document(data, operation=g.operation)
    except Exception as exc:
        if saved_path or saved_blob:
            db_mgr.discard_unlinked_upload(stored, db_mgr.documents_dir)
        if not isinstance(exc, (ValueError, TypeError)):
            raise
        return jsonify({"error": str(exc)}), 400
    return jsonify({"document": doc, "dashboard": _build_dashboard()}), 201


@app.get("/api/documents/file/<path:filename>")
def api_serve_document(filename: str):
    return _serve_safe_file(db_mgr.documents_dir, filename, kind="document")


@app.patch("/api/documents/<int:doc_id>")
def api_document_update(doc_id: int):
    body = _json_dict()
    try:
        doc = vault.save_document(body, doc_id=doc_id)
        return jsonify({"document": doc, "dashboard": _build_dashboard()})
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.delete("/api/documents/<int:doc_id>")
def api_document_delete(doc_id: int):
    if not vault.soft_delete_document(doc_id):
        return jsonify({"error": "Document not found."}), 404
    return jsonify({"ok": True, "dashboard": _build_dashboard()})


# -------------------- Tyre Pressure & Rotation Tracker --------------------
@app.get("/api/tyres")
def api_tyres_list():
    vid_raw = request.args.get("vehicle_id") or ""
    vid = int(vid_raw) if (vid_raw.isascii() and vid_raw.isdigit()) else None
    return jsonify({"tyre_logs": vault.list_tyre_logs(vehicle_id=vid)})


@app.post("/api/tyres")
def api_tyre_create():
    body = _json_dict()
    try:
        row = vault.save_tyre_log(body, operation=g.operation)
        return jsonify({"tyre_log": row, "dashboard": _build_dashboard()}), 201
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.patch("/api/tyres/<int:log_id>")
def api_tyre_update(log_id: int):
    body = _json_dict()
    try:
        row = vault.update_tyre_log(log_id, body)
        if not row:
            return jsonify({"error": "Tyre log not found."}), 404
        return jsonify({"tyre_log": row, "dashboard": _build_dashboard()})
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.delete("/api/tyres/<int:log_id>")
def api_tyre_delete(log_id: int):
    if not vault.soft_delete_tyre_log(log_id):
        return jsonify({"error": "Tyre log not found."}), 404
    return jsonify({"ok": True, "dashboard": _build_dashboard()})


# -------------------- Cost Log, Reminders, Stations, Geofences, Vehicles --------------------
@app.post("/api/costs")
def api_cost_create():
    body = _json_dict()
    try:
        return jsonify({"cost": fuelio.save_cost(body, operation=g.operation), "dashboard": _build_dashboard()}), 201
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.patch("/api/costs/<int:cost_id>")
def api_cost_update(cost_id: int):
    body = _json_dict()
    try:
        return jsonify({"cost": fuelio.save_cost(body, cost_id=cost_id, operation=g.operation), "dashboard": _build_dashboard()})
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.delete("/api/costs/<int:cost_id>")
def api_cost_delete(cost_id: int):
    if not fuelio.delete_cost(cost_id):
        return jsonify({"error": "Cost record not found."}), 404
    return jsonify({"ok": True, "dashboard": _build_dashboard()})


@app.post("/api/cost-categories")
def api_cost_category_create():
    body = _json_dict()
    try:
        return jsonify({"category": fuelio.add_cost_category(str(body.get("name") or ""), str(body.get("color") or "#8b5cf6")), "dashboard": _build_dashboard()}), 201
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/api/reminders")
def api_reminder_create():
    body = _json_dict()
    try:
        return jsonify({"reminder": fuelio.save_reminder(body, operation=g.operation), "dashboard": _build_dashboard()}), 201
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.patch("/api/reminders/<int:reminder_id>")
def api_reminder_update(reminder_id: int):
    body = _json_dict()
    try:
        return jsonify({"reminder": fuelio.save_reminder(body, reminder_id=reminder_id), "dashboard": _build_dashboard()})
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.delete("/api/reminders/<int:reminder_id>")
def api_reminder_delete(reminder_id: int):
    if not fuelio.delete_reminder(reminder_id):
        return jsonify({"error": "Reminder not found."}), 404
    return jsonify({"ok": True, "dashboard": _build_dashboard()})


@app.post("/api/reminders/seed-defaults")
def api_reminders_seed_defaults():
    body = _json_dict()
    try:
        vid = int(body.get("vehicle_id") if body.get("vehicle_id") not in (None, "") else 1)
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid vehicle_id."}), 400
    with store._lock, store._connect() as _vc:
        primary = _vc.execute("SELECT id FROM vehicles ORDER BY id ASC LIMIT 1").fetchone()
    if primary and vid == int(primary["id"]):
        base = store.get_dashboard_payload(limit_snapshots=1, include_raw=False, light=True)
        odo = float(base["latest"]["odometer_km"]) if (base.get("latest") and base["latest"].get("odometer_km")) else 0.0
    else:
        with fuelio._lock, fuelio._connect() as _fc:
            r_max = _fc.execute("SELECT MAX(odometer_km) FROM refuel_events WHERE COALESCE(vehicle_id, 1) = ? AND deleted_at IS NULL", (vid,)).fetchone()[0]
            c_max = _fc.execute("SELECT MAX(odometer_km) FROM costs WHERE COALESCE(vehicle_id, 1) = ? AND deleted_at IS NULL", (vid,)).fetchone()[0]
            t_max = _fc.execute("SELECT MAX(odometer_km) FROM tyre_logs WHERE COALESCE(vehicle_id, 1) = ? AND deleted_at IS NULL", (vid,)).fetchone()[0]
        odo = max([float(x) for x in (r_max, c_max, t_max) if x is not None], default=0.0)
    added = fuelio.seed_default_reminders(vehicle_id=vid, current_odo_km=odo)
    return jsonify({"ok": True, "added": added, "dashboard": _build_dashboard()})


@app.post("/api/notifications/test")
def api_notifications_test():
    body = _json_dict()
    alert_type = str((body or {}).get("alert_type") or "test").strip().lower()
    preview = bool((body or {}).get("preview"))
    tpl = build_test_alert(alert_type)
    if not tpl:
        return jsonify({"ok": False, "error": f"Unknown alert_type '{alert_type}'."}), 400
    expo_tokens = _get_expo_push_tokens()
    channels = notifier_channels(expo_tokens)
    settings = store.get_settings()
    quiet_now = bool(settings.get("notify_quiet_hours", True)) and _in_quiet_hours(datetime.now(IST))
    suppressed = tpl["priority"] != "critical" and quiet_now
    configured = notifier_configured(expo_tokens)
    if preview:
        return jsonify({
            "ok": True,
            "preview": True,
            "alert_type": tpl["key"],
            "label": tpl["label"],
            "title": tpl["title"],
            "body": tpl["body"],
            "priority": tpl["priority"],
            "quiet_hours_active": quiet_now,
            "suppressed_by_quiet_hours": suppressed,
            "channels": channels,
            "configured": configured,
        })
    if not configured:
        return jsonify({"ok": False, "error": "Set NOTIFY_WEBHOOK_URL, TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID, or register an Expo Push token (enable Native Expo Push Relay) first.", "channels": channels}), 400
    res = send_notification(tpl["title"], tpl["body"], priority=tpl["priority"], expo_tokens=expo_tokens)
    res.update({
        "alert_type": tpl["key"],
        "label": tpl["label"],
        "title": tpl["title"],
        "body": tpl["body"],
        "priority": tpl["priority"],
        "quiet_hours_active": quiet_now,
        "suppressed_by_quiet_hours": suppressed,
        "channels": channels,
    })
    return jsonify(res), (200 if res["ok"] else 502)


@app.route("/api/push/register", methods=["POST", "DELETE"])
def api_push_register():
    flags = get_feature_flags(store.get_runtime_meta)
    if request.method == "POST" and not flags.get("expo_push_alerts"):
        return jsonify({"error": "Native Expo Push Relay is disabled in Feature Flags."}), 403
    body = _json_dict()
    tok = str(body.get("token") or "").strip()
    if not is_valid_expo_token(tok):
        return jsonify({"error": "Invalid Expo Push token format."}), 400
    raw = store.get_runtime_meta("expo_push_tokens", [])
    tokens = [t for t in raw if isinstance(t, str) and is_valid_expo_token(t)] if isinstance(raw, list) else []
    if request.method == "DELETE":
        tokens = [t for t in tokens if t != tok]
    else:
        if tok not in tokens:
            tokens = (tokens + [tok])[-10:]
    store.set_runtime_meta("expo_push_tokens", tokens)
    return jsonify({"ok": True, "count": len(tokens)})


@app.post("/api/air-quality")
def api_air_quality():
    flags = get_feature_flags(store.get_runtime_meta)
    if not flags.get("external_location"):
        return jsonify({"error": "Online maps and place names are disabled in Feature Flags."}), 403
    if not flags.get("air_quality_compare"):
        return jsonify({"error": "Outside AQI vs Cabin PM2.5 is disabled in Feature Flags."}), 403
    body = _json_dict()
    lat_raw, lon_raw = body.get("lat"), body.get("lon")
    cabin_pm = None
    if lat_raw is None or lon_raw is None:
        latest = store.get_dashboard_payload(limit_snapshots=1, light=True).get("latest") or {}
        lat_raw, lon_raw = latest.get("lat"), latest.get("lon")
        cabin_pm = latest.get("fine_dust_pm")
    if lat_raw is None or lon_raw is None:
        return jsonify({"error": "No GPS coordinates available for air quality lookup."}), 400
    if cabin_pm is None and body.get("cabin_pm2_5") not in (None, ""):
        try:
            cabin_pm = float(body["cabin_pm2_5"])
        except (TypeError, ValueError):
            cabin_pm = None
    try:
        lat, lon = _validate_lat_lon(lat_raw, lon_raw)
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400
    try:
        aq = fetch_air_quality(lat, lon, persistent_cache=bool(flags.get("geo_resilience")))
        aq["cabin_pm2_5"] = cabin_pm
        out_pm = aq.get("pm2_5")
        if cabin_pm is not None and out_pm is not None and out_pm > 0:
            aq["filter_reduction_pct"] = round(((out_pm - cabin_pm) / out_pm) * 100.0, 1)
        else:
            aq["filter_reduction_pct"] = None
        return jsonify(aq)
    except Exception:
        logger.warning("Air quality lookup failed")
        return jsonify({"error": "Air quality lookup failed — try again later."}), 502


@app.post("/api/stations")
def api_fav_station_create():
    body = _json_dict()
    try:
        return jsonify({"station": fuelio.save_fav_station(body), "dashboard": _build_dashboard()}), 201
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.patch("/api/stations/<int:station_id>")
def api_fav_station_update(station_id: int):
    body = _json_dict()
    try:
        return jsonify({"station": fuelio.save_fav_station(body, station_id=station_id), "dashboard": _build_dashboard()})
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.delete("/api/stations/<int:station_id>")
def api_fav_station_delete(station_id: int):
    if not fuelio.delete_fav_station(station_id):
        return jsonify({"error": "Station not found."}), 404
    return jsonify({"ok": True, "dashboard": _build_dashboard()})


@app.post("/api/stations/nearby")
def api_stations_nearby():
    body = _json_dict()
    if body.get("lat") is None or body.get("lon") is None:
        return jsonify({"error": "lat and lon are required."}), 400
    try:
        lat, lon = _validate_lat_lon(body["lat"], body["lon"])
        radius_m = max(1000, min(30000, int(body.get("radius_m") or 8000)))
        category = str(body.get("category") or "fuel").strip().lower()
        from external_apis import NEARBY_POI_CATEGORIES
        if category not in NEARBY_POI_CATEGORIES:
            raise ValueError(f"Unsupported category: {category}")
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400
    flags = get_feature_flags(store.get_runtime_meta)
    if not flags.get("external_location"):
        return jsonify({"error": "Online maps and place names are disabled in Feature Flags."}), 403
    try:
        items = fetch_nearby_stations(
            lat, lon, radius_m=radius_m, resilient=bool(flags.get("geo_resilience")), category=category
        )
        return jsonify({"stations": items, "category": category, "radius_m": radius_m})
    except Exception as exc:
        logger.warning("Nearby POI search failed (%s): %s", category, type(exc).__name__)
        return jsonify({"error": "Nearby search failed — try again later."}), 502


@app.post("/api/stations/on-route")
def api_stations_on_route():
    body = _json_dict()
    coords = body.get("coords")
    if not isinstance(coords, list) or not coords:
        return jsonify({"error": "Route coordinates are required."}), 400
    if len(coords) > 5000:
        return jsonify({"error": "Too many route coordinates (max 5000)."}), 400
    try:
        pts = [
            _validate_lat_lon(c[0], c[1])
            for c in coords
            if isinstance(c, (list, tuple)) and len(c) >= 2
        ]
        if not pts:
            return jsonify({"error": "No valid route coordinates provided."}), 400
        buffer_km = float(body.get("buffer_km") or 2.0)
        if not math.isfinite(buffer_km):
            raise ValueError("buffer_km must be a finite number.")
        buffer_km = max(0.5, min(10.0, buffer_km))
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400
    flags = get_feature_flags(store.get_runtime_meta)
    if not flags.get("external_location"):
        return jsonify({"error": "Online maps and place names are disabled in Feature Flags."}), 403
    try:
        return jsonify({"stations": fetch_stations_on_route(pts, buffer_km=buffer_km, resilient=bool(flags.get("geo_resilience")))})
    except Exception as exc:
        logger.warning("On-route station search failed: %s", type(exc).__name__)
        return jsonify({"error": "On-route station search failed — try again later."}), 502


@app.post("/api/geofences")
def api_geofence_create():
    body = _json_dict()
    if str(body.get("name", "")).strip().casefold() == "home":
        latest = store.get_dashboard_payload(limit_snapshots=1, light=True)["latest"]
        try:
            req_lat, req_lon = float(body.get("lat")), float(body.get("lon"))
            coords_match = (
                math.isfinite(req_lat) and math.isfinite(req_lon)
                and latest is not None and latest.get("lat") is not None and latest.get("lon") is not None
                and abs(req_lat - float(latest["lat"])) <= 1e-6
                and abs(req_lon - float(latest["lon"])) <= 1e-6
            )
        except (TypeError, ValueError):
            coords_match = False
        if not can_anchor(latest) or not coords_match:
            return jsonify(error="Confirm a fresh, parked vehicle position before saving Home."), 409
    try:
        return jsonify({"geofence": fuelio.save_geofence(body, operation=g.operation), "dashboard": _build_dashboard()}), 201
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.patch("/api/geofences/<int:gf_id>")
def api_geofence_update(gf_id: int):
    body = _json_dict()
    existing = next((g for g in fuelio.list_geofences() if int(g["id"]) == gf_id), None)
    if not existing:
        return jsonify({"error": "Geofence not found."}), 404
    eff_name = str(body.get("name") if "name" in body else existing.get("name") or "").strip()
    if eff_name.casefold() == "home":
        latest = store.get_dashboard_payload(limit_snapshots=1, light=True)["latest"]
        try:
            req_lat = float(body["lat"] if "lat" in body else existing["lat"])
            req_lon = float(body["lon"] if "lon" in body else existing["lon"])
            coords_match = (
                math.isfinite(req_lat) and math.isfinite(req_lon)
                and latest is not None and latest.get("lat") is not None and latest.get("lon") is not None
                and abs(req_lat - float(latest["lat"])) <= 1e-6
                and abs(req_lon - float(latest["lon"])) <= 1e-6
            )
        except (TypeError, ValueError):
            coords_match = False
        if not can_anchor(latest) or not coords_match:
            return jsonify(error="Confirm a fresh, parked vehicle position before saving Home."), 409
    try:
        updated = fuelio.update_geofence(gf_id, body)
        if not updated:
            return jsonify({"error": "Geofence not found."}), 404
        return jsonify({"geofence": updated, "dashboard": _build_dashboard()})
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.delete("/api/geofences/<int:gf_id>")
def api_geofence_delete(gf_id: int):
    if not fuelio.delete_geofence(gf_id):
        return jsonify({"error": "Geofence not found."}), 404
    return jsonify({"ok": True, "dashboard": _build_dashboard()})


@app.post("/api/vehicles")
def api_vehicle_create():
    body = _json_dict()
    try:
        return jsonify({"vehicle": fuelio.save_vehicle(body), "dashboard": _build_dashboard()}), 201
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.patch("/api/vehicles/<int:vehicle_id>")
def api_vehicle_update(vehicle_id: int):
    body = _json_dict()
    try:
        return jsonify({"vehicle": fuelio.save_vehicle(body, vehicle_id=vehicle_id), "dashboard": _build_dashboard()})
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


# -------------------- Soft-Delete Trash & Restore --------------------
@app.get("/api/trash")
def api_trash_list():
    try:
        offset = _int_arg("offset", 0, 0, 2147483647)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(db_mgr.list_trash_summary(offset=offset))


@app.post("/api/trash/restore")
def api_trash_restore():
    body = _json_dict()
    try:
        ok = db_mgr.restore_item(str(body.get("table") or ""), int(body.get("id") or 0))
        if not ok:
            return jsonify({"error": "Item not found."}), 404
        return jsonify({"ok": True, "dashboard": _build_dashboard()})
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/api/trash/purge")
def api_trash_purge():
    body = _json_dict()
    try:
        tbl = str(body.get("table") or "")
        item_id = int(body.get("id") or 0)
        ok = db_mgr.purge_trash_item(tbl, item_id)
        if not ok:
            return jsonify({"error": "Item not found in trash."}), 404
        logger.warning("AUDIT | trash_purge | table=%s | id=%d", tbl, item_id)
        return jsonify({"ok": True, "trash": db_mgr.list_trash()})
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


# -------------------- Fuelio Import / Maintenance / Raw / Settings --------------------
@app.post("/api/fuelio/import")
def api_fuelio_import():
    if "file" in request.files:
        text = request.files["file"].read().decode("utf-8", errors="replace")
    else:
        raw_json = request.get_json(silent=True)
        text = str((raw_json if isinstance(raw_json, dict) else {}).get("csv_text") or "")
    if not text.strip():
        return jsonify({"error": "Empty CSV file."}), 400
    try:
        target = (request.form if request.files else _json_dict()).get("vehicle_id")
        if not str(target).isascii() or not str(target).isdigit():
            return jsonify(error="Choose a vehicle before importing."), 400
        preview = request.args.get("preview") == "1"
        counts = fuelio.import_fuelio_csv(text, vehicle_id=int(target), preview=preview)
        if preview:
            return jsonify(ok=True, counts=counts)
        return jsonify({"ok": True, "counts": counts, "dashboard": _build_dashboard(vehicle_id=int(target))})
    except ValueError as exc:
        message = str(exc)
        if message.startswith(("Fill ", "Missing date in fill", "Invalid odometer in fill", "Invalid amount in fill",
                               "Repeated history", "Conflicting fill", "Odometer decreases", "No recognised history")):
            return jsonify(error=message), 400
        return jsonify(error="Check the destination vehicle and history format."), 400
    except Exception as exc:
        logger.warning("CSV import failed: %s", type(exc).__name__)
        return jsonify({"error": "Import failed — check CSV format and try again."}), 400


@app.patch("/api/maintenance")
def api_maintenance_update():
    body = _json_dict()
    item_name = str(body.get("item_name") or "").strip()
    if not item_name or body.get("last_service_km") is None:
        return jsonify({"error": "item_name and last_service_km are required."}), 400
    try:
        km = float(body["last_service_km"])
        if not math.isfinite(km) or km < 0:
            raise ValueError("last_service_km must be a non-negative finite number.")
        if not store.update_maintenance_baseline(item_name, km):
            return jsonify({"error": "Maintenance item not found."}), 404
        return jsonify({"ok": True, "dashboard": _build_dashboard()})
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.get("/api/snapshots/<int:snapshot_id>/raw")
def api_snapshot_raw(snapshot_id: int):
    row = store.get_snapshot_raw(snapshot_id)
    if not row:
        return jsonify({"error": "Snapshot not found."}), 404
    return jsonify(row)


@app.get("/api/settings")
def api_get_settings():
    return jsonify(store.get_settings())


@app.post("/api/settings")
def api_update_settings():
    body = _json_dict()
    try:
        settings = store.update_settings(body)
        if any(k.endswith("_interval_s") or k == "auto_poll_enabled" for k in body):
            poller.trigger_wake()
        return jsonify({"settings": settings, "dashboard": _build_dashboard()})
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


# -------------------- Feature Flags, Smart Tools & Automations --------------------
@app.get("/api/features")
def api_features_get():
    return jsonify({
        "flags": get_feature_flags(store.get_runtime_meta),
        "registry": get_feature_registry_with_state(store.get_runtime_meta),
        "integration_status": _get_integration_status(),
    })


@app.get("/api/integrations/status")
def api_integrations_status():
    return jsonify({"status": _get_integration_status()})


@app.post("/api/features")
def api_features_update():
    body = _json_dict()
    if not isinstance(body, dict):
        return jsonify({"error": "JSON object body required."}), 400
    current = get_feature_flags(store.get_runtime_meta)
    if "key" in body or "enabled" in body:
        key = str(body.get("key") or "")
        en = body.get("enabled")
        if key not in current:
            return jsonify({"error": f"Unknown feature flag: {key}"}), 400
        if not isinstance(en, bool):
            return jsonify({"error": "enabled must be a JSON boolean."}), 400
        patch = {key: en}
    else:
        patch = body.get("flags") if isinstance(body.get("flags"), dict) else body
        if not isinstance(patch, dict):
            return jsonify({"error": "flags must be a JSON object."}), 400
        unknown = sorted(k for k in patch if k not in current)
        if unknown:
            return jsonify({"error": f"Unknown feature flag(s): {', '.join(unknown)}"}), 400
        for k, v in patch.items():
            if not isinstance(v, bool):
                return jsonify({"error": f"Flag '{k}' must be a JSON boolean."}), 400
    for k, v in patch.items():
        if k in current:
            current[k] = v
    saved = normalize_flags(current)
    store.set_runtime_meta("feature_flags", saved)
    if saved.get("sentry_telemetry"):
        _maybe_init_sentry()
    return jsonify({
        "ok": True,
        "flags": saved,
        "registry": get_feature_registry_with_state(store.get_runtime_meta),
        "integration_status": _get_integration_status(),
        "dashboard": _build_dashboard(),
    })


@app.post("/api/receipt/parse")
def api_receipt_parse():
    body = _json_dict()
    text = str(body.get("text") or "")
    res = parse_receipt_text(text)
    if not res.get("ok"):
        return jsonify(res), 400
    return jsonify(res)


@app.post("/api/receipt/ocr")
def api_receipt_ocr():
    if not get_feature_flags(store.get_runtime_meta).get("receipt_ocr"):
        return jsonify({"error": "Fuel Bill Photo OCR Auto-Fill is disabled in Feature Flags."}), 403
    if "file" not in request.files:
        return jsonify({"error": "Upload a receipt photo under field 'file'."}), 400
    f = request.files["file"]
    data = f.read(5 * 1024 * 1024 + 1)
    if len(data) > 5 * 1024 * 1024:
        return jsonify({"error": "Receipt photo must be under 5 MB."}), 413
    mime = (f.mimetype or "").strip().lower()
    if mime not in ("image/jpeg", "image/png", "image/webp"):
        ext = Path(f.filename or "").suffix.lower()
        mime = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}.get(ext, "")
    res = ocr_receipt_image(data, mime_type=mime)
    status_code = int(res.pop("status_code", 200 if res.get("ok") else 400))
    return jsonify(res), status_code


def _external_base_url() -> str:
    base = request.host_url.rstrip("/")
    if base.startswith("http://") and (
        request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower() == "https"
        or os.environ.get("VERCEL")
    ):
        base = "https://" + base[len("http://"):]
    return base


_CREATES = {
    "/api/refuels": ("refuel_events", "refuel"),
    "/api/costs": ("costs", "cost"),
    "/api/trips": ("external_trips", "trip"),
    "/api/tyres": ("tyre_logs", "tyre_log"),
    "/api/documents": ("documents", "document"),
    "/api/reminders": ("reminders", "reminder"),
    "/api/geofences": ("geofences", "geofence"),
}


_PARKED_WRITES = {"/api/parking-note": "parking_note", "/api/valet": "valet_mode"}
_VALET_WAITING = "Waiting for fresh parked GPS. The first confirmed parked fix will set the boundary."


def _replay_parked(path, receipt):
    field = _PARKED_WRITES[path]
    dashboard = _build_dashboard(limit=30, light=True) if field == "valet_mode" else _build_dashboard()
    current = dashboard[field]
    if digest_json(current) != receipt.get("result_digest"):
        # A newer edit, anchor or alert superseded this request. Never reapply
        # the old intent or return the newer state as the original confirmation.
        return jsonify(error="Already saved, but the state has since changed. Sync before retrying."), 409
    payload = {"ok": True, field: current, "dashboard": dashboard}
    if field == "valet_mode" and current.get("enabled") and current.get("anchor_lat") is None:
        payload["warning"] = _VALET_WAITING
    response = jsonify(payload)
    response.headers["X-Idempotent-Replay"] = "1"
    return response, 200


def _replay():
    key, path, fingerprint = g.operation
    with db_mgr._lock, db_mgr.connect() as conn:
        row = conn.execute("SELECT response_json FROM idempotency_keys WHERE key=?", (key,)).fetchone()
        if not row:
            return None
        receipt = json.loads(row["response_json"])
        if "fingerprint" in receipt and receipt["fingerprint"] != fingerprint:
            return jsonify(error="This operation ID already belongs to another change."), 409
        if path in _PARKED_WRITES:
            if "fingerprint" not in receipt:
                return jsonify(error="Cannot verify previous operation. Sync before retrying."), 409
        elif "fingerprint" in receipt:
            table, field = _CREATES.get("/api/costs" if path.startswith("/api/costs/") else path,
                                        ("refuel_events", "refuel"))
            record = conn.execute(f"SELECT * FROM {table} WHERE id=?", (receipt["id"],)).fetchone()
            payload = {field: dict(record) if record else {"id": receipt["id"]}}
        else:
            # Older builds stored a dashboard. Do not replay stale telemetry.
            payload = {k: v for k, v in receipt.items() if k != "dashboard"}
    if path in _PARKED_WRITES:
        return _replay_parked(path, receipt)
    response = jsonify(payload)
    response.headers["X-Idempotent-Replay"] = "1"
    return response, (201 if path in _CREATES else 200)


@app.before_request
def _check_idempotency():
    g.operation = None
    raw = request.headers.get("Idempotency-Key", "").strip()
    refuel_write = request.endpoint in {"api_refuel_update", "api_refuel_confirm"}
    scope = request.headers.get("X-Venue-Scope")
    if scope is not None and scope != _offline_scope():
        return jsonify(error="Hub changed. Review this change before retrying."), 409
    parked = request.method == "POST" and request.path in _PARKED_WRITES
    if parked and "Idempotency-Key" in request.headers and not (raw and raw.isascii() and raw.isprintable()):
        return jsonify(error="Invalid operation ID."), 400
    if not raw or not (parked or request.endpoint == "api_cost_update" or refuel_write
                       or (request.method == "POST" and request.path in _CREATES)):
        return None
    if len(raw) > 128:
        return jsonify(error="Operation ID too long."), 400
    key = hashlib.sha256(f"{request.method}:{request.path}:{raw}".encode()).hexdigest()
    data = request.get_json(silent=True) if request.is_json else request.form.to_dict(flat=False)
    digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode())
    for name, upload in request.files.items(multi=True):
        digest.update(json.dumps([name, upload.filename]).encode())
        digest.update(upload.read())
        upload.seek(0)
    g.operation = (key, request.path, digest.hexdigest())
    return _replay()


@app.errorhandler(sqlite3.IntegrityError)
def _conflicting_write(error):
    if getattr(g, "operation", None):
        replay = _replay()
        if replay is not None:
            return replay
    return jsonify(error="Record conflicts with an existing entry."), 409


@app.get("/api/webhooks/fastag/config")
def api_fastag_config():
    @after_this_request
    def private_config(response):
        response.headers["Cache-Control"] = "private, no-store"
        return response

    key = str(store.get_runtime_meta("fastag_webhook_key", "") or "")
    base = _external_base_url()
    return jsonify({
        "configured": bool(key),
        "key": key,
        "webhook_url": f"{base}/api/webhooks/fastag",
        "header_name": "X-Fastag-Key",
    })


@app.post("/api/webhooks/fastag/rotate-key")
def api_fastag_rotate_key():
    key = secrets.token_urlsafe(18)
    store.set_runtime_meta("fastag_webhook_key", key)
    logger.info("AUDIT | fastag_key_rotated")
    base = _external_base_url()
    return jsonify({
        "ok": True,
        "key": key,
        "webhook_url": f"{base}/api/webhooks/fastag",
        "header_name": "X-Fastag-Key",
    })


@app.post("/api/webhooks/fastag")
def api_fastag_webhook():
    stored_key = str(store.get_runtime_meta("fastag_webhook_key", "") or "").strip()
    raw_body = request.get_json(silent=True)
    body = raw_body if isinstance(raw_body, dict) else {}
    # Reject query-string ?key= secrets so tokens never leak into proxy/access logs.
    provided_key = request.headers.get("X-Fastag-Key", "").strip()
    authorized = _has_valid_api_token() or bool(session.get("venue_auth")) or (
        stored_key and provided_key and hmac.compare_digest(provided_key, stored_key)
    )
    if not authorized:
        return jsonify({"ok": False, "error": "Unauthorized — provide valid Bearer token or FASTag webhook key."}), 401

    if not get_feature_flags(store.get_runtime_meta).get("fastag_webhook", False):
        return jsonify(ok=False, error="FASTag auto-logging is disabled."), 403

    raw_text = str(
        body.get("text") or body.get("sms") or body.get("message")
        or request.form.get("text") or request.form.get("sms") or request.form.get("message")
        or ""
    )[:2000]
    parsed = parse_fastag_sms(raw_text)
    if not parsed.get("ok"):
        return jsonify(parsed), 400
    if not parsed.get("is_debit"):
        return jsonify({**parsed, "saved": False})

    # Continue honoring receipts from builds before durable event IDs.
    recent_hashes = store.get_runtime_meta("fastag_seen_hashes", [])
    if not isinstance(recent_hashes, list):
        recent_hashes = []
    h = parsed["raw_hash"]
    if h in recent_hashes:
        return jsonify({"ok": True, "is_debit": True, "saved": False, "duplicate": True, "parsed": parsed})

    cats = fuelio.get_fuelio_payload().get("cost_categories") or []
    toll_cat = next((c for c in cats if any(k in str(c.get("name", "")).lower() for k in ("toll", "fastag"))), None)
    cat_id = int(toll_cat["id"]) if toll_cat else (int(cats[0]["id"]) if cats else 1)
    latest_odo = (store.get_dashboard_payload(limit_snapshots=1, include_raw=False, light=True).get("latest") or {}).get("odometer_km")
    event_id = "fastag:" + parsed["event_id"]
    try:
        cost = fuelio.save_cost({
            "title": parsed["title"], "category_id": cat_id, "amount": parsed["amount"],
            "event_time": parsed["event_time"], "odometer_km": latest_odo,
            "is_income": False, "notes": "Auto-logged via FASTag webhook",
        }, operation=(event_id, request.path, event_id))
    except sqlite3.IntegrityError:
        with db_mgr._lock, db_mgr.connect() as conn:
            if not conn.execute("SELECT 1 FROM idempotency_keys WHERE key=?", (event_id,)).fetchone():
                raise
        return jsonify(ok=True, is_debit=True, saved=False, duplicate=True, parsed=parsed)
    return jsonify({"ok": True, "is_debit": True, "saved": True, "cost": cost, "parsed": parsed}), 201


@app.post("/api/parking-note")
def api_parking_note_save():
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or ("clear" in body and not isinstance(body["clear"], bool)):
        return jsonify(error="Expected a parking note object and a boolean clear flag."), 400
    if body.get("clear"):
        store.set_runtime_meta("parking_note", None, operation=g.operation)
        return jsonify({"ok": True, "parking_note": None, "dashboard": _build_dashboard()})
    note_txt = str(body.get("note") or "").strip()[:240]
    pillar = str(body.get("pillar") or "").strip()[:60]
    tm_raw = str(body.get("timer_min") or "").strip()
    timer_min = int(tm_raw) if (tm_raw.isascii() and tm_raw.isdigit()) else 0
    timer_ends = str(body.get("timer_ends_at") or "").strip() or None
    if timer_ends:
        try:
            datetime.fromisoformat(timer_ends.replace("Z", "+00:00"))
        except ValueError:
            return jsonify({"error": "Invalid timer_ends_at ISO timestamp."}), 400
    if timer_min > 0 and not timer_ends:
        timer_ends = (datetime.now(IST) + timedelta(minutes=min(timer_min, 10080))).isoformat()
    payload = {
        "note": note_txt,
        "pillar": pillar,
        "timer_ends_at": timer_ends,
        "updated_at": datetime.now(IST).strftime("%Y-%m-%d %H:%M IST"),
    }
    store.set_runtime_meta("parking_note", payload, operation=g.operation)
    return jsonify({"ok": True, "parking_note": payload, "dashboard": _build_dashboard()})


@app.post("/api/emergency-card")
def api_emergency_card_save():
    body = _json_dict()
    card = {}
    for k, default_v in _DEFAULT_EMERGENCY_CARD.items():
        card[k] = str(body.get(k) if body.get(k) is not None else default_v).strip()[:160]
    store.set_runtime_meta("emergency_card", card)
    return jsonify({"ok": True, "emergency_card": card, "dashboard": _build_dashboard()})


@app.post("/api/valet")
def api_valet_toggle():
    body = _json_dict()
    if not isinstance(body.get("enabled"), bool):
        return jsonify({"error": "enabled must be a JSON boolean."}), 400
    enable = body["enabled"]
    dash = _build_dashboard(limit=5, light=True)
    latest = dash.get("latest") or {}
    warning = ""
    if enable:
        try:
            max_spd = max(20, min(160, int(body.get("max_speed_kmh") if body.get("max_speed_kmh") not in (None, "") else 60)))
            rad_m = max(100, min(10000, int(body.get("radius_m") if body.get("radius_m") not in (None, "") else 500)))
        except (ValueError, TypeError) as exc:
            return jsonify({"error": str(exc)}), 400
        anchored = can_anchor(latest)
        if not anchored:
            warning = _VALET_WAITING
        cfg = {
            "enabled": True,
            "max_speed_kmh": max_spd,
            "radius_m": rad_m,
            "gps_state": "Waiting for fresh GPS" if anchored else "Awaiting parked GPS",
            "anchor_lat": latest.get("lat") if anchored else None,
            "anchor_lon": latest.get("lon") if anchored else None,
            "anchor_odo_km": latest.get("odometer_km"),
            "started_at": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"),
            "max_seen_speed": 0.0,
            "distance_driven_km": 0.0,
            "last_distance_m": 0,
            "alerts": [],
        }
    else:
        prev = store.get_runtime_meta("valet_mode", {})
        cfg = {**(prev if isinstance(prev, dict) else {}), "enabled": False, "stopped_at": datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")}
    store.set_runtime_meta("valet_mode", cfg, operation=g.operation)
    return jsonify({"ok": True, "valet_mode": cfg, **({"warning": warning} if warning else {}), "dashboard": _build_dashboard(limit=30, light=True)})


def _opt_vehicle_id(body: dict) -> int | None:
    raw = str(body.get("vehicle_id") if body.get("vehicle_id") not in (None, "") else "").strip()
    return int(raw) if (raw.isascii() and raw.isdigit()) else None


def _active_vehicle_tank_l(dash: dict) -> float:
    vehicles = (dash.get("fuelio") or {}).get("vehicles") or []
    active_vid = dash.get("active_vehicle_id")
    veh = next((v for v in vehicles if v.get("id") == active_vid), None) or (vehicles[0] if vehicles else {})
    return float((veh or {}).get("tank_capacity_l") or (dash.get("settings") or {}).get("tank_capacity_l") or 45.0)


@app.post("/api/trip-planner")
def api_trip_planner():
    body = _json_dict()
    try:
        dist = float(body.get("distance_km") or 0)
        buf = float(body.get("buffer_pct") if body.get("buffer_pct") not in (None, "") else 15.0)
        if not math.isfinite(dist) or dist <= 0:
            return jsonify({"error": "Enter distance greater than 0 km."}), 400
        if not math.isfinite(buf) or buf < 0 or buf > 60:
            return jsonify({"error": "buffer_pct must be between 0 and 60."}), 400
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid distance_km or buffer_pct."}), 400

    vid = _opt_vehicle_id(body)
    dash = _build_dashboard(limit=5, vehicle_id=vid, light=True)
    is_bluelink = (dash.get("smart") or {}).get("is_bluelink_vehicle") is not False
    st = (dash.get("fuelio") or {}).get("stats") or {}
    an = dash.get("analytics") or {}
    plan = compute_trip_plan(
        distance_km=dist,
        round_trip=bool(body.get("round_trip")),
        current_fuel_l=(an.get("fuel_remaining_l_est") if is_bluelink else None),
        tank_capacity_l=_active_vehicle_tank_l(dash),
        real_avg_kml=st.get("weighted_avg_kml"),
        last_price_l=st.get("last_fuel_price"),
        buffer_pct=buf,
    )
    stations = []
    if body.get("dest_lat") is not None and body.get("dest_lon") is not None:
        try:
            dlat, dlon = _validate_lat_lon(body["dest_lat"], body["dest_lon"])
        except (ValueError, TypeError) as exc:
            return jsonify({"error": str(exc)}), 400
        if get_feature_flags(store.get_runtime_meta).get("external_location"):
            latest = (dash.get("latest") or {}) if is_bluelink else {}
            if latest.get("lat") is not None and latest.get("lon") is not None:
                try:
                    pts = [
                        (float(latest["lat"]), float(latest["lon"])),
                        (dlat, dlon),
                    ]
                    stations = fetch_stations_on_route(pts, buffer_km=3.0)[:10]
                except Exception:
                    stations = []
    return jsonify({"ok": True, "plan": plan, "stations": stations})


@app.post("/api/trips/split")
def api_trips_split():
    body = _json_dict()
    try:
        people = max(1, min(20, int(body.get("people") if body.get("people") not in (None, "") else 2)))
        dist = float(body.get("distance_km") or 0)
        tolls = float(body.get("extra_tolls_inr") or 0)
        if not math.isfinite(dist) or dist < 0 or not math.isfinite(tolls) or tolls < 0:
            raise ValueError("distance_km and extra_tolls_inr must be non-negative finite numbers.")
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400
    start_date = str(body.get("start_date") or "").strip()
    end_date = str(body.get("end_date") or "").strip()
    if start_date and end_date and start_date[:10] > end_date[:10]:
        return jsonify({"error": "start_date must be on or before end_date."}), 400
    vid = _opt_vehicle_id(body)
    dash = _build_dashboard(limit=5, vehicle_id=vid, light=True)
    f = dash.get("fuelio") or {}
    st = f.get("stats") or {}
    res = compute_trip_split(
        title=str(body.get("title") or "Road Trip"),
        people=people,
        start_date=start_date,
        end_date=end_date,
        distance_km=dist,
        extra_tolls_inr=tolls,
        fuel_mode=str(body.get("fuel_mode") or "auto"),
        refuels=f.get("refuels") or [],
        costs=f.get("costs") or [],
        fuel_cost_per_km=st.get("fuel_cost_per_km"),
        avg_kml=st.get("weighted_avg_kml"),
        last_price_l=st.get("last_fuel_price"),
    )
    return jsonify({"ok": True, "split": res})


@app.get("/api/reports/service-brief")
def api_service_brief():
    dash = _build_dashboard(limit=120)
    brief = build_service_brief(dash)
    if request.args.get("format") == "html":
        return Response(render_service_brief_html(brief), mimetype="text/html; charset=utf-8")
    return jsonify({"ok": True, "brief": brief})


@app.get("/api/reports/catalog")
def api_reports_catalog():
    return jsonify({"reports": REPORT_CATALOG})


@app.post("/api/india/bunk-tag")
def api_india_bunk_tag():
    body = _json_dict()
    station = str(body.get("station") or "").strip()
    tag = str(body.get("tag") or "").strip().lower()
    note = str(body.get("note") or "").strip()[:180]
    if not station:
        return jsonify({"error": "Station name is required."}), 400
    if tag not in ("", "trusted", "coco", "pit_stop", "avoid", "clear"):
        return jsonify({"error": "Invalid bunk tag."}), 400
    tags = store.get_runtime_meta("bunk_tags", {})
    if not isinstance(tags, dict):
        tags = {}
    key = station.casefold()
    if tag in ("", "clear"):
        tags.pop(key, None)
    else:
        tags[key] = {"station": station, "tag": tag, "note": note, "updated_at": datetime.now(IST).strftime("%Y-%m-%d %H:%M")}
    store.set_runtime_meta("bunk_tags", tags)
    return jsonify({"ok": True, "bunk_tags": tags, "dashboard": _build_dashboard()})


@app.post("/api/india/fastag-anchor")
def api_india_fastag_anchor():
    body = _json_dict()
    try:
        bal = float(body.get("balance_inr"))
        if not math.isfinite(bal) or bal < -10000 or bal > 500000:
            raise ValueError
    except (ValueError, TypeError):
        return jsonify({"error": "Enter a valid FASTag balance (-10000 to 500000)."}), 400
    at = str(body.get("at") or datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")).strip()
    anchor = {"balance_inr": round(bal, 2), "at": at}
    store.set_runtime_meta("fastag_anchor", anchor)
    return jsonify({"ok": True, "fastag_anchor": anchor, "dashboard": _build_dashboard()})


@app.post("/api/india/baselines")
def api_india_baselines():
    body = _json_dict()
    cur = store.get_runtime_meta("india_baselines", {})
    if not isinstance(cur, dict):
        cur = {}
    try:
        if "arai_kml" in body and body["arai_kml"] not in (None, ""):
            v = float(body["arai_kml"])
            if not math.isfinite(v) or v <= 0 or v > 60:
                return jsonify({"error": "ARAI km/L must be between 1 and 60."}), 400
            cur["arai_kml"] = round(v, 2)
        if "cab_rate_per_km" in body and body["cab_rate_per_km"] not in (None, ""):
            v = float(body["cab_rate_per_km"])
            if not math.isfinite(v) or v <= 0 or v > 200:
                return jsonify({"error": "Cab rate ₹/km must be between 1 and 200."}), 400
            cur["cab_rate_per_km"] = round(v, 2)
        if "fastag_low_inr" in body and body["fastag_low_inr"] not in (None, ""):
            v = float(body["fastag_low_inr"])
            if not math.isfinite(v) or v < 0 or v > 50000:
                return jsonify({"error": "FASTag low threshold must be between 0 and 50000."}), 400
            cur["fastag_low_inr"] = round(v, 0)
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid numeric value."}), 400
    store.set_runtime_meta("india_baselines", cur)
    return jsonify({"ok": True, "baselines": cur, "dashboard": _build_dashboard()})


@app.post("/api/india/service-visit")
def api_india_service_visit():
    body = _json_dict()
    cid = str(body.get("cost_id") or "").strip()
    if not cid.isascii() or not cid.isdigit():
        return jsonify({"error": "Valid numeric cost_id is required."}), 400
    meta = store.get_runtime_meta("asc_meta", {})
    if not isinstance(meta, dict):
        meta = {}
    est_raw = body.get("estimate_inr")
    est_val = None
    if est_raw not in (None, ""):
        try:
            est_val = round(float(est_raw), 2)
            if not math.isfinite(est_val) or est_val < 0:
                raise ValueError
        except (ValueError, TypeError):
            return jsonify({"error": "Estimate ₹ must be non-negative."}), 400
    meta[cid] = {
        "asc_name": str(body.get("asc_name") or "").strip()[:120],
        "estimate_inr": est_val,
        "warranty_covered": bool(body.get("warranty_covered")),
    }
    store.set_runtime_meta("asc_meta", meta)
    return jsonify({"ok": True, "asc_meta": meta[cid], "dashboard": _build_dashboard()})


@app.post("/api/ownership-value")
def api_ownership_value_save():
    body = _json_dict()
    try:
        purchase = float(body.get("purchase_price_inr") or 0)
        resale = float(body.get("current_value_inr") or 0)
        if not math.isfinite(purchase) or not math.isfinite(resale) or purchase < 0 or resale < 0:
            raise ValueError("Values must be non-negative finite numbers.")
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400
    val = {"purchase_price_inr": round(purchase, 2), "current_value_inr": round(resale, 2)}
    store.set_runtime_meta("ownership_value", val)
    return jsonify({"ok": True, "ownership_value": val, "dashboard": _build_dashboard()})


@app.get("/api/reports/generate/<kind>")
def api_report_generate(kind: str):
    start_q = str(request.args.get("start") or "").strip()[:10]
    end_q = str(request.args.get("end") or "").strip()[:10]
    if start_q and end_q and start_q > end_q:
        return jsonify({"error": "Start date must be on or before end date."}), 400
    vid_raw = request.args.get("vehicle_id") or ""
    vid = int(vid_raw) if (vid_raw.isascii() and vid_raw.isdigit()) else None
    if kind == "trips_csv":
        import csv
        import io
        dash_csv = _build_dashboard(limit=1, vehicle_id=vid, light=True)
        trips_all = (dash_csv.get("fuelio") or {}).get("trips") or []
        def _safe_cell(v):
            if isinstance(v, str) and v and v[0] in ("=", "+", "-", "@", "\t", "\r"):
                return "'" + v
            return v
        buf = io.StringIO()
        fields = ["source", "start_time", "end_time", "title", "start_name", "end_name", "category_name", "distance_km", "duration_min", "avg_speed_kmh", "max_speed_kmh", "cost_inr", "notes"]
        w = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for t in trips_all:
            day = str(t.get("start_time") or "")[:10]
            if start_q and day and day < start_q:
                continue
            if end_q and day and day > end_q:
                continue
            row = {k: _safe_cell(t.get(k)) for k in fields}
            row["cost_inr"] = _safe_cell(t.get("cost_inr") if t.get("cost_inr") is not None else t.get("trip_cost"))
            w.writerow(row)
        return Response(
            buf.getvalue(),
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="venue_trips.csv"'},
        )
    valid = {"sellers", "custom", "tco", "trips", "annual", "efficiency", "maintenance"}
    if kind not in valid:
        return jsonify({"error": f"Unknown report kind: {kind}"}), 400
    dash = _build_dashboard(limit=200, vehicle_id=vid)
    sections_raw = (request.args.get("sections") or "").strip()
    cols_raw = (request.args.get("columns") or "").strip()
    html_doc = render_report_html(
        kind,
        dash,
        start=start_q,
        end=end_q,
        sections=[s.strip() for s in sections_raw.split(",") if s.strip()] or None,
        columns=[c.strip() for c in cols_raw.split(",") if c.strip()] or None,
        ownership_val=dash.get("ownership_value") or {},
        include_plate=request.args.get("include_plate") == "1",
        year=str(request.args.get("year") or "").strip(),
        vehicle_id=vid,
    )
    return Response(html_doc, mimetype="text/html; charset=utf-8")


@app.post("/api/route-planner")
def api_route_planner():
    """Free A→B road route planner using Nominatim + OSRM + Overpass + real-world economy."""
    body = _json_dict()
    deadline = time.monotonic() + 42.0
    vid = _opt_vehicle_id(body)
    dash = _build_dashboard(limit=5, vehicle_id=vid, light=True)
    is_bluelink = (dash.get("smart") or {}).get("is_bluelink_vehicle") is not False
    latest = (dash.get("latest") or {}) if is_bluelink else {}
    st = (dash.get("fuelio") or {}).get("stats") or {}
    an = dash.get("analytics") or {}

    origin_q = str(body.get("origin") or "").strip()
    dest_q = str(body.get("destination") or "").strip()
    if not dest_q:
        return jsonify({"error": "Enter a destination (city or place)."}), 400
    flags = get_feature_flags(store.get_runtime_meta)
    if not flags.get("external_location"):
        return jsonify({"error": "Online maps and place names are disabled in Feature Flags."}), 403
    resilient = bool(flags.get("geo_resilience"))
    enhanced = bool(flags.get("enhanced_routing"))

    # Resolve origin (defaults to car's latest parked GPS if blank)
    origin_info = None
    if origin_q:
        origin_info = fetch_nominatim_search(origin_q, timeout=6.0, max_attempts=1, resilient=resilient)
        if not origin_info:
            return jsonify({"error": f"Could not find origin '{origin_q}'."}), 404
    elif latest.get("lat") is not None and latest.get("lon") is not None:
        origin_info = {"name": "Parked Venue", "display_name": "Current Car GPS", "lat": float(latest["lat"]), "lon": float(latest["lon"])}
    else:
        return jsonify({"error": "No car GPS available — enter a starting city."}), 400

    dest_info = fetch_nominatim_search(dest_q, timeout=6.0, max_attempts=1, resilient=resilient)
    if not dest_info:
        return jsonify({"error": f"Could not find destination '{dest_q}'."}), 404

    route_coords = [
        (origin_info["lat"], origin_info["lon"]),
        (dest_info["lat"], dest_info["lon"]),
    ]
    route_timeout = min(10.0, max(3.0, deadline - time.monotonic()))
    route = (
        fetch_enhanced_road_route(route_coords, timeout=route_timeout, max_attempts=1)
        if enhanced
        else fetch_osrm_road_route(route_coords, timeout=route_timeout, max_attempts=1)
    )
    one_way_km = float(route.get("distance_km") or 0.0)
    if one_way_km <= 0:
        return jsonify({"error": "Could not calculate driving route."}), 502

    round_trip = bool(body.get("round_trip"))
    try:
        buf_pct = float(body.get("buffer_pct") if body.get("buffer_pct") not in (None, "") else 15.0)
        if not math.isfinite(buf_pct) or buf_pct < 0 or buf_pct > 60:
            raise ValueError("buffer_pct must be between 0 and 60.")
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400
    plan = compute_trip_plan(
        distance_km=one_way_km,
        round_trip=round_trip,
        current_fuel_l=(an.get("fuel_remaining_l_est") if is_bluelink else None),
        tank_capacity_l=_active_vehicle_tank_l(dash),
        real_avg_kml=st.get("weighted_avg_kml"),
        last_price_l=st.get("last_fuel_price"),
        buffer_pct=buf_pct,
    )

    # Sample up to 12 points along the road polyline for Overpass station lookup
    pts = route.get("points") or []
    stations = []
    if pts and (deadline - time.monotonic()) >= 8.0:
        step = max(1, len(pts) // 12)
        sampled = [(float(p[0]), float(p[1])) for p in pts[::step]][:12]
        if (float(pts[-1][0]), float(pts[-1][1])) not in sampled:
            sampled.append((float(pts[-1][0]), float(pts[-1][1])))
        try:
            rem_t = max(4.0, min(12.0, deadline - time.monotonic()))
            stations = fetch_stations_on_route(sampled, buffer_km=3.0, timeout=rem_t, max_attempts=1, resilient=resilient)[:12]
        except Exception:
            stations = []

    eta_min = float(route.get("duration_min") or 0.0)
    return jsonify({
        "ok": True,
        "origin": origin_info,
        "destination": dest_info,
        "distance_km": round(one_way_km, 1),
        "eta_min": round(eta_min),
        "round_trip": round_trip,
        "route_source": route.get("source") or "osrm",
        "plan": plan,
        "stations": stations,
        "points_count": len(pts),
        "google_maps_url": (
            f"https://www.google.com/maps/dir/?api=1"
            f"&origin={origin_info['lat']},{origin_info['lon']}"
            f"&destination={dest_info['lat']},{dest_info['lon']}"
        ),
    })


# -------------------- Exports & Verified Full ZIP Backup/Restore --------------------
@app.get("/api/export/csv/<kind>")
def api_export_csv(kind: str):
    if kind == "costs":
        raw_vid = (request.args.get("vehicle_id") or "").strip()
        vid = int(raw_vid) if (raw_vid.isascii() and raw_vid.isdigit()) else None
        return Response(fuelio.export_costs_csv(vehicle_id=vid), mimetype="text/csv; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="venue_costs.csv"'})
    if kind not in ("snapshots", "journeys", "refuels"):
        return jsonify({"error": "Invalid export kind."}), 400
    vid = None
    if kind == "refuels":
        raw_vid = (request.args.get("vehicle_id") or "").strip()
        if not raw_vid.isascii() or not raw_vid.isdigit() or len(raw_vid) > 18:
            return jsonify(error="Select a vehicle for export."), 400
        vid = int(raw_vid)
        with fuelio._connect() as conn:
            if not conn.execute("SELECT 1 FROM vehicles WHERE id=?", (vid,)).fetchone():
                return jsonify(error="Unknown vehicle."), 400
        if request.args.get("private") == "1":
            return Response(store.export_csv(kind, vehicle_id=vid, private=True),
                            mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=refuels-private.csv"})
    return Response(store.export_csv(kind, vehicle_id=vid), mimetype="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="venue_{kind}.csv"'})


@app.get("/api/export/json")
@app.get("/api/export/backup")
def api_export_backup():
    payload = db_mgr.export_full_backup_json()
    return Response(db_mgr.stream_backup(payload), mimetype="application/json", headers={
        "Content-Disposition": 'attachment; filename="venue_hx8_full_backup.json"',
        "Cache-Control": "private, no-store",
    })


@app.post("/api/backup/verified")
def verified_backup():
    configured = os.environ.get("VENUE_API_TOKEN", "").strip()
    if not configured or not hmac.compare_digest(configured, _extract_bearer_token()):
        return jsonify(error="Backup automation only"), 403
    store.set_runtime_meta("backup_verified_at", datetime.now(IST).isoformat(timespec="seconds"))
    return jsonify(ok=True)


@app.get("/api/export/blobs")
def api_export_blobs():
    """Export durable cloud file_blobs (base64 + SHA-256) for complete off-site backups."""
    try:
        limit = _int_arg("limit", 50, 1, 100)
        offset = _int_arg("offset", 0, 0, 100_000)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(db_mgr.list_file_blobs(limit=limit, offset=offset))


def _temporary_download(path, **options):
    try:
        response = send_file(path, **options)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    # Werkzeug closes the file wrapper before running response close callbacks.
    response.direct_passthrough = False
    response.call_on_close(lambda: path.unlink(missing_ok=True))
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.get("/api/export/db")
def api_export_db():
    if is_turso_enabled():
        return jsonify({
            "error": "Direct SQLite .db export is not available when running on Turso cloud storage. Use /api/export/json or the Turso CLI/dashboard instead."
        }), 501
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
    tmp_path = Path(tmp.name)
    tmp.close()
    try:
        online_sqlite_backup(TELEMETRY_DB_FILE, tmp_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    return _temporary_download(tmp_path, as_attachment=True, download_name="venue_hx8_telemetry.db")


@app.get("/api/backup/zip")
def api_backup_zip():
    if is_turso_enabled():
        return jsonify({
            "error": "SQLite ZIP backup is not available when running on Turso cloud storage. Use /api/export/json (automated weekly via GitHub Actions)."
        }), 501
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
    tmp_path = Path(tmp.name)
    tmp.close()
    try:
        db_mgr.build_full_zip_backup(tmp_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    return _temporary_download(tmp_path, as_attachment=True, download_name="venue_hx8_full_backup.zip")


@app.post("/api/backup/restore")
def api_backup_restore():
    if is_turso_enabled():
        return jsonify({
            "error": "Direct SQLite ZIP restore is disabled when running on Turso cloud storage to prevent fake no-op restores. Use Turso point-in-time recovery or scripts/migrate_to_turso.py."
        }), 501
    request.max_content_length = 512 * 1024**2
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"error": "Upload a .zip backup archive."}), 400
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
    tmp_path = Path(tmp.name)
    tmp.close()
    try:
        f.save(tmp_path)
        with poller._poll_lock:
            res = db_mgr.verify_and_restore_zip(tmp_path)
            poller.reset_runtime_state()
        logger.warning("AUDIT | backup_restored | safety=%s", res.get("safety_backup"))
        try:
            return jsonify({**res, "dashboard": _build_dashboard()})
        except Exception:
            return jsonify({**res, "reload": True})
    except Exception as exc:
        return jsonify(error="Restore rejected. Check the archive, version and file integrity."), 400
    finally:
        tmp_path.unlink(missing_ok=True)


def _is_fresh_driving_snapshot(latest: Dict[str, Any] | None) -> bool:
    if not latest:
        return False
    if latest.get("ignition1") != 1 or latest.get("driving_ready") is not True:
        return False
    vt = parse_dt(str(latest.get("vehicle_time") or ""))
    if vt is None:
        return False
    age_s = (datetime.now(IST) - vt).total_seconds()
    return -300.0 <= age_s <= 300.0


def _get_locate_status() -> Dict[str, Any]:
    flags = get_feature_flags(store.get_runtime_meta)
    st = store.locate_status(LOCATE_COOLDOWN_S, DAILY_LOCATE_BUDGET)
    latest = store.get_dashboard_payload(limit_snapshots=1, light=True).get("latest") or {}
    return {
        "enabled": bool(flags.get("live_gps_locate")),
        "fresh_driving": _is_fresh_driving_snapshot(latest),
        "battery_12v_safety": store.assess_12v_safety(),
        **st,
    }


@app.get("/api/location/status")
def api_location_status():
    return jsonify(_get_locate_status())


@app.post("/api/location/locate")
def api_location_locate():
    flags = get_feature_flags(store.get_runtime_meta)
    if not flags.get("live_gps_locate"):
        return jsonify({"error": "Live GPS Locate is disabled in Feature Flags."}), 403
    body = request.get_json(silent=True)
    allowed = {"confirmed", "override_stale_12v"}
    if not isinstance(body, dict) or set(body) - allowed:
        return jsonify({"error": "Specify confirmed: true to request a live GPS fix."}), 400
    if body.get("confirmed") is not True:
        return jsonify({"error": "Explicit confirmation is required for live GPS locate."}), 400
    ovr = body.get("override_stale_12v", False)
    if not isinstance(ovr, bool):
        return jsonify({"error": "'override_stale_12v' must be a JSON boolean (true or false)."}), 400

    ls_before = _get_locate_status()
    if ls_before["circuit_remaining_s"] > 0:
        return jsonify({
            "error": f"Live GPS locate paused after previous error ({ls_before['circuit_remaining_s']}s remaining).",
            "blocked_reason": "circuit_open",
            "locate_status": ls_before,
        }), 429

    # Exempt from parked 12V floor ONLY when a fresh (<=5m) driving reading confirms alternator charging.
    if not ls_before["fresh_driving"]:
        safety = ls_before["battery_12v_safety"]
        if safety["state"] == "low":
            return jsonify({
                "error": (
                    f"Locate blocked: 12V battery is at {safety['battery_12v_pct']}% "
                    f"(hard floor {MIN_WAKE_12V_PCT}% while parked)."
                ),
                "blocked_reason": "low_12v",
                "battery_12v_safety": safety,
                "locate_status": ls_before,
            }), 409
        if safety["state"] in ("missing", "stale") and not ovr:
            return jsonify({
                "error": f"Locate blocked: 12V reading is {'missing' if safety['state'] == 'missing' else f'stale (>{STALE_12V_MAX_HOURS}h)'}. Confirm override to locate anyway.",
                "blocked_reason": "stale_12v",
                "needs_stale_12v_override": True,
                "battery_12v_safety": safety,
                "locate_status": ls_before,
            }), 409

    if ls_before["remaining_24h"] <= 0:
        return jsonify({
            "error": f"Daily locate budget reached ({DAILY_LOCATE_BUDGET}/24h).",
            "blocked_reason": "daily_budget",
            "locate_status": ls_before,
        }), 429
    if ls_before["cooldown_remaining_s"] > 0:
        return jsonify({
            "error": f"Locate cooldown active ({ls_before['cooldown_remaining_s']}s left).",
            "cooldown_remaining_s": ls_before["cooldown_remaining_s"],
            "locate_status": ls_before,
        }), 429

    if not poller._poll_lock.acquire(blocking=False):
        return jsonify({"error": "A sync is already in progress. Try again in a few seconds.", "locate_status": ls_before}), 409

    attempt_id = uuid.uuid4().hex
    reserved = False
    try:
        reserved = store.reserve_locate(LOCATE_COOLDOWN_S, attempt_id, max_per_24h=DAILY_LOCATE_BUDGET)
        if not reserved:
            ls_now = _get_locate_status()
            return jsonify({
                "error": "Locate cooldown or daily budget active.",
                "blocked_reason": "daily_budget" if ls_now["remaining_24h"] <= 0 else "cooldown",
                "locate_status": ls_now,
            }), 429
        res = poller.client.probe_live_location()
        outcome = str(res.get("outcome") or "error")
        http_status = res.get("http_status")
        res_code = str(res.get("res_code") or "")
        tz_det = str(res.get("tz_detected") or "")
        store.finish_locate(attempt_id, outcome, http_status=http_status, res_code=res_code, tz_detected=tz_det)

        if outcome == "unsupported":
            store.set_locate_circuit(86400)
        elif outcome == "rate_limited":
            store.set_locate_circuit(1800)
        elif outcome in ("rejected", "timeout"):
            store.set_locate_circuit(900)

        raw_elapsed = res.get("elapsed_s")
        elapsed_s = (
            round(float(raw_elapsed), 1)
            if isinstance(raw_elapsed, (int, float)) and not isinstance(raw_elapsed, bool) and 0.0 <= raw_elapsed <= 600.0
            else None
        )
        if res.get("ok") and res.get("fix"):
            persisted = store.record_location_fix(res["fix"])
            fix_hhmm = str(res["fix"].get("location_time") or "")[11:16]
            dur_note = f", {elapsed_s:.1f}s" if elapsed_s is not None else ""
            store.record_event("gps_locate", "info", f"Live GPS locate ok (fix {fix_hhmm} IST, tz={tz_det}{dur_note}).")
            result_out = {
                "ok": True,
                "outcome": "ok",
                "http_status": http_status,
                "tz_detected": tz_det,
                "fix_time": res["fix"].get("location_time"),
                **({"elapsed_s": elapsed_s} if elapsed_s is not None else {}),
                **persisted,
            }
            return jsonify({"result": result_out, "locate_status": _get_locate_status(), "dashboard": _build_dashboard()}), 200

        raw_exc = str(res.get("exc_type") or "")
        exc_type = (
            raw_exc
            if raw_exc and len(raw_exc) <= 40 and raw_exc.isascii()
            and (raw_exc[0].isalpha() or raw_exc[0] == "_")
            and all(ch.isalnum() or ch == "_" for ch in raw_exc)
            else ""
        )
        detail = f"{outcome}: {exc_type}" if exc_type else outcome
        dur_note = f", {elapsed_s:.1f}s" if elapsed_s is not None else ""
        store.record_event("gps_locate", "warning", f"Live GPS locate failed ({detail}{dur_note}, HTTP {http_status or 'n/a'}).")
        code = 504 if outcome == "timeout" else (429 if outcome == "rate_limited" else 502)
        fail_result = {
            "ok": False,
            "outcome": outcome,
            "http_status": http_status,
            "res_code": res_code,
            "tz_detected": tz_det,
        }
        if exc_type:
            fail_result["exc_type"] = exc_type
        if elapsed_s is not None:
            fail_result["elapsed_s"] = elapsed_s
        return jsonify({
            "error": res.get("error") or "Live GPS locate failed.",
            "result": fail_result,
            "locate_status": _get_locate_status(),
            "dashboard": _build_dashboard(),
        }), code
    finally:
        poller._poll_lock.release()


@app.get("/api/remote/status")
def api_remote_status():
    return jsonify(_get_remote_status())


@app.post("/api/remote/command")
def api_remote_command():
    flags = get_feature_flags(store.get_runtime_meta)
    if not flags.get("bluelink_remote_controls"):
        return jsonify({"error": "Remote controls are disabled in Feature Flags."}), 403
    body = _json_dict()
    action = str(body.get("action") or "").strip().lower()
    from bluelink_client import VALID_REMOTE_ACTIONS
    if action not in VALID_REMOTE_ACTIONS:
        return jsonify({"error": "Unsupported remote action."}), 400
    if action in _REMOTE_CONFIRM_REQUIRED and body.get("confirmed") is not True:
        return jsonify({"error": "Explicit confirmation is required for this action."}), 400

    ac_mode = str(body.get("ac_mode") or "on").strip().lower()
    if ac_mode not in ("on", "off", "last"):
        return jsonify({"error": "ac_mode must be 'on', 'off', or 'last'."}), 400
    try:
        temp_c = float(body.get("temp_c") if body.get("temp_c") is not None else 25.0)
        if not math.isfinite(temp_c):
            raise ValueError("Invalid temp_c")
    except (TypeError, ValueError):
        return jsonify({"error": "temp_c must be a valid number."}), 400
    dur_raw = body.get("duration_min") if body.get("duration_min") is not None else 5
    if isinstance(dur_raw, bool) or not isinstance(dur_raw, int) or not (1 <= dur_raw <= 10):
        return jsonify({"error": "duration_min must be an integer between 1 and 10."}), 400
    duration_min = dur_raw
    defrost = bool(body.get("defrost"))
    rear_heat = bool(body.get("rear_heat"))
    pin_override = body.get("pin")
    if pin_override is not None and str(pin_override).strip() != "":
        p_s = str(pin_override).strip()
        if not (p_s.isascii() and p_s.isdigit() and 4 <= len(p_s) <= 6):
            return jsonify({"error": "Bluelink PIN must be 4 to 6 digits."}), 400
    else:
        p_s = None

    override_raw = body.get("override_stale_12v", False)
    if not isinstance(override_raw, bool):
        return jsonify({"error": "'override_stale_12v' must be a JSON boolean (true or false)."}), 400
    if action in _REMOTE_12V_FLOOR_ACTIONS:
        safety = store.assess_12v_safety()
        if safety["state"] == "low":
            return jsonify({
                "error": (
                    f"Remote start blocked: 12V battery is at {safety['battery_12v_pct']}% "
                    f"(hard floor {MIN_WAKE_12V_PCT}%). Lock and cached Refresh stay available."
                ),
                "blocked_reason": "low_12v",
                "battery_12v_safety": safety,
                "remote_status": _get_remote_status(),
            }), 409
        if safety["state"] in ("missing", "stale") and not override_raw:
            detail = (
                "missing"
                if safety["state"] == "missing"
                else f"stale (>{STALE_12V_MAX_HOURS}h old, last known {safety['battery_12v_pct']}%)"
            )
            return jsonify({
                "error": (
                    f"Remote start blocked: 12V reading is {detail}. "
                    "Confirm override to proceed, or use Lock / cached Refresh."
                ),
                "blocked_reason": "stale_12v",
                "needs_stale_12v_override": True,
                "battery_12v_safety": safety,
                "remote_status": _get_remote_status(),
            }), 409

    with _remote_lock:
        reserved_stamp = store.reserve_remote_cooldown(_REMOTE_COOLDOWN_S)
        if not reserved_stamp:
            status_now = _get_remote_status()
            rem = max(1, status_now["cooldown_remaining_s"])
            return jsonify({
                "error": f"Remote cooldown active ({rem}s left) to protect 12V battery and account.",
                "cooldown_remaining_s": rem,
            }), 429

    last_snap = store.get_dashboard_payload(limit_snapshots=1, light=True).get("latest") or {}
    try:
        res = poller.client.execute_remote_command(
            action,
            temp_c=temp_c,
            duration_min=duration_min,
            ac_mode=ac_mode,
            defrost=defrost,
            rear_heat=rear_heat,
            pin_override=p_s,
            last_known_temp_c=last_snap.get("hvac_temp_c"),
        )
        store.record_event("remote_control", "info", res.get("summary") or f"{action} sent.")
        return jsonify({**res, "remote_status": _get_remote_status()})
    except RemotePinRejectedError as exc:
        # Provider already ran — KEEP cooldown active to block PIN brute-forcing and 12V churn.
        store.record_event("remote_control", "warning", f"{action} rejected (PIN).")
        return jsonify({"error": str(exc), "remote_status": _get_remote_status()}), 400
    except ValueError as exc:
        # Release reservation ONLY on local pre-provider validation errors.
        store.release_remote_cooldown(reserved_stamp)
        store.record_event("remote_control", "warning", f"{action} rejected: {exc}")
        return jsonify({"error": str(exc), "remote_status": _get_remote_status()}), 400
    except TimeoutError as exc:
        store.record_event("remote_control", "warning", f"{action} outcome unknown (timeout).")
        return jsonify({"error": str(exc), "outcome": "unknown", "remote_status": _get_remote_status()}), 504
    except Exception as exc:
        raw_et = str(getattr(exc, "exc_type", "") or type(exc).__name__)
        et = (
            raw_et
            if raw_et and len(raw_et) <= 40 and raw_et.isascii()
            and (raw_et[0].isalpha() or raw_et[0] == "_")
            and all(ch.isalnum() or ch == "_" for ch in raw_et)
            else type(exc).__name__
        )
        raw_rc = str(getattr(exc, "res_code", "") or "")
        rc = raw_rc if (raw_rc.isascii() and raw_rc.isdigit() and 3 <= len(raw_rc) <= 6) else ""
        detail = f"{et}, resCode={rc}" if rc else et
        store.record_event("remote_control", "warning", f"{action} failed ({detail}).")
        msg = str(exc) if rc or et != type(exc).__name__ else "Hyundai Bluelink could not complete the command."
        return jsonify({"error": msg, "remote_status": _get_remote_status()}), 502


@app.get("/api/ai/insights")
def api_ai_insights():
    flags = get_feature_flags(store.get_runtime_meta)
    if not flags.get("ai_assistant"):
        return jsonify({"error": "AI Copilot is disabled in Feature Flags."}), 403
    vid_raw = request.args.get("vehicle_id") or ""
    vid = int(vid_raw) if (vid_raw.isascii() and vid_raw.isdigit()) else None
    period = request.args.get("period", "all")
    dash = _build_dashboard(limit=120, period=period, vehicle_id=vid, light=True)
    return jsonify({
        "ok": True,
        "configured": ai_configured(),
        "providers": provider_status(),
        "model": default_model_id(),
        "insights": compute_proactive_insights(dash),
    })


@app.get("/api/ai/models")
def api_ai_models():
    flags = get_feature_flags(store.get_runtime_meta)
    if not flags.get("ai_assistant"):
        return jsonify({"error": "AI Copilot is disabled in Feature Flags."}), 403
    return jsonify(list_available_models())


@app.post("/api/ai/chat")
def api_ai_chat():
    flags = get_feature_flags(store.get_runtime_meta)
    if not flags.get("ai_assistant"):
        return jsonify({"error": "AI Copilot is disabled in Feature Flags."}), 403
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "JSON body required."}), 400
    message = str(body.get("message") or "").strip()
    if not message or len(message) > 2000:
        return jsonify({"error": "Message must be between 1 and 2000 characters."}), 400
    try:
        preferred_model = sanitize_model_id(body.get("model"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    history = body.get("history") if isinstance(body.get("history"), list) else []
    if len(history) > 12:
        history = history[-12:]
    ui_context = body.get("ui_context") if isinstance(body.get("ui_context"), dict) else {}
    want_stream = bool(body.get("stream", True))

    rl_key = f"ai:{request.remote_addr or 'local'}"
    allowed, retry_s = check_ai_rate_limit(rl_key, max_calls=20, window_s=60)
    if not allowed:
        return jsonify({"error": f"Too many AI requests. Retry in {retry_s}s.", "retry_after_s": retry_s}), 429

    if not ai_configured():
        return jsonify({
            "error": "Set GEMINI_API_KEY, GROQ_API_KEY, or OPENROUTER_API_KEY on the server to enable AI Copilot.",
            "code": "unconfigured",
        }), 503

    vid_raw = str(ui_context.get("vehicle_id") or "")
    vid = int(vid_raw) if (vid_raw.isascii() and vid_raw.isdigit()) else None
    period = str(ui_context.get("active_period") or "all")
    dash = _build_dashboard(limit=150, period=period, vehicle_id=vid, light=True)

    if not want_stream:
        status, payload = run_chat_json(message, history, dash, ui_context, preferred_model=preferred_model or None)
        return jsonify(payload), status

    def _sse_gen():
        for ev_name, payload in stream_chat_events(message, history, dash, ui_context, preferred_model=preferred_model or None):
            yield f"event: {ev_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

    return Response(
        stream_with_context(_sse_gen()),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-store",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


if __name__ == "__main__":
    start_background_services()
    app.run(host=HOST, port=PORT, debug=DEBUG, threaded=True)
