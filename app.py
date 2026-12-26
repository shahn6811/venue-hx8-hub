from __future__ import annotations

from datetime import timedelta
import gzip
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from typing import Any
from urllib.parse import urlparse
import uuid

from flask import Flask, Response, after_this_request, jsonify, redirect, render_template, request, send_file, send_from_directory, session
from werkzeug.utils import secure_filename

from bluelink_client import BluelinkClient
from config import (
    APP_NAME,
    APP_VERSION,
    DEBUG,
    FUELIO_SEED_CSV,
    HOST,
    LOGS_DIR,
    PORT,
    TELEMETRY_DB_FILE,
    TELEMETRY_LOG_FILE,
)
from db_manager import DatabaseManager, online_sqlite_backup
from external_apis import fetch_nearby_stations, fetch_osrm_road_route, fetch_stations_on_route, fetch_weather
from fuelio_store import FuelioStore
from logger_setup import setup_logger
from notifier import CarAlertEvaluator, is_configured as notifier_configured, send_notification
from poller import AdaptivePoller
from smart_analytics import compute_smart_insights
from telemetry_store import TelemetryStore
from vault_store import CarSuperAppStore

logger = setup_logger(LOGS_DIR)
STARTED_AT = time.time()

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024  # 25 MB for PDFs / receipt photos / backups
_passcode_cfg = os.environ.get("VENUE_PASSCODE", "").strip()
app.secret_key = (
    os.environ.get("FLASK_SECRET_KEY", "").strip()
    or hashlib.sha256(f"venue-hx8-session:{_passcode_cfg or 'local'}".encode("utf-8")).hexdigest()
)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
)

# Initialize stores & run startup integrity + versioned migrations (with pre-migration backup!)
store = TelemetryStore(TELEMETRY_DB_FILE, TELEMETRY_LOG_FILE)
fuelio = FuelioStore(TELEMETRY_DB_FILE, seed_csv_path=FUELIO_SEED_CSV)
db_mgr = DatabaseManager(TELEMETRY_DB_FILE)
vault = CarSuperAppStore(db_mgr)
client = BluelinkClient()
poller = AdaptivePoller(client, store)
alert_evaluator = CarAlertEvaluator(
    get_meta=lambda k, d=None: store.get_runtime_meta(k, d),
    set_meta=lambda k, v: store.set_runtime_meta(k, v),
)


def _evaluate_proactive_alerts() -> None:
    if not notifier_configured():
        return
    dash = _build_dashboard(limit=30)
    s = dash.get("settings") or {}
    alert_evaluator.evaluate(
        latest=dash.get("latest"),
        smart=dash.get("smart"),
        draft_refuels=(dash.get("fuelio") or {}).get("draft_refuels") or [],
        reminders=(dash.get("fuelio") or {}).get("reminders") or [],
        low_12v_pct=int(s.get("low_12v_alert_pct") or 75),
        quiet_hours=bool(s.get("notify_quiet_hours", True)),
    )


poller.set_alert_callback(_evaluate_proactive_alerts)

ALLOWED_UPLOAD_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".pdf", ".heic"}
API_TOKEN = os.environ.get("VENUE_API_TOKEN", "").strip()
_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_PUBLIC_API_PATHS = {"/api/health", "/api/auth/login"}
_MOBILE_TOKEN_TTL_S = 90 * 24 * 3600
_PASSCODE_MAX_IP_FAILS = 8
_PASSCODE_IP_LOCKOUT_S = 15 * 60
_PASSCODE_MAX_GLOBAL_FAILS = 20
_PASSCODE_GLOBAL_LOCKOUT_S = 10 * 60
_ADMIN_API_PATHS = {"/api/backup/restore", "/api/trash/purge", "/api/export/db", "/api/backup/zip"}
_MAGIC_SIGNATURES = {
    ".png": (b"\x89PNG\r\n\x1a\n", "image/png"),
    ".jpg": (b"\xff\xd8\xff", "image/jpeg"),
    ".jpeg": (b"\xff\xd8\xff", "image/jpeg"),
    ".gif": (b"GIF8", "image/gif"),
    ".pdf": (b"%PDF-", "application/pdf"),
}


def start_background_services() -> None:
    db_mgr.maybe_daily_backup(keep_days=30)
    db_mgr.maybe_weekly_zip_backup(keep_weeks=12)
    if (
        not os.environ.get("VERCEL")
        and os.environ.get("VENUE_DISABLE_POLLER") != "1"
        and (not DEBUG or os.environ.get("WERKZEUG_RUN_MAIN") == "true")
    ):
        poller.start()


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


def _serve_safe_file(directory: Path, filename: str) -> Response:
    safe_name = Path(filename).name
    ext = Path(safe_name).suffix.lower()
    resp = send_from_directory(directory, safe_name, as_attachment=(ext in (".pdf", ".heic")))
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Content-Security-Policy"] = "default-src 'none'; img-src 'self'; sandbox"
    return resp


def _get_client_ip() -> str:
    fwd = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    return fwd or (request.remote_addr or "unknown")


def _mobile_token_key(passcode: str) -> bytes:
    secret = str(app.secret_key or "")
    return hashlib.sha256(f"venue-mobile-v1:{secret}:{passcode}".encode("utf-8")).digest()


def _issue_mobile_token(passcode: str, ttl_s: int = _MOBILE_TOKEN_TTL_S) -> str:
    exp = int(time.time()) + ttl_s
    sig = hmac.new(_mobile_token_key(passcode), f"vm1.{exp}".encode("utf-8"), hashlib.sha256).hexdigest()
    return f"vm1.{exp}.{sig}"


def _verify_mobile_token(provided: str) -> bool:
    passcode = os.environ.get("VENUE_PASSCODE", "").strip()
    if not passcode or not provided.startswith("vm1."):
        return False
    parts = provided.split(".")
    if len(parts) != 3:
        return False
    _, exp_s, sig = parts
    try:
        exp = int(exp_s)
    except ValueError:
        return False
    if exp <= int(time.time()):
        return False
    expected = hmac.new(_mobile_token_key(passcode), f"vm1.{exp}".encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def _check_passcode_lockout(ip: str) -> int:
    now = time.time()
    meta = store.get_runtime_meta("auth_rate_limits", {})
    if not isinstance(meta, dict):
        return 0
    g_lock = float(meta.get("global_locked_until") or 0)
    if g_lock > now:
        return int(g_lock - now) + 1
    ips = meta.get("ips")
    if isinstance(ips, dict):
        entry = ips.get(ip)
        if isinstance(entry, dict):
            ip_lock = float(entry.get("locked_until") or 0)
            if ip_lock > now:
                return int(ip_lock - now) + 1
    return 0


def _record_passcode_failure(ip: str) -> int:
    now = time.time()
    meta = store.get_runtime_meta("auth_rate_limits", {})
    if not isinstance(meta, dict):
        meta = {}
    ips = meta.get("ips")
    if not isinstance(ips, dict):
        ips = {}
    # Prune expired entries to keep runtime_meta tiny
    ips = {
        k: v for k, v in ips.items()
        if isinstance(v, dict) and (float(v.get("locked_until") or 0) > now or (now - float(v.get("last_fail") or 0)) < 3600)
    }
    entry = ips.get(ip) if isinstance(ips.get(ip), dict) else {"fails": 0, "locked_until": 0}
    fails = int(entry.get("fails") or 0) + 1
    ip_lock = 0.0
    if fails >= _PASSCODE_MAX_IP_FAILS:
        ip_lock = now + _PASSCODE_IP_LOCKOUT_S
        fails = 0
    ips[ip] = {"fails": fails, "locked_until": ip_lock, "last_fail": now}
    if len(ips) > 100:
        oldest = sorted(ips.items(), key=lambda kv: float(kv[1].get("last_fail") or 0))[: len(ips) - 100]
        for k, _ in oldest:
            ips.pop(k, None)

    g_fails = int(meta.get("global_fails") or 0) + 1
    g_lock = float(meta.get("global_locked_until") or 0)
    if g_fails >= _PASSCODE_MAX_GLOBAL_FAILS:
        g_lock = now + _PASSCODE_GLOBAL_LOCKOUT_S
        g_fails = 0
    store.set_runtime_meta(
        "auth_rate_limits",
        {"ips": ips, "global_fails": g_fails, "global_locked_until": g_lock},
    )
    retry = max(ip_lock, g_lock) - now
    return int(retry) + 1 if retry > 0 else 0


def _clear_passcode_failures(ip: str) -> None:
    meta = store.get_runtime_meta("auth_rate_limits", {})
    if not isinstance(meta, dict):
        return
    ips = meta.get("ips") if isinstance(meta.get("ips"), dict) else {}
    if ip in ips or int(meta.get("global_fails") or 0) > 0:
        ips.pop(ip, None)
        store.set_runtime_meta("auth_rate_limits", {"ips": ips, "global_fails": 0, "global_locked_until": 0})


def _has_valid_api_token() -> bool:
    auth = request.headers.get("Authorization", "")
    provided = auth[7:].strip() if auth.startswith("Bearer ") else request.headers.get("X-Venue-Token", "").strip()
    if not provided:
        return False
    token = os.environ.get("VENUE_API_TOKEN", API_TOKEN).strip()
    if token and hmac.compare_digest(provided, token):
        return True
    return _verify_mobile_token(provided)


@app.before_request
def _security_guard():
    path = request.path
    if path.startswith("/static/") or path in ("/login", "/manifest.webmanifest", "/sw.js", "/api/health", "/api/auth/login"):
        return None

    passcode = os.environ.get("VENUE_PASSCODE", "").strip()
    if passcode:
        authed = bool(session.get("venue_auth")) or (path.startswith("/api/") and _has_valid_api_token())
        if not authed:
            if path.startswith("/api/"):
                return jsonify({"error": "Authentication required."}), 401
            return redirect("/login")

    if not path.startswith("/api/"):
        return None

    token = os.environ.get("VENUE_API_TOKEN", API_TOKEN).strip()
    if token and not session.get("venue_auth"):
        if not _has_valid_api_token():
            return jsonify({"error": "Unauthorized — provide valid Bearer token."}), 401
    elif not token and not passcode and not _is_loopback(request.remote_addr or "") and path in _ADMIN_API_PATHS:
        return jsonify({"error": "Set VENUE_API_TOKEN before invoking admin/backup endpoints from non-loopback clients."}), 403

    if request.method in _UNSAFE_METHODS:
        sfs = (request.headers.get("Sec-Fetch-Site") or "").lower()
        if sfs == "cross-site":
            return jsonify({"error": "Cross-site request blocked."}), 403
        origin = request.headers.get("Origin")
        if origin:
            origin_host = urlparse(origin).netloc.lower()
            allowed_hosts = {request.host.lower()}
            fwd_host = (request.headers.get("X-Forwarded-Host") or "").split(",")[0].strip().lower()
            if fwd_host:
                allowed_hosts.add(fwd_host)
            if origin_host and origin_host not in allowed_hosts:
                return jsonify({"error": "Origin mismatch blocked."}), 403
    return None


# -------------------- Performance: Gzip & Cache Headers --------------------
@app.after_request
def _optimize_response(resp: Response) -> Response:
    # Security & PWA hygiene headers
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")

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
    logger.exception("Unhandled error on %s %s: %s", request.method, request.path, type(exc).__name__)
    return jsonify({"error": f"Internal server error ({type(exc).__name__}). Check data/logs/app.log."}), 500


def _build_dashboard(limit: int = 300, period: str = "all", vehicle_id: int | None = None):
    # Read active vehicle tank capacity with a single lightweight query before computing payloads.
    with store._connect() as _vc:
        if vehicle_id is not None:
            _vrow = _vc.execute("SELECT tank_capacity_l FROM vehicles WHERE id = ?", (vehicle_id,)).fetchone()
        else:
            _vrow = _vc.execute("SELECT tank_capacity_l FROM vehicles ORDER BY id ASC LIMIT 1").fetchone()
    tank_override = float(_vrow["tank_capacity_l"]) if (_vrow and _vrow["tank_capacity_l"]) else None

    payload = store.get_dashboard_payload(
        limit_snapshots=limit,
        include_raw=False,
        tank_capacity_override=tank_override,
    )
    live_status = poller.get_status()
    payload["poller"].update(live_status)
    latest_odo = payload["latest"].get("odometer_km") if payload.get("latest") else None
    fuelio_data = fuelio.get_fuelio_payload(period=period, vehicle_id=vehicle_id, latest_odo_km=latest_odo)
    payload["active_vehicle_id"] = vehicle_id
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
    payload["app_meta"] = {
        "name": APP_NAME,
        "version": APP_VERSION,
        "schema_version": db_mgr.schema_version,
        "notifier_configured": bool(notifier_configured()),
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
        reimburse_rate_per_km=float(s.get("reimburse_rate_per_km") or 12.0),
    )
    return payload


# -------------------- PWA Root-Scope Routes --------------------
@app.get("/manifest.webmanifest")
def manifest():
    return send_from_directory(app.static_folder, "manifest.webmanifest", mimetype="application/manifest+json")


@app.get("/sw.js")
def service_worker():
    resp = send_from_directory(app.static_folder, "sw.js", mimetype="application/javascript")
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
    error = ""
    status = 200
    if request.method == "POST":
        ip = _get_client_ip()
        retry = _check_passcode_lockout(ip)
        if retry > 0:
            error = f"Too many attempts. Try again in {max(1, retry // 60)} min."
            status = 429
        else:
            supplied = (request.form.get("passcode") or "").strip()
            if supplied and hmac.compare_digest(supplied, passcode):
                _clear_passcode_failures(ip)
                session.permanent = True
                session["venue_auth"] = True
                return redirect("/")
            time.sleep(0.35)
            retry = _record_passcode_failure(ip)
            error = f"Too many attempts. Try again in {max(1, retry // 60)} min." if retry > 0 else "Incorrect passcode."
            status = 429 if retry > 0 else 401
    return render_template("login.html", app_version=APP_VERSION, error=error), status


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
        return jsonify({
            "ok": False,
            "error": f"Too many incorrect attempts. Try again in {max(1, retry // 60)} min.",
            "retry_after_s": retry,
        }), 429
    body = request.get_json(silent=True) or {}
    supplied = str(body.get("passcode") if "passcode" in body else (request.form.get("passcode") or "")).strip()
    if supplied and hmac.compare_digest(supplied, passcode):
        _clear_passcode_failures(ip)
        token = _issue_mobile_token(passcode)
        session.permanent = True
        session["venue_auth"] = True
        return jsonify({
            "ok": True,
            "auth_required": True,
            "token": token,
            "expires_in_s": _MOBILE_TOKEN_TTL_S,
        })
    time.sleep(0.35)
    retry = _record_passcode_failure(ip)
    if retry > 0:
        return jsonify({
            "ok": False,
            "error": f"Too many incorrect attempts. Try again in {max(1, retry // 60)} min.",
            "retry_after_s": retry,
        }), 429
    return jsonify({"ok": False, "error": "Incorrect passcode."}), 401


@app.route("/logout", methods=["GET", "POST"])
def logout_page():
    session.clear()
    return redirect("/login" if os.environ.get("VENUE_PASSCODE", "").strip() else "/")


@app.get("/")
def index():
    return render_template("index.html", app_version=APP_VERSION)


@app.get("/phone-gps")
def phone_gps_page():
    return render_template("phone_gps.html")


# -------------------- Health & Fast Modular Read APIs --------------------
@app.get("/api/health")
def api_health():
    ps = poller.get_status()
    passcode = os.environ.get("VENUE_PASSCODE", "").strip()
    if passcode and not session.get("venue_auth") and not _has_valid_api_token():
        return jsonify({
            "ok": db_mgr.integrity_status == "ok",
            "app": APP_NAME,
            "version": APP_VERSION,
            "uptime_s": round(time.time() - STARTED_AT, 1),
            "auth_required": True,
            "passcode_enabled": True,
        })
    from db_manager import is_turso_enabled
    return jsonify({
        "ok": db_mgr.integrity_status == "ok",
        "app": APP_NAME,
        "version": APP_VERSION,
        "storage": "turso" if is_turso_enabled() else "sqlite",
        "uptime_s": round(time.time() - STARTED_AT, 1),
        "notifier_configured": bool(notifier_configured()),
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
    payload = store.get_dashboard_payload(limit_snapshots=12, include_raw=False)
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
    limit = 0 if limit_raw == "all" else max(50, min(5000, int(limit_raw) if limit_raw.isdigit() else 300))
    period = request.args.get("period", "all")
    vid_raw = request.args.get("vehicle_id")
    vid = int(vid_raw) if (vid_raw and vid_raw.isdigit()) else None
    return jsonify(_build_dashboard(limit=limit, period=period, vehicle_id=vid))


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
    vid_raw = request.args.get("vehicle_id")
    vid = int(vid_raw) if (vid_raw and vid_raw.isdigit()) else None

    base = store.get_dashboard_payload(limit_snapshots=1, include_raw=False)
    f = fuelio.get_fuelio_payload(vehicle_id=vid, latest_odo_km=base["latest"]["odometer_km"] if base["latest"] else None)
    docs = vault.list_documents(vehicle_id=vid)
    tyres = vault.list_tyre_logs(vehicle_id=vid)
    return jsonify(vault.build_timeline(
        trips=f["trips"], refuels=f["refuels"], costs=f["costs"],
        events=base["events"], documents=docs, tyre_logs=tyres,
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
    body = request.get_json(silent=True) or {}
    if body.get("lat") is None or body.get("lon") is None:
        return jsonify({"error": "lat and lon are required."}), 400
    try:
        lat, lon = _validate_lat_lon(body["lat"], body["lon"])
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(vault.reverse_geocode(lat, lon))


@app.post("/api/poll")
def api_poll():
    body = request.get_json(silent=True) or {}
    force = bool(body.get("force", False))
    refresh_maint = bool(body.get("refresh_maintenance", False))
    result = poller.poll_once(force=force, refresh_maintenance=refresh_maint)
    code = 200 if result.get("ok") else (429 if result.get("cooldown_remaining_s") else 502)
    return jsonify({"result": result, "dashboard": _build_dashboard()}), code


# -------------------- Trips, Route Playback & Comparison --------------------
@app.get("/api/journeys/<int:journey_id>")
def api_journey_detail(journey_id: int):
    source = request.args.get("source", "bluelink")
    detail = fuelio.get_external_trip(journey_id) if source != "bluelink" else store.get_journey_detail(journey_id)
    if not detail:
        return jsonify({"error": "Journey not found."}), 404
    detail["source"] = source
    return jsonify(detail)


@app.get("/api/trips/compare")
def api_trips_compare():
    a_spec = request.args.get("a", "")
    b_spec = request.args.get("b", "")
    def load_one(spec: str):
        if ":" not in spec:
            return None
        src, rid = spec.split(":", 1)
        if not rid.isdigit():
            return None
        d = fuelio.get_external_trip(int(rid)) if src != "bluelink" else store.get_journey_detail(int(rid))
        if d:
            d["source"] = src
        return d
    da, db = load_one(a_spec), load_one(b_spec)
    if not da or not db:
        return jsonify({"error": "Select two valid trips (format source:id)."}), 400
    return jsonify({"a": da, "b": db})


@app.patch("/api/journeys/<int:journey_id>")
def api_journey_update(journey_id: int):
    body = request.get_json(silent=True) or {}
    source = body.get("source", "bluelink")
    if source != "bluelink":
        try:
            updated = fuelio.save_external_trip(body, trip_id=journey_id)
            return jsonify({"trip": updated, "dashboard": _build_dashboard()})
        except LookupError as exc:
            return jsonify({"error": str(exc)}), 404
        except (ValueError, TypeError) as exc:
            return jsonify({"error": str(exc)}), 400
    updated = store.update_journey_meta(journey_id, body.get("label"), body.get("notes"))
    if not updated:
        return jsonify({"error": "Journey not found."}), 404
    return jsonify(updated)


@app.post("/api/trips")
def api_trip_create():
    body = request.get_json(silent=True) or {}
    try:
        row = fuelio.save_external_trip(body)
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
    count = store.rebuild_journeys()
    return jsonify({"ok": True, "journey_count": count, "dashboard": _build_dashboard()})


@app.get("/api/journeys/<int:journey_id>/export.gpx")
def api_journey_gpx(journey_id: int):
    gpx = store.export_journey_gpx(journey_id)
    if not gpx:
        return jsonify({"error": "Journey not found."}), 404
    return Response(gpx, mimetype="application/gpx+xml", headers={"Content-Disposition": f'attachment; filename="venue_journey_{journey_id}.gpx"'})


@app.get("/api/journeys/<int:journey_id>/export.json")
def api_journey_json(journey_id: int):
    source = request.args.get("source", "bluelink")
    detail = fuelio.get_external_trip(journey_id) if source != "bluelink" else store.get_journey_detail(journey_id)
    if not detail:
        return jsonify({"error": "Journey not found."}), 404
    return Response(json.dumps(detail, indent=2), mimetype="application/json", headers={"Content-Disposition": f'attachment; filename="venue_trip_{journey_id}.json"'})


@app.get("/api/journeys/<int:journey_id>/route")
def api_journey_road_route(journey_id: int):
    source = request.args.get("source", "bluelink")
    detail = fuelio.get_external_trip(journey_id) if source != "bluelink" else store.get_journey_detail(journey_id)
    if not detail:
        return jsonify({"error": "Journey not found."}), 404
    pts = [(p["lat"], p["lon"]) for p in (detail.get("points") or []) if p.get("lat") is not None and p.get("lon") is not None]
    if len(pts) < 2:
        return jsonify({"points": [[p[0], p[1]] for p in pts], "estimated": False})
    try:
        return jsonify(fetch_osrm_road_route(pts))
    except Exception as exc:
        return jsonify({"points": [[p[0], p[1]] for p in pts], "estimated": False, "error": str(exc)})


# -------------------- Live Phone GPS & OBD-II Ingestion --------------------
@app.post("/api/location/push")
def api_location_push():
    body = request.get_json(silent=True) or {}
    if body.get("lat") is None or body.get("lon") is None:
        return jsonify({"error": "lat and lon are required."}), 400
    try:
        lat, lon = _validate_lat_lon(body["lat"], body["lon"])
        res = store.record_external_gps_point(
            lat=lat, lon=lon,
            alt_m=float(body["alt_m"]) if body.get("alt_m") not in (None, "") else None,
            speed_kmh=float(body["speed_kmh"]) if body.get("speed_kmh") not in (None, "") else None,
            heading_deg=float(body["heading_deg"]) if body.get("heading_deg") not in (None, "") else None,
            timestamp=body.get("timestamp"),
        )
        return jsonify(res), 201
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/api/obd/push")
def api_obd_push():
    body = request.get_json(silent=True) or {}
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
        body = request.get_json(silent=True) or {}
    row = fuelio.save_refuel_full(body, refuel_id=refuel_id)
    if file_obj and file_obj.filename:
        orig = secure_filename(file_obj.filename)
        ext = Path(orig).suffix.lower() or ".jpg"
        if ext not in ALLOWED_UPLOAD_EXT:
            raise ValueError(f"Receipt file type {ext} not allowed.")
        safe_mime = _validate_upload_bytes(ext, file_obj.stream)
        stored = f"{uuid.uuid4().hex}{ext}"
        db_mgr.uploads_dir.mkdir(parents=True, exist_ok=True)
        file_obj.save(db_mgr.uploads_dir / stored)
        fuelio.add_attachment("refuel", int(row["id"]), stored, orig, safe_mime)
    return row


@app.post("/api/refuels")
def api_refuel_create():
    try:
        row = _save_refuel_payload(refuel_id=None)
        return jsonify({"refuel": row, "dashboard": _build_dashboard()}), 201
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.patch("/api/refuels/<int:refuel_id>")
def api_refuel_update(refuel_id: int):
    try:
        row = _save_refuel_payload(refuel_id=refuel_id)
        return jsonify({"refuel": row, "dashboard": _build_dashboard()})
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/api/refuels/<int:refuel_id>/confirm")
def api_refuel_confirm(refuel_id: int):
    try:
        row = _save_refuel_payload(refuel_id=refuel_id)
        return jsonify({"refuel": row, "dashboard": _build_dashboard()})
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/api/refuels/<int:refuel_id>/dismiss")
def api_refuel_dismiss(refuel_id: int):
    if not fuelio.dismiss_draft_refuel(refuel_id):
        return jsonify({"error": "Draft refuel not found."}), 404
    return jsonify({"ok": True, "dashboard": _build_dashboard()})


@app.delete("/api/refuels/<int:refuel_id>")
def api_refuel_delete(refuel_id: int):
    if not store.delete_refuel(refuel_id):
        return jsonify({"error": "Refuel not found."}), 404
    return jsonify({"ok": True, "dashboard": _build_dashboard()})


@app.post("/api/weather")
def api_weather_lookup():
    body = request.get_json(silent=True) or {}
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
    target_id_raw = request.form.get("target_id")
    if not target_id_raw or not str(target_id_raw).isdigit():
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
    db_mgr.uploads_dir.mkdir(parents=True, exist_ok=True)
    f.save(db_mgr.uploads_dir / stored)
    row = fuelio.add_attachment(target_type, target_id, stored, orig, safe_mime)
    return jsonify({"attachment": row, "dashboard": _build_dashboard()}), 201


@app.get("/api/uploads/<path:filename>")
def api_serve_upload(filename: str):
    return _serve_safe_file(db_mgr.uploads_dir, filename)


@app.delete("/api/attachments/<int:att_id>")
def api_delete_attachment(att_id: int):
    # Soft delete ONLY — physical file kept so Trash -> Restore brings it right back!
    if not fuelio.delete_attachment(att_id):
        return jsonify({"error": "Attachment not found."}), 404
    return jsonify({"ok": True, "dashboard": _build_dashboard()})


# -------------------- Digital Glovebox / Document Vault --------------------
@app.get("/api/documents")
def api_documents_list():
    return jsonify({"documents": vault.list_documents()})


@app.post("/api/documents")
def api_document_create():
    if request.content_type and "multipart/form-data" in request.content_type:
        data = dict(request.form)
        f = request.files.get("file")
        if f and f.filename:
            orig = secure_filename(f.filename)
            ext = Path(orig).suffix.lower() or ".pdf"
            if ext not in ALLOWED_UPLOAD_EXT:
                return jsonify({"error": f"File type {ext} not allowed."}), 400
            try:
                safe_mime = _validate_upload_bytes(ext, f.stream)
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
            stored = f"{uuid.uuid4().hex}{ext}"
            db_mgr.documents_dir.mkdir(parents=True, exist_ok=True)
            f.save(db_mgr.documents_dir / stored)
            data["filename"] = stored
            data["original_name"] = orig
            data["mime_type"] = safe_mime
    else:
        data = request.get_json(silent=True) or {}
    try:
        doc = vault.save_document(data)
        return jsonify({"document": doc, "dashboard": _build_dashboard()}), 201
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.get("/api/documents/file/<path:filename>")
def api_serve_document(filename: str):
    return _serve_safe_file(db_mgr.documents_dir, filename)


@app.delete("/api/documents/<int:doc_id>")
def api_document_delete(doc_id: int):
    if not vault.soft_delete_document(doc_id):
        return jsonify({"error": "Document not found."}), 404
    return jsonify({"ok": True, "dashboard": _build_dashboard()})


# -------------------- Tyre Pressure & Rotation Tracker --------------------
@app.get("/api/tyres")
def api_tyres_list():
    return jsonify({"tyre_logs": vault.list_tyre_logs()})


@app.post("/api/tyres")
def api_tyre_create():
    body = request.get_json(silent=True) or {}
    try:
        row = vault.save_tyre_log(body)
        return jsonify({"tyre_log": row, "dashboard": _build_dashboard()}), 201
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
    body = request.get_json(silent=True) or {}
    try:
        return jsonify({"cost": fuelio.save_cost(body), "dashboard": _build_dashboard()}), 201
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.patch("/api/costs/<int:cost_id>")
def api_cost_update(cost_id: int):
    body = request.get_json(silent=True) or {}
    try:
        return jsonify({"cost": fuelio.save_cost(body, cost_id=cost_id), "dashboard": _build_dashboard()})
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
    body = request.get_json(silent=True) or {}
    try:
        return jsonify({"category": fuelio.add_cost_category(str(body.get("name") or ""), str(body.get("color") or "#8b5cf6")), "dashboard": _build_dashboard()}), 201
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/api/reminders")
def api_reminder_create():
    body = request.get_json(silent=True) or {}
    try:
        return jsonify({"reminder": fuelio.save_reminder(body), "dashboard": _build_dashboard()}), 201
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.patch("/api/reminders/<int:reminder_id>")
def api_reminder_update(reminder_id: int):
    body = request.get_json(silent=True) or {}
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
    body = request.get_json(silent=True) or {}
    vid = int(body.get("vehicle_id") or 1)
    base = store.get_dashboard_payload(limit_snapshots=1, include_raw=False)
    odo = float(base["latest"]["odometer_km"]) if (base.get("latest") and base["latest"].get("odometer_km")) else 0.0
    added = fuelio.seed_default_reminders(vehicle_id=vid, current_odo_km=odo)
    return jsonify({"ok": True, "added": added, "dashboard": _build_dashboard()})


@app.post("/api/notifications/test")
def api_notifications_test():
    if not notifier_configured():
        return jsonify({"ok": False, "error": "Set NOTIFY_WEBHOOK_URL (ntfy/Discord) or TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID env vars first."}), 400
    res = send_notification("Venue HX8 Hub — Test Alert", "Proactive notifications are wired and working (0 extra car wakes).", priority="default")
    return jsonify(res), (200 if res["ok"] else 502)


@app.post("/api/stations")
def api_fav_station_create():
    body = request.get_json(silent=True) or {}
    try:
        return jsonify({"station": fuelio.save_fav_station(body), "dashboard": _build_dashboard()}), 201
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.delete("/api/stations/<int:station_id>")
def api_fav_station_delete(station_id: int):
    if not fuelio.delete_fav_station(station_id):
        return jsonify({"error": "Station not found."}), 404
    return jsonify({"ok": True, "dashboard": _build_dashboard()})


@app.post("/api/stations/nearby")
def api_stations_nearby():
    body = request.get_json(silent=True) or {}
    if body.get("lat") is None or body.get("lon") is None:
        return jsonify({"error": "lat and lon are required."}), 400
    try:
        lat, lon = _validate_lat_lon(body["lat"], body["lon"])
        radius_m = int(body.get("radius_m") or 8000)
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400
    try:
        return jsonify({"stations": fetch_nearby_stations(lat, lon, radius_m=radius_m)})
    except Exception as exc:
        return jsonify({"error": f"Station search failed: {exc}"}), 502


@app.post("/api/stations/on-route")
def api_stations_on_route():
    body = request.get_json(silent=True) or {}
    coords = body.get("coords") or []
    if not coords:
        return jsonify({"error": "Route coordinates are required."}), 400
    try:
        pts = [_validate_lat_lon(c[0], c[1]) for c in coords if len(c) >= 2]
        if not pts:
            return jsonify({"error": "No valid route coordinates provided."}), 400
        buffer_km = float(body.get("buffer_km") or 2.0)
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400
    try:
        return jsonify({"stations": fetch_stations_on_route(pts, buffer_km=buffer_km)})
    except Exception as exc:
        return jsonify({"error": f"On-route station search failed: {exc}"}), 502


@app.post("/api/geofences")
def api_geofence_create():
    body = request.get_json(silent=True) or {}
    try:
        return jsonify({"geofence": fuelio.save_geofence(body), "dashboard": _build_dashboard()}), 201
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.delete("/api/geofences/<int:gf_id>")
def api_geofence_delete(gf_id: int):
    if not fuelio.delete_geofence(gf_id):
        return jsonify({"error": "Geofence not found."}), 404
    return jsonify({"ok": True, "dashboard": _build_dashboard()})


@app.post("/api/vehicles")
def api_vehicle_create():
    body = request.get_json(silent=True) or {}
    try:
        return jsonify({"vehicle": fuelio.save_vehicle(body), "dashboard": _build_dashboard()}), 201
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.patch("/api/vehicles/<int:vehicle_id>")
def api_vehicle_update(vehicle_id: int):
    body = request.get_json(silent=True) or {}
    try:
        return jsonify({"vehicle": fuelio.save_vehicle(body, vehicle_id=vehicle_id), "dashboard": _build_dashboard()})
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


# -------------------- Soft-Delete Trash & Restore --------------------
@app.get("/api/trash")
def api_trash_list():
    return jsonify({"items": db_mgr.list_trash()})


@app.post("/api/trash/restore")
def api_trash_restore():
    body = request.get_json(silent=True) or {}
    try:
        ok = db_mgr.restore_item(str(body.get("table") or ""), int(body.get("id") or 0))
        if not ok:
            return jsonify({"error": "Item not found."}), 404
        return jsonify({"ok": True, "dashboard": _build_dashboard()})
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/api/trash/purge")
def api_trash_purge():
    body = request.get_json(silent=True) or {}
    try:
        ok = db_mgr.purge_trash_item(str(body.get("table") or ""), int(body.get("id") or 0))
        if not ok:
            return jsonify({"error": "Item not found in trash."}), 404
        return jsonify({"ok": True, "trash": db_mgr.list_trash()})
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


# -------------------- Fuelio Import / Maintenance / Raw / Settings --------------------
@app.post("/api/fuelio/import")
def api_fuelio_import():
    if "file" in request.files:
        text = request.files["file"].read().decode("utf-8", errors="replace")
    else:
        text = str((request.get_json(silent=True) or {}).get("csv_text") or "")
    if not text.strip():
        return jsonify({"error": "Empty Fuelio CSV."}), 400
    try:
        counts = fuelio.import_fuelio_csv(text)
        return jsonify({"ok": True, "counts": counts, "dashboard": _build_dashboard()})
    except Exception as exc:
        return jsonify({"error": f"Import failed: {exc}"}), 400


@app.patch("/api/maintenance")
def api_maintenance_update():
    body = request.get_json(silent=True) or {}
    item_name = str(body.get("item_name") or "").strip()
    if not item_name or body.get("last_service_km") is None:
        return jsonify({"error": "item_name and last_service_km are required."}), 400
    try:
        if not store.update_maintenance_baseline(item_name, float(body["last_service_km"])):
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
    body = request.get_json(silent=True) or {}
    try:
        settings = store.update_settings(body)
        poller.trigger_wake()
        return jsonify({"settings": settings, "dashboard": _build_dashboard()})
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


# -------------------- Exports & Verified Full ZIP Backup/Restore --------------------
@app.get("/api/export/csv/<kind>")
def api_export_csv(kind: str):
    if kind == "costs":
        return Response(fuelio.export_costs_csv(), mimetype="text/csv; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="venue_costs.csv"'})
    if kind not in ("snapshots", "journeys", "refuels"):
        return jsonify({"error": "Invalid export kind."}), 400
    return Response(store.export_csv(kind), mimetype="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="venue_{kind}.csv"'})


@app.get("/api/export/json")
def api_export_json():
    return Response(json.dumps(_build_dashboard(limit=0), indent=2), mimetype="application/json", headers={"Content-Disposition": 'attachment; filename="venue_hx8_full_backup.json"'})


@app.get("/api/export/db")
def api_export_db():
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
    tmp_path = Path(tmp.name)
    tmp.close()
    try:
        online_sqlite_backup(TELEMETRY_DB_FILE, tmp_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    @after_this_request
    def _cleanup(resp):
        tmp_path.unlink(missing_ok=True)
        return resp

    return send_file(tmp_path, as_attachment=True, download_name="venue_hx8_telemetry.db")


@app.get("/api/backup/zip")
def api_backup_zip():
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
    tmp_path = Path(tmp.name)
    tmp.close()
    try:
        db_mgr.build_full_zip_backup(tmp_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    @after_this_request
    def _cleanup(resp):
        tmp_path.unlink(missing_ok=True)
        return resp

    return send_file(tmp_path, as_attachment=True, download_name="venue_hx8_full_backup.zip")


@app.post("/api/backup/restore")
def api_backup_restore():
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
            store.rebuild_journeys()
            poller.reset_runtime_state()
        return jsonify({**res, "dashboard": _build_dashboard()})
    except Exception as exc:
        return jsonify({"error": f"Restore failed: {exc}"}), 400
    finally:
        tmp_path.unlink(missing_ok=True)


if __name__ == "__main__":
    start_background_services()
    app.run(host=HOST, port=PORT, debug=DEBUG, threaded=True)
