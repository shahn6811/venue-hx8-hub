"""
Venue HX8 AI Copilot — privacy-first Gemini assistant with server-side context,
deterministic proactive insights, tool/function calling, SSE streaming, and
non-streaming JSON fallback for mobile clients.

Zero new Python dependencies (uses pure stdlib urllib). Never auto-executes
database writes or remote/wake car commands.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Generator, List, Optional, Tuple

_GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
_GROQ_BASE = "https://api.groq.com/openai/v1"
_OPENROUTER_BASE = "https://openrouter.ai/api/v1"
_HTTP_UA = "VenueHX8Hub/1.0"
_DEFAULT_MODEL = "gemini-3.5-flash-lite"
_FALLBACK_MODELS = ("gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-flash-latest")
_GROQ_FALLBACK_MODELS = ("groq:llama-3.3-70b-versatile", "groq:openai/gpt-oss-120b")
_OPENROUTER_FALLBACK_MODELS = (
    "openrouter:meta-llama/llama-3.3-70b-instruct:free",
    "openrouter:google/gemma-3-27b-it:free",
)
_MAX_TOOL_ROUNDS = 4
_MAX_HISTORY_TURNS = 10
_MAX_MSG_CHARS = 2000

_DISCOVER_LOCK = threading.Lock()
_DISCOVER_CACHE: Dict[str, Any] = {"ts": 0.0, "models": []}
_GROQ_CACHE: Dict[str, Any] = {"ts": 0.0, "models": []}
_OR_CACHE: Dict[str, Any] = {"ts": 0.0, "models": []}
_DISCOVER_TTL_S = 3600.0
_EXCLUDED_MODEL_TOKENS = (
    "-tts", "-image", "-audio", "-live", "-embedding", "-omni",
    "-transcribe", "-vision", "aqa", "imagen", "veo", "learnlm",
)
_EXCLUDED_OPENAI_TOKENS = (
    "whisper", "-tts", "tts-", "guard", "orpheus", "safeguard",
    "playai", "embed", "-audio", "-image", "compound",
)

_RATE_LOCK = threading.Lock()
_RATE_BUCKETS: Dict[str, List[float]] = {}

_PHONE_RE = re.compile(r"(?:\+?91[\s-]?)?[6-9]\d{9}\b|\b\d{4}[\s-]\d{3}[\s-]\d{4}\b")
_PLATE_RE = re.compile(r"\b[A-Z]{2}[\s-]?\d{1,2}[\s-]?[A-Z]{1,3}[\s-]?\d{4}\b")
_SECRET_KEYS = {
    "vin", "vinid", "pin", "passcode", "password", "token", "accesstoken",
    "refreshtoken", "authorization", "cookie", "offline_scope", "deviceid",
    "policy_number", "ice_phone", "rsa_phone", "insurer_phone", "towing_phone",
    "fastag_key", "api_key", "secret", "email", "username",
}
_VALID_TABS = {
    "overview", "timeline", "fuel", "journeys", "costs", "smart",
    "stations", "vault", "health", "reports", "features", "guide",
}

_SYSTEM_INSTRUCTION = (
    "You are Venue HX8 Copilot, a concise, practical, privacy-first assistant for an Indian "
    "Hyundai Venue HX8 owner. Answer using the provided live vehicle context and tool results "
    "only — never invent numbers, dates, locations, or odometer readings.\n"
    "Rules:\n"
    "- Keep answers crisp, structured (short bullets / compact numbers), and tailored to India (₹, km, km/L, IST).\n"
    "- Always respect 12V battery safety: never suggest automatic/background Wake Car polling; note the 65% parked floor when relevant.\n"
    "- Never claim you locked/unlocked/started the car, woke the modem, or saved a DB record automatically.\n"
    "- When a user asks to log a fill-up, expense, reminder, parking note, or open a tab, call the matching draft/navigate tool "
    "so the UI shows a confirmation card for them to review.\n"
    "- If Privacy Mode is active or fields are masked, never attempt to guess or reveal masked data.\n"
    "- If data is missing or stale (>30m), say so briefly and cite the timestamp."
)

_TOOL_DECLARATIONS: List[Dict[str, Any]] = [
    {
        "name": "query_trips",
        "description": "Search and summarize recorded trips (Bluelink, Phone GPS, or Manual) without waking the car.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "limit": {"type": "INTEGER", "description": "Max trips to return (1-25). Default 10."},
                "source": {"type": "STRING", "description": "Filter by source: all, bluelink, fuelio, manual."},
                "min_km": {"type": "NUMBER", "description": "Minimum trip distance in km."},
                "search": {"type": "STRING", "description": "Optional text filter on title/notes/place."},
            },
        },
    },
    {
        "name": "query_fuel_logs",
        "description": "List confirmed fuel fill-ups with cycle mileage (km/L), grade, and ₹/L price trends.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "limit": {"type": "INTEGER", "description": "Max fill-ups to return (1-25). Default 10."},
                "fuel_type": {"type": "STRING", "description": "Optional grade filter, e.g. '95 E20', 'Petrol 95', 'Petrol 91'."},
                "station_query": {"type": "STRING", "description": "Optional station substring filter."},
            },
        },
    },
    {
        "name": "get_cost_summary",
        "description": "Return fuel spend, non-fuel expenses, income, TCO ₹/km, and monthly budget pace.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "period": {"type": "STRING", "description": "Optional period label (e.g. all, this_month, ytd)."},
            },
        },
    },
    {
        "name": "get_car_health",
        "description": "Return cached 12V battery forecast, doors/locks/windows/lamps/PM2.5, tyres, service items, and expiring docs.",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
    {
        "name": "plan_trip_range",
        "description": "Check whether current fuel covers a planned distance using real-world economy and estimate ₹ fuel cost.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "distance_km": {"type": "NUMBER", "description": "Planned round-trip or one-way distance in km (>0)."},
            },
            "required": ["distance_km"],
        },
    },
    {
        "name": "compare_trips",
        "description": "Compare two recent trips side-by-side by distance, duration, speed, cost, and economy.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "trip_a_id": {"type": "INTEGER", "description": "ID of first trip (omit for latest trip)."},
                "trip_b_id": {"type": "INTEGER", "description": "ID of second trip (omit for second-latest trip)."},
            },
        },
    },
    {
        "name": "draft_fuel_log",
        "description": "Prepare a pre-filled fuel log confirmation card for user review (NEVER auto-saves).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "cost_inr": {"type": "NUMBER"},
                "liters_actual": {"type": "NUMBER"},
                "price_per_l": {"type": "NUMBER"},
                "odometer_km": {"type": "NUMBER"},
                "station": {"type": "STRING"},
                "fuel_type": {"type": "STRING"},
                "full_tank": {"type": "BOOLEAN"},
            },
        },
    },
    {
        "name": "draft_expense",
        "description": "Prepare a non-fuel expense confirmation card for user review (NEVER auto-saves).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "category": {"type": "STRING", "description": "e.g. Tolls, Parking, Wash, Service, Maintenance, Insurance."},
                "amount_inr": {"type": "NUMBER"},
                "notes": {"type": "STRING"},
            },
            "required": ["amount_inr"],
        },
    },
    {
        "name": "draft_reminder",
        "description": "Prepare a service/PUC/custom reminder confirmation card for user review (NEVER auto-saves).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "title": {"type": "STRING"},
                "due_date": {"type": "STRING", "description": "YYYY-MM-DD optional."},
                "due_odo_km": {"type": "NUMBER"},
                "notes": {"type": "STRING"},
            },
            "required": ["title"],
        },
    },
    {
        "name": "draft_parking_note",
        "description": "Prepare a basement pillar / parking meter note confirmation card for user review.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "note": {"type": "STRING", "description": "e.g. 'B2 · Pillar 14'"},
                "timer_minutes": {"type": "INTEGER", "description": "Optional countdown timer minutes (0-720)."},
            },
            "required": ["note"],
        },
    },
    {
        "name": "navigate_to_tab",
        "description": "Offer a 1-tap button (or switch view) to open one of the app tabs.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "tab_id": {
                    "type": "STRING",
                    "description": "One of: overview, timeline, fuel, journeys, costs, smart, stations, vault, health, reports, features, guide.",
                },
                "label": {"type": "STRING", "description": "Short button label."},
            },
            "required": ["tab_id"],
        },
    },
]

_TOOL_LABELS = {
    "query_trips": "Querying trips…",
    "query_fuel_logs": "Checking fuel logs…",
    "get_cost_summary": "Calculating costs & budget…",
    "get_car_health": "Checking 12V & car health…",
    "plan_trip_range": "Estimating trip range…",
    "compare_trips": "Comparing trips…",
    "draft_fuel_log": "Preparing fuel log draft…",
    "draft_expense": "Preparing expense draft…",
    "draft_reminder": "Preparing reminder draft…",
    "draft_parking_note": "Preparing parking note…",
    "navigate_to_tab": "Preparing shortcut…",
}


def provider_status() -> Dict[str, bool]:
    """Boolean readiness flags for all supported zero-card AI providers."""
    return {
        "gemini": bool(os.environ.get("GEMINI_API_KEY", "").strip()),
        "groq": bool(os.environ.get("GROQ_API_KEY", "").strip()),
        "openrouter": bool(os.environ.get("OPENROUTER_API_KEY", "").strip()),
    }


def _provider_key(provider: str) -> str:
    env_map = {
        "gemini": "GEMINI_API_KEY",
        "groq": "GROQ_API_KEY",
        "openrouter": "OPENROUTER_API_KEY",
    }
    return os.environ.get(env_map.get(provider, ""), "").strip()


def _model_provider(model_id: str) -> str:
    if model_id.startswith("groq:"):
        return "groq"
    if model_id.startswith("openrouter:"):
        return "openrouter"
    return "gemini"


def _strip_provider_prefix(model_id: str) -> str:
    if model_id.startswith("groq:"):
        return model_id[5:]
    if model_id.startswith("openrouter:"):
        return model_id[11:]
    return model_id


def ai_configured() -> bool:
    return any(provider_status().values())


def default_model_id() -> str:
    """Return the first active model ID without making any network calls."""
    chain = _provider_model_chain()
    return chain[0] if chain else active_model_list()[0]


def sanitize_model_id(raw: Any) -> str:
    """Validate an optional user-selected model ID across Gemini, Groq, and OpenRouter (:free only)."""
    if raw is None:
        return ""
    s = str(raw).strip()
    if not s:
        return ""
    if s.startswith("groq:"):
        sub = s[5:].strip()
        if not re.fullmatch(r"[A-Za-z0-9._:/-]{3,80}", sub) or ".." in sub:
            raise ValueError("Invalid Groq model ID.")
        low = sub.lower()
        if any(tok in low for tok in _EXCLUDED_OPENAI_TOKENS):
            raise ValueError("Selected Groq model does not support text chat.")
        return f"groq:{sub}"
    if s.startswith("openrouter:"):
        sub = s[11:].strip()
        if not re.fullmatch(r"[A-Za-z0-9._:/-]{3,100}", sub) or ".." in sub:
            raise ValueError("Invalid OpenRouter model ID.")
        if not sub.endswith(":free"):
            raise ValueError("Only OpenRouter :free models are allowed.")
        low = sub.lower()
        if any(tok in low for tok in _EXCLUDED_OPENAI_TOKENS):
            raise ValueError("Selected OpenRouter model does not support text chat.")
        return f"openrouter:{sub}"
    s = s.split("/", 1)[-1] if s.startswith("models/") else s
    if not re.fullmatch(r"gemini-[A-Za-z0-9._-]{2,60}", s):
        raise ValueError("Invalid AI model ID.")
    low = s.lower()
    if any(tok in low for tok in _EXCLUDED_MODEL_TOKENS):
        raise ValueError("Selected model does not support text chat.")
    return s


def _pretty_model_label(model_id: str, display_name: str = "") -> str:
    prov = _model_provider(model_id)
    sub = _strip_provider_prefix(model_id)
    dn = str(display_name or "").strip()
    if dn and len(dn) <= 48:
        base = dn
    else:
        clean = sub.split("/", 1)[-1].removesuffix(":free")
        base = " ".join(part.capitalize() if not part.isdigit() else part for part in clean.replace("-", " ").split())
    if prov == "groq":
        return f"Groq · {base}" if not base.startswith("Groq") else base
    if prov == "openrouter":
        lbl = base if base.endswith("(free)") else f"{base} (free)"
        return f"OpenRouter · {lbl}" if not lbl.startswith("OpenRouter") else lbl
    return base


def active_model_list(preferred_model: Optional[str] = None) -> List[str]:
    """Gemini-only model fallback list (used by OCR and Gemini callers)."""
    out: List[str] = []
    if preferred_model:
        try:
            pref = sanitize_model_id(preferred_model)
            if pref and _model_provider(pref) == "gemini":
                out.append(pref)
        except ValueError:
            pass
    custom = os.environ.get("GEMINI_AI_MODEL", "").strip()
    if custom and re.fullmatch(r"[A-Za-z0-9._-]{3,64}", custom) and custom not in out:
        out.append(custom)
    for m in _FALLBACK_MODELS:
        if m not in out:
            out.append(m)
    return out


def _provider_model_chain(
    preferred_model: Optional[str] = None,
    *,
    force_all: bool = False,
) -> List[str]:
    """Build ordered fallback chain across all configured zero-card providers."""
    st = provider_status()
    out: List[str] = []
    if preferred_model:
        try:
            pref = sanitize_model_id(preferred_model)
            if pref and (force_all or st.get(_model_provider(pref))):
                out.append(pref)
        except ValueError:
            pass
    if st["gemini"] or force_all:
        for m in active_model_list():
            if m not in out:
                out.append(m)
    if st["groq"]:
        custom_g = os.environ.get("GROQ_AI_MODEL", "").strip()
        if custom_g:
            try:
                cg = sanitize_model_id(custom_g if custom_g.startswith("groq:") else f"groq:{custom_g}")
                if cg not in out:
                    out.append(cg)
            except ValueError:
                pass
        for m in _GROQ_FALLBACK_MODELS:
            if m not in out:
                out.append(m)
    if st["openrouter"]:
        custom_o = os.environ.get("OPENROUTER_AI_MODEL", "").strip()
        if custom_o:
            try:
                co = sanitize_model_id(custom_o if custom_o.startswith("openrouter:") else f"openrouter:{custom_o}")
                if co not in out:
                    out.append(co)
            except ValueError:
                pass
        for m in _OPENROUTER_FALLBACK_MODELS:
            if m not in out:
                out.append(m)
    return out


def check_ai_rate_limit(key: str, max_calls: int = 20, window_s: int = 60) -> Tuple[bool, int]:
    """Thread-safe sliding-window rate limit returning (allowed, retry_after_s)."""
    now = time.monotonic()
    with _RATE_LOCK:
        hits = [t for t in _RATE_BUCKETS.get(key, []) if now - t < window_s]
        if len(hits) >= max_calls:
            retry = max(1, int(window_s - (now - hits[0])) + 1)
            _RATE_BUCKETS[key] = hits
            return False, retry
        hits.append(now)
        _RATE_BUCKETS[key] = hits
        return True, 0


def reset_rate_limits() -> None:
    with _RATE_LOCK:
        _RATE_BUCKETS.clear()


def reset_model_cache() -> None:
    with _DISCOVER_LOCK:
        for cache in (_DISCOVER_CACHE, _GROQ_CACHE, _OR_CACHE):
            cache["ts"] = 0.0
            cache["models"] = []


def _model_rank(name: str) -> Tuple[int, int, int, int, int, int]:
    is_stable = 0 if ("preview" in name or "exp" in name) else 1
    is_element = 1 if any(el in name for el in ("helium", "hydrogen", "neon", "carbon", "argon")) else 0
    is_flash = 1 if "flash" in name else 0
    is_lite = 1 if "lite" in name else 0
    m = re.search(r"gemini-(\d+)(?:\.(\d+))?", name)
    major = int(m.group(1)) if m else (4 if is_element else 0)
    minor = int(m.group(2)) if (m and m.group(2)) else 0
    return (is_stable, 1 if (is_element or is_flash) else 0, major, is_element, minor, is_lite)


def discover_gemini_model_details(api_key: str, timeout_s: float = 10.0) -> List[Dict[str, str]]:
    """Query Google's ListModels endpoint once per hour for text-chat Gemini models."""
    key = (api_key or "").strip()
    if not key:
        return []
    now = time.monotonic()
    with _DISCOVER_LOCK:
        cached = _DISCOVER_CACHE.get("models") or []
        if cached and now - float(_DISCOVER_CACHE["ts"]) < _DISCOVER_TTL_S:
            return [dict(x) if isinstance(x, dict) else {"id": str(x), "label": _pretty_model_label(str(x))} for x in cached]
    try:
        req = urllib.request.Request(
            f"{_GEMINI_BASE}?pageSize=100",
            headers={"x-goog-api-key": key},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            data = json.loads(resp.read(512 * 1024).decode("utf-8", errors="ignore"))
    except Exception:
        return []
    items = data.get("models") if isinstance(data, dict) else []
    candidates: List[Dict[str, str]] = []
    seen: set[str] = set()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        methods = item.get("supportedGenerationMethods") or []
        if "generateContent" not in methods:
            continue
        raw_name = str(item.get("name") or "").strip()
        short = raw_name.split("/", 1)[-1]
        if short in seen or not short.startswith("gemini-") or not re.fullmatch(r"[A-Za-z0-9._-]{3,64}", short):
            continue
        low = short.lower()
        if any(tok in low for tok in _EXCLUDED_MODEL_TOKENS):
            continue
        seen.add(short)
        candidates.append({"id": short, "label": _pretty_model_label(short, str(item.get("displayName") or ""))})
    candidates.sort(key=lambda d: _model_rank(d["id"]), reverse=True)
    top = candidates[:20]
    if top:
        with _DISCOVER_LOCK:
            _DISCOVER_CACHE["ts"] = now
            _DISCOVER_CACHE["models"] = [dict(x) for x in top]
    return top


def discover_gemini_models(api_key: str, timeout_s: float = 10.0) -> List[str]:
    """Query Google's ListModels endpoint once per hour when static IDs return 404."""
    return [x["id"] for x in discover_gemini_model_details(api_key, timeout_s=timeout_s)]


def discover_groq_model_details(api_key: str, timeout_s: float = 10.0) -> List[Dict[str, str]]:
    """Query Groq's OpenAI-compatible /models endpoint once per hour."""
    key = (api_key or "").strip()
    if not key:
        return []
    now = time.monotonic()
    with _DISCOVER_LOCK:
        cached = _GROQ_CACHE.get("models") or []
        if cached and now - float(_GROQ_CACHE["ts"]) < _DISCOVER_TTL_S:
            return [dict(x) for x in cached]
    try:
        req = urllib.request.Request(
            f"{_GROQ_BASE}/models",
            headers={"Authorization": f"Bearer {key}", "User-Agent": _HTTP_UA},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            data = json.loads(resp.read(512 * 1024).decode("utf-8", errors="ignore"))
    except Exception:
        return []
    out: List[Dict[str, str]] = []
    seen: set[str] = set()
    for item in (data.get("data") if isinstance(data, dict) else []) or []:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "").strip()
        if not mid or mid in seen or item.get("active") is False:
            continue
        try:
            clean = sanitize_model_id(f"groq:{mid}")
        except ValueError:
            continue
        seen.add(mid)
        out.append({"id": clean, "label": _pretty_model_label(clean), "provider": "groq"})
    out.sort(key=lambda d: (0 if "70b" in d["id"] or "120b" in d["id"] else 1, d["id"]))
    top = out[:8]
    if top:
        with _DISCOVER_LOCK:
            _GROQ_CACHE["ts"] = now
            _GROQ_CACHE["models"] = [dict(x) for x in top]
    return top


def discover_openrouter_model_details(api_key: str = "", timeout_s: float = 10.0) -> List[Dict[str, str]]:
    """Query OpenRouter's /models endpoint strictly filtering to :free text models."""
    now = time.monotonic()
    with _DISCOVER_LOCK:
        cached = _OR_CACHE.get("models") or []
        if cached and now - float(_OR_CACHE["ts"]) < _DISCOVER_TTL_S:
            return [dict(x) for x in cached]
    headers = {"User-Agent": _HTTP_UA}
    if api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"
    try:
        req = urllib.request.Request(f"{_OPENROUTER_BASE}/models", headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            data = json.loads(resp.read(1024 * 1024).decode("utf-8", errors="ignore"))
    except Exception:
        return []
    ranked: List[Tuple[int, str, str]] = []
    seen: set[str] = set()
    for item in (data.get("data") if isinstance(data, dict) else []) or []:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "").strip()
        if not mid.endswith(":free") or mid in seen:
            continue
        try:
            clean = sanitize_model_id(f"openrouter:{mid}")
        except ValueError:
            continue
        sp = item.get("supported_parameters") or []
        has_tools = 0 if (isinstance(sp, list) and "tools" in sp) else 1
        name = str(item.get("name") or "").strip()
        seen.add(mid)
        ranked.append((has_tools, clean, _pretty_model_label(clean, name)))
    ranked.sort(key=lambda t: (t[0], t[1]))
    top = [{"id": cid, "label": lbl, "provider": "openrouter"} for _, cid, lbl in ranked[:8]]
    if top:
        with _DISCOVER_LOCK:
            _OR_CACHE["ts"] = now
            _OR_CACHE["models"] = [dict(x) for x in top]
    return top


def list_available_models(
    discover_details_fn: Optional[Callable[[str], List[Dict[str, str]]]] = None,
    discover_groq_fn: Optional[Callable[[str], List[Dict[str, str]]]] = None,
    discover_openrouter_fn: Optional[Callable[[str], List[Dict[str, str]]]] = None,
) -> Dict[str, Any]:
    """Return selectable chat models across all configured zero-card providers."""
    st = provider_status()
    env_model = os.environ.get("GEMINI_AI_MODEL", "").strip()
    merged: List[Dict[str, str]] = []
    seen: set[str] = set()

    def _add(mid: str, label: str = "", prov: str = "") -> None:
        if not mid or mid in seen:
            return
        try:
            clean = sanitize_model_id(mid)
        except ValueError:
            return
        seen.add(clean)
        p = prov or _model_provider(clean)
        merged.append({"id": clean, "label": label or _pretty_model_label(clean), "provider": p})

    if st["gemini"] or discover_details_fn is not None:
        g_fn = discover_details_fn or discover_gemini_model_details
        g_details = g_fn(_provider_key("gemini")) or []
        g_by_id = {d["id"]: d.get("label") or _pretty_model_label(d["id"]) for d in g_details if isinstance(d, dict) and d.get("id")}
        for mid in active_model_list():
            _add(mid, g_by_id.get(mid, _pretty_model_label(mid)), "gemini")
        for d in g_details:
            if isinstance(d, dict) and d.get("id"):
                _add(str(d["id"]), g_by_id.get(str(d["id"]), ""), "gemini")
    elif not any(st.values()):
        # No keys configured yet — still show Gemini defaults for preview UI
        for mid in active_model_list():
            _add(mid, _pretty_model_label(mid), "gemini")

    if st["groq"] or discover_groq_fn is not None:
        gr_fn = discover_groq_fn or discover_groq_model_details
        gr_details = gr_fn(_provider_key("groq")) or []
        for d in gr_details:
            if isinstance(d, dict) and d.get("id"):
                _add(str(d["id"]), str(d.get("label") or ""), "groq")
        for mid in _GROQ_FALLBACK_MODELS:
            _add(mid, _pretty_model_label(mid), "groq")

    if st["openrouter"] or discover_openrouter_fn is not None:
        or_fn = discover_openrouter_fn or discover_openrouter_model_details
        or_details = or_fn(_provider_key("openrouter")) or []
        for d in or_details:
            if isinstance(d, dict) and d.get("id"):
                _add(str(d["id"]), str(d.get("label") or ""), "openrouter")
        if not or_details:
            for mid in _OPENROUTER_FALLBACK_MODELS:
                _add(mid, _pretty_model_label(mid), "openrouter")

    chain = _provider_model_chain()
    return {
        "ok": True,
        "configured": any(st.values()),
        "providers": st,
        "default_model": chain[0] if chain else active_model_list()[0],
        "env_model": env_model or None,
        "models": merged[:32],
    }


def _read_http_error_detail(exc: urllib.error.HTTPError) -> str:
    """Safely extract a short, redacted provider error message from an HTTPError."""
    try:
        raw = exc.read(1024)
        if not raw:
            return ""
        txt = raw.decode("utf-8", errors="ignore").strip()
        try:
            obj = json.loads(txt)
            if isinstance(obj, dict):
                err = obj.get("error")
                if isinstance(err, dict) and err.get("message"):
                    txt = str(err["message"])
        except ValueError:
            pass
    except Exception:
        return ""
    txt = re.sub(r"AIza[A-Za-z0-9_-]{10,}", "[redacted]", txt)
    txt = re.sub(r"gsk_[A-Za-z0-9_-]{8,}", "[redacted]", txt)
    txt = re.sub(r"sk-or-[A-Za-z0-9_-]{8,}", "[redacted]", txt)
    txt = re.sub(r"(?i)bearer\s+[A-Za-z0-9._-]+", "Bearer [redacted]", txt)
    txt = re.sub(r"(?i)(?:key|token)=[^&\s\"']+", "[redacted]", txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt[:140]


def _scrub_text(val: Any, privacy_mode: bool = False, max_len: int = 160) -> str:
    txt = str(val or "").strip()
    if not txt:
        return ""
    txt = _PHONE_RE.sub("[redacted-phone]", txt)
    txt = _PLATE_RE.sub("[redacted-plate]", txt)
    # Strip obvious bill/invoice numbers from notes
    txt = re.sub(r"(?i)\b(?:bill|inv|invoice|policy|ref)\s*[:#-]?\s*[A-Z0-9-]{5,}\b", "[redacted-ref]", txt)
    if privacy_mode and re.search(r"-?\d{1,3}\.\d{4,}", txt):
        txt = "[redacted-coords]"
    return txt[:max_len]


def _scrub_obj(obj: Any, privacy_mode: bool = False, depth: int = 0) -> Any:
    if depth > 6:
        return None
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower().replace("-", "_")
            if kl in _SECRET_KEYS or "lat" == kl or "lon" == kl or kl.endswith(("_lat", "_lon")):
                continue
            if privacy_mode and kl in ("station", "start_name", "end_name", "city", "address", "geofence", "note", "notes", "cycle_stations"):
                out[k] = "[hidden in Privacy Mode]"
                continue
            out[k] = _scrub_obj(v, privacy_mode=privacy_mode, depth=depth + 1)
        return out
    if isinstance(obj, list):
        return [_scrub_obj(x, privacy_mode=privacy_mode, depth=depth + 1) for x in obj[:30]]
    if isinstance(obj, str):
        return _scrub_text(obj, privacy_mode=privacy_mode)
    if isinstance(obj, (int, float, bool)) or obj is None:
        return obj
    return str(obj)[:80]


def _safe_float(v: Any, lo: float = -1e9, hi: float = 1e9) -> Optional[float]:
    try:
        n = float(v)
        if isinstance(v, bool) or n != n or n < lo or n > hi:
            return None
        return n
    except (TypeError, ValueError):
        return None


def _num_round(v: Any, digits: int = 2) -> Optional[float]:
    n = _safe_float(v)
    return round(n, digits) if n is not None else None


def compute_proactive_insights(dashboard: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Pure local ₹0 anomaly & recommendation generator (zero LLM calls)."""
    latest = dashboard.get("latest") or {}
    an = dashboard.get("analytics") or {}
    fuelio = dashboard.get("fuelio") or {}
    stats = fuelio.get("stats") or {}
    smart = dashboard.get("smart") or {}
    india = dashboard.get("india") or {}
    cards: List[Dict[str, Any]] = []

    # 1. Security / Safety alerts
    alerts = an.get("alerts") or []
    for al in alerts[:2]:
        lvl = str(al.get("level") or "warning")
        cards.append({
            "id": f"alert-{len(cards)}",
            "severity": "danger" if lvl == "danger" else "warning",
            "category": "safety",
            "title": str(al.get("title") or "Vehicle Alert"),
            "detail": str(al.get("detail") or "")[:140],
            "prompt": f"Explain the '{al.get('title')}' alert and what I should check safely right now.",
        })

    # 2. 12V Battery Forecast
    batt = _safe_float(latest.get("battery_12v_pct"), 0, 100)
    bf = smart.get("battery_forecast") or {}
    drain_day = _safe_float(bf.get("drain_per_day_pct") or an.get("parked_drain_per_day_pct"), 0, 100)
    days_left = _safe_float(bf.get("days_to_warn"), 0, 365)
    if batt is not None and (batt <= 75 or (drain_day is not None and drain_day >= 4.0) or (days_left is not None and days_left <= 2.0)):
        detail = f"12V is {int(batt)}%"
        if drain_day:
            detail += f" (−{drain_day:.1f}%/day)"
        if days_left is not None:
            detail += f", ~{days_left:.1f}d to warning threshold"
        cards.append({
            "id": "battery-12v",
            "severity": "danger" if batt < 65 else "warning",
            "category": "battery",
            "title": "12V Battery Watch",
            "detail": detail + ".",
            "prompt": "Analyze my 12V battery health, parked drain trend, and how to prevent hitting the 65% floor.",
        })

    # 3. Fuel & Range / Budget
    rng_real = _safe_float((smart.get("range_check") or {}).get("real_world_range_km") or latest.get("range_km"), 0, 2000)
    rng_mid = _safe_float(latest.get("range_km"), 0, 2000)
    if rng_real is not None and rng_real <= 120:
        cards.append({
            "id": "low-range",
            "severity": "warning",
            "category": "fuel",
            "title": "Refuel Soon",
            "detail": f"Estimated real-world range is ~{round(rng_real)} km" + (f" (MID {round(rng_mid)} km)." if rng_mid else "."),
            "prompt": "When should I refuel next and which past station gave me the best real km/L?",
        })

    budget = smart.get("budget") or {}
    used_pct = _safe_float(budget.get("used_pct"), 0, 500)
    if used_pct is not None and used_pct >= 80 and not budget.get("early_month"):
        cards.append({
            "id": "budget-pace",
            "severity": "warning" if used_pct < 100 else "danger",
            "category": "budget",
            "title": "Fuel Budget Pace",
            "detail": f"{used_pct:.0f}% of monthly fuel budget used (₹{round(_safe_float(budget.get('spent_inr')) or 0)}).",
            "prompt": "Break down my monthly fuel spend vs budget and suggest how to lower ₹/km.",
        })

    e20 = india.get("e20_breakeven") or {}
    if e20.get("verdict") and len(cards) < 4:
        cards.append({
            "id": "e20-verdict",
            "severity": "info",
            "category": "fuel",
            "title": "E20 vs XP95 Insight",
            "detail": str(e20.get("verdict"))[:130],
            "prompt": "Compare my E20 / Petrol 91 vs XP95 / Petrol 95 efficiency and cost per km.",
        })

    # 4. Efficiency drift
    drift = smart.get("efficiency_drift") or {}
    delta = _safe_float(drift.get("delta_pct"), -90, 90)
    if delta is not None and delta <= -10 and len(cards) < 4:
        cards.append({
            "id": "eff-drift",
            "severity": "warning",
            "category": "efficiency",
            "title": "Efficiency Drop Detected",
            "detail": f"Recent tank average is {abs(delta):.1f}% below baseline.",
            "prompt": "Why has my recent km/L dropped compared to my baseline? Check speed mix and stations.",
        })

    # 5. Service / Document reminders
    for rem in (fuelio.get("reminders") or []):
        st = str(rem.get("status") or "")
        if st in ("overdue", "due_soon", "expired", "expiring_soon") and len(cards) < 4:
            cards.append({
                "id": f"rem-{len(cards)}",
                "severity": "danger" if st in ("overdue", "expired") else "warning",
                "category": "care",
                "title": f"{rem.get('title') or 'Reminder'} ({st.replace('_', ' ')})",
                "detail": str(rem.get("notes") or "")[:110] or "Action coming up.",
                "prompt": f"Summarize my upcoming service and expiring document reminders, starting with {rem.get('title')}.",
            })

    # Fallback calm summary chip if nothing triggered
    if not cards and stats.get("weighted_avg_kml"):
        cards.append({
            "id": "steady-summary",
            "severity": "info",
            "category": "overview",
            "title": "All Systems Calm",
            "detail": f"Weighted avg {stats['weighted_avg_kml']} km/L · ₹{stats.get('tco_per_km', '—')}/km all-in.",
            "prompt": "Give me a quick health, efficiency, and cost snapshot of my Venue HX8.",
        })

    return cards[:4]


def build_live_context(dashboard: Dict[str, Any], ui_context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Build a compact (~2-4 KB) privacy-scrubbed snapshot for the LLM."""
    ui = ui_context if isinstance(ui_context, dict) else {}
    privacy = bool(ui.get("privacy_mode", False))
    latest = dashboard.get("latest") or {}
    an = dashboard.get("analytics") or {}
    fuelio = dashboard.get("fuelio") or {}
    stats = fuelio.get("stats") or {}
    smart = dashboard.get("smart") or {}
    india = dashboard.get("india") or {}
    fa = smart.get("fetch_audit") or {}
    veh_list = fuelio.get("vehicles") or []
    active_vid = dashboard.get("active_vehicle_id")
    active_veh = next((v for v in veh_list if v.get("id") == active_vid), veh_list[0] if veh_list else {})
    vehicle_name = _scrub_text(active_veh.get("name") or "Hyundai Venue HX8", privacy_mode=privacy, max_len=50)

    wins = latest.get("windows") or {}
    open_windows = [k for k, v in wins.items() if isinstance(v, dict) and (v.get("open") or (v.get("level") or 0) > 0)]

    trips = (fuelio.get("trips") or [])[:6]
    selected_tid = ui.get("selected_trip_id")
    selected_trip = None
    if selected_tid is not None:
        selected_trip = next((t for t in (fuelio.get("trips") or []) if str(t.get("id")) == str(selected_tid)), None)

    ctx: Dict[str, Any] = {
        "ui_context": {
            "active_tab": str(ui.get("active_tab") or "overview")[:24],
            "active_period": str(ui.get("active_period") or dashboard.get("active_period") or "all")[:20],
            "privacy_mode": privacy,
            "vehicle_name": vehicle_name,
        },
        "vehicle_now": {
            "activity": latest.get("activity"),
            "vehicle_time_ist": latest.get("vehicle_time"),
            "location_time_ist": latest.get("location_time"),
            "gps_lag_min": fa.get("gps_lag_vs_vehicle_min"),
            "odometer_km": _num_round(latest.get("odometer_km"), 1),
            "fuel_pct": latest.get("fuel_pct_smoothed") if latest.get("fuel_pct_smoothed") is not None else latest.get("fuel_pct"),
            "fuel_remaining_l_est": _num_round(an.get("fuel_remaining_l_est"), 1),
            "range_mid_km": _num_round(latest.get("range_km"), 0),
            "range_real_km": _num_round((smart.get("range_check") or {}).get("real_world_range_km"), 0),
            "battery_12v_pct": latest.get("battery_12v_pct"),
            "all_locked": latest.get("all_locked"),
            "doors_ok": latest.get("doors_ok"),
            "open_windows": open_windows,
            "hood_open": bool(latest.get("hood_open")),
            "trunk_open": bool(latest.get("trunk_open")),
            "sunroof_open": bool(latest.get("sunroof_open")),
            "cabin_pm": latest.get("fine_dust"),
            "wake_budget_left_24h": (dashboard.get("poller") or {}).get("wake_budget_remaining_24h"),
        },
        "active_alerts": _scrub_obj(an.get("alerts") or [], privacy_mode=privacy),
        "stats_summary": {
            "weighted_avg_kml": stats.get("weighted_avg_kml"),
            "best_kml": stats.get("best_kml"),
            "worst_kml": stats.get("worst_kml"),
            "last_kml": stats.get("last_kml"),
            "fuel_cost_per_km": stats.get("fuel_cost_per_km"),
            "tco_per_km": stats.get("tco_per_km"),
            "last_fuel_price": stats.get("last_fuel_price"),
            "last_fuel_type": stats.get("last_fuel_type"),
            "total_fuel_spend_inr": stats.get("total_fuel_spend"),
            "total_other_expense_inr": stats.get("total_other_expense"),
            "fill_count": stats.get("fill_count"),
            "trip_count": stats.get("all_trips_count"),
            "trip_dist_km": stats.get("all_trips_dist_km"),
        },
        "smart_insights": {
            "budget": _scrub_obj(smart.get("budget") or {}, privacy_mode=privacy),
            "battery_forecast": _scrub_obj(smart.get("battery_forecast") or {}, privacy_mode=privacy),
            "efficiency_drift": _scrub_obj(smart.get("efficiency_drift") or {}, privacy_mode=privacy),
            "e20_breakeven": _scrub_obj(india.get("e20_breakeven") or {}, privacy_mode=privacy),
        },
        "recent_trips_preview": [
            {
                "id": t.get("id"),
                "title": _scrub_text(t.get("title"), privacy_mode=privacy, max_len=50),
                "start_time": t.get("start_time"),
                "distance_km": t.get("distance_km"),
                "duration_min": t.get("duration_min"),
                "avg_speed_kmh": t.get("avg_speed_kmh"),
                "trip_avg_kml": t.get("trip_avg_kml"),
                "trip_cost": t.get("trip_cost"),
                "quality": t.get("quality"),
            }
            for t in trips
        ],
        "upcoming_reminders": [
            {
                "title": _scrub_text(r.get("title"), privacy_mode=privacy, max_len=40),
                "status": r.get("status"),
                "remaining_km": r.get("remaining_km"),
                "remaining_days": r.get("remaining_days"),
            }
            for r in (fuelio.get("reminders") or [])[:8]
        ],
    }
    if selected_trip:
        ctx["selected_trip"] = _scrub_obj(
            {
                "id": selected_trip.get("id"),
                "title": selected_trip.get("title"),
                "start_time": selected_trip.get("start_time"),
                "end_time": selected_trip.get("end_time"),
                "distance_km": selected_trip.get("distance_km"),
                "duration_min": selected_trip.get("duration_min"),
                "avg_speed_kmh": selected_trip.get("avg_speed_kmh"),
                "max_speed_kmh": selected_trip.get("max_speed_kmh"),
                "trip_avg_kml": selected_trip.get("trip_avg_kml"),
                "trip_cost": selected_trip.get("trip_cost"),
                "quality": selected_trip.get("quality"),
            },
            privacy_mode=privacy,
        )
    return ctx


def _execute_tool(
    name: str,
    args: Dict[str, Any],
    dashboard: Dict[str, Any],
    privacy_mode: bool,
) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """Execute one read tool or construct a confirmation action card (NEVER writes DB)."""
    fuelio = dashboard.get("fuelio") or {}
    stats = fuelio.get("stats") or {}
    latest = dashboard.get("latest") or {}
    smart = dashboard.get("smart") or {}
    an = dashboard.get("analytics") or {}

    if name == "query_trips":
        limit = max(1, min(25, int(_safe_float(args.get("limit"), 1, 25) or 10)))
        src = str(args.get("source") or "all").strip().lower()
        min_km = _safe_float(args.get("min_km"), 0, 10000) or 0.0
        q = str(args.get("search") or "").strip().lower()
        rows = []
        for t in (fuelio.get("trips") or []):
            if src != "all" and str(t.get("source") or "").lower() != src:
                continue
            if (_safe_float(t.get("distance_km")) or 0.0) < min_km:
                continue
            hay = f"{t.get('title') or ''} {t.get('label') or ''} {t.get('notes') or ''}".lower()
            if q and q not in hay:
                continue
            rows.append({
                "id": t.get("id"),
                "title": _scrub_text(t.get("title"), privacy_mode=privacy_mode, max_len=60),
                "source": t.get("source"),
                "quality": t.get("quality"),
                "start_time": t.get("start_time"),
                "distance_km": t.get("distance_km"),
                "duration_min": t.get("duration_min"),
                "avg_speed_kmh": t.get("avg_speed_kmh"),
                "max_speed_kmh": t.get("max_speed_kmh"),
                "trip_avg_kml": t.get("trip_avg_kml"),
                "trip_cost": t.get("trip_cost"),
            })
            if len(rows) >= limit:
                break
        return {"count": len(rows), "trips": rows}, None

    if name == "query_fuel_logs":
        limit = max(1, min(25, int(_safe_float(args.get("limit"), 1, 25) or 10)))
        ft = str(args.get("fuel_type") or "").strip().lower()
        sq = str(args.get("station_query") or "").strip().lower()
        rows = []
        for r in (fuelio.get("refuels") or []):
            if ft and ft not in str(r.get("fuel_type") or "").lower():
                continue
            st_raw = str(r.get("station") or "")
            if sq and (privacy_mode or sq not in st_raw.lower()):
                continue
            rows.append({
                "event_time": r.get("event_time"),
                "odometer_km": r.get("odometer_km"),
                "liters_actual": r.get("liters_actual"),
                "cost_inr": r.get("effective_cost_inr") or r.get("cost_inr"),
                "price_per_l": r.get("price_per_l"),
                "fuel_type": r.get("fuel_type"),
                "full_tank": bool(r.get("full_tank")),
                "computed_kml": r.get("computed_kml"),
                "station": "[hidden in Privacy Mode]" if privacy_mode else _scrub_text(st_raw, privacy_mode=False, max_len=60),
            })
            if len(rows) >= limit:
                break
        return {"count": len(rows), "refuels": rows}, None

    if name == "get_cost_summary":
        return {
            "stats": {
                "total_fuel_spend_inr": stats.get("total_fuel_spend"),
                "total_other_expense_inr": stats.get("total_other_expense"),
                "total_income_inr": stats.get("total_income"),
                "fuel_cost_per_km": stats.get("fuel_cost_per_km"),
                "non_fuel_cost_per_km": stats.get("non_fuel_cost_per_km"),
                "tco_per_km": stats.get("tco_per_km"),
                "avg_fill_price": stats.get("last_fuel_price"),
            },
            "budget": _scrub_obj(smart.get("budget") or {}, privacy_mode=privacy_mode),
            "cost_by_category": _scrub_obj(((fuelio.get("trends") or {}).get("cost_by_category") or [])[:12], privacy_mode=privacy_mode),
            "monthly_recent": _scrub_obj(((fuelio.get("trends") or {}).get("monthly") or [])[-6:], privacy_mode=privacy_mode),
        }, None

    if name == "get_car_health":
        docs = [
            {"title": _scrub_text(d.get("title"), privacy_mode=privacy_mode, max_len=40), "category": d.get("category"), "expiry_date": d.get("expiry_date"), "status": d.get("status")}
            for d in (dashboard.get("documents") or [])[:12]
        ]
        return {
            "battery_12v_pct": latest.get("battery_12v_pct"),
            "battery_forecast": _scrub_obj(smart.get("battery_forecast") or {}, privacy_mode=privacy_mode),
            "cabin_pm": latest.get("fine_dust"),
            "all_locked": latest.get("all_locked"),
            "doors_ok": latest.get("doors_ok"),
            "any_window_open": bool(latest.get("any_window_open")),
            "tyre_warnings": {
                "low": bool(latest.get("tire_pressure_low")),
                "alerts": _scrub_obj(an.get("tyre_alerts") or [], privacy_mode=privacy_mode),
            },
            "maintenance": _scrub_obj((an.get("maintenance") or [])[:12], privacy_mode=privacy_mode),
            "documents": docs,
            "reminders": _scrub_obj((fuelio.get("reminders") or [])[:12], privacy_mode=privacy_mode),
        }, None

    if name == "plan_trip_range":
        dist = _safe_float(args.get("distance_km"), 0.5, 5000)
        if dist is None:
            return {"error": "Provide distance_km between 0.5 and 5000."}, None
        kml = _safe_float(stats.get("weighted_avg_kml"), 2, 40) or 10.0
        price = _safe_float(stats.get("last_fuel_price"), 30, 250) or 102.0
        rem_l = _safe_float(an.get("fuel_remaining_l_est"), 0, 100)
        real_range = _safe_float((smart.get("range_check") or {}).get("real_world_range_km"), 0, 2000)
        needed_l = round(dist / kml, 2)
        est_cost = round(needed_l * price, 2)
        covers = (real_range >= dist * 1.15) if real_range is not None else (rem_l >= needed_l * 1.15 if rem_l is not None else None)
        return {
            "distance_km": round(dist, 1),
            "assumed_kml": round(kml, 2),
            "assumed_price_per_l": round(price, 2),
            "fuel_needed_l": needed_l,
            "est_cost_inr": est_cost,
            "fuel_remaining_l_est": round(rem_l, 1) if rem_l is not None else None,
            "real_world_range_km": round(real_range) if real_range is not None else None,
            "covers_with_15pct_reserve": covers,
        }, None

    if name == "compare_trips":
        trips = [t for t in (fuelio.get("trips") or []) if t.get("status") != "recovered"]
        a_id, b_id = args.get("trip_a_id"), args.get("trip_b_id")
        a = next((t for t in trips if a_id is not None and str(t.get("id")) == str(a_id)), trips[0] if len(trips) >= 1 else None)
        b = next((t for t in trips if b_id is not None and str(t.get("id")) == str(b_id)), trips[1] if len(trips) >= 2 else None)
        if not a or not b:
            return {"error": "Need at least two trips to compare."}, None
        pick = lambda x: _scrub_obj({
            "id": x.get("id"), "title": x.get("title"), "start_time": x.get("start_time"),
            "distance_km": x.get("distance_km"), "duration_min": x.get("duration_min"),
            "avg_speed_kmh": x.get("avg_speed_kmh"), "max_speed_kmh": x.get("max_speed_kmh"),
            "trip_avg_kml": x.get("trip_avg_kml"), "trip_cost": x.get("trip_cost"),
        }, privacy_mode=privacy_mode)
        return {"trip_a": pick(a), "trip_b": pick(b)}, None

    # ---- Draft / UI Action Tools (NEVER auto-execute writes!) ----
    if name == "draft_fuel_log":
        payload = {
            "cost_inr": _num_round(args.get("cost_inr"), 2),
            "liters_actual": _num_round(args.get("liters_actual"), 2),
            "price_per_l": _num_round(args.get("price_per_l"), 2),
            "odometer_km": _num_round(args.get("odometer_km"), 1),
            "station": "" if privacy_mode else _scrub_text(args.get("station"), privacy_mode=False, max_len=80),
            "fuel_type": _scrub_text(args.get("fuel_type"), privacy_mode=False, max_len=30) or (stats.get("last_fuel_type") or "Petrol 95"),
            "full_tank": bool(args.get("full_tank", True)),
        }
        action = {
            "kind": "draft_fuel_log",
            "title": "Review Draft Fill-Up",
            "summary": f"₹{payload['cost_inr'] or '—'} · {payload['liters_actual'] or '—'} L · {payload['fuel_type']}",
            "payload": payload,
        }
        return {"status": "draft_card_created", "note": "Showed confirmation card. User must review & tap Save."}, action

    if name == "draft_expense":
        amt = _safe_float(args.get("amount_inr"), 1, 500000)
        if amt is None:
            return {"error": "amount_inr must be positive."}, None
        cat = _scrub_text(args.get("category") or "Maintenance", privacy_mode=False, max_len=32)
        notes = _scrub_text(args.get("notes") or "", privacy_mode=privacy_mode, max_len=120)
        action = {
            "kind": "draft_expense",
            "title": "Review Draft Expense",
            "summary": f"{cat} · ₹{amt:.2f}" + (f" · {notes}" if notes else ""),
            "payload": {"category": cat, "amount_inr": round(amt, 2), "notes": notes},
        }
        return {"status": "draft_card_created", "note": "Showed expense confirmation card for user review."}, action

    if name == "draft_reminder":
        title = _scrub_text(args.get("title"), privacy_mode=False, max_len=80)
        if not title:
            return {"error": "title is required."}, None
        due_date = str(args.get("due_date") or "").strip()[:10]
        if due_date and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", due_date):
            due_date = ""
        due_odo = _num_round(args.get("due_odo_km"), 0)
        notes = _scrub_text(args.get("notes") or "", privacy_mode=privacy_mode, max_len=120)
        parts = [title]
        if due_date:
            parts.append(f"due {due_date}")
        if due_odo is not None:
            parts.append(f"at {int(due_odo)} km")
        action = {
            "kind": "draft_reminder",
            "title": "Create Reminder?",
            "summary": " · ".join(parts),
            "payload": {"title": title, "due_date": due_date or None, "due_odo_km": due_odo, "notes": notes},
        }
        return {"status": "draft_card_created", "note": "Showed reminder confirmation card for user review."}, action

    if name == "draft_parking_note":
        note = _scrub_text(args.get("note"), privacy_mode=False, max_len=120)
        if not note:
            return {"error": "note is required."}, None
        mins = int(_safe_float(args.get("timer_minutes"), 0, 720) or 0)
        action = {
            "kind": "draft_parking_note",
            "title": "Save Parking Note?",
            "summary": f"{note}" + (f" · Timer {mins}m" if mins > 0 else ""),
            "payload": {"note": note, "timer_minutes": mins},
        }
        return {"status": "draft_card_created", "note": "Showed parking note confirmation card."}, action

    if name == "navigate_to_tab":
        tab = str(args.get("tab_id") or "").strip().lower()
        if tab not in _VALID_TABS:
            return {"error": f"Unknown tab '{tab}'."}, None
        lbl = _scrub_text(args.get("label") or f"Open {tab.title()}", privacy_mode=False, max_len=40)
        action = {
            "kind": "navigate_to_tab",
            "title": lbl,
            "summary": f"Switch to the {tab.title()} view",
            "payload": {"tab_id": tab},
        }
        return {"status": "navigation_button_created", "tab_id": tab}, action

    return {"error": f"Unsupported tool: {name}"}, None


def _build_contents(
    message: str,
    history: List[Dict[str, Any]],
    live_ctx: Dict[str, Any],
) -> List[Dict[str, Any]]:
    contents: List[Dict[str, Any]] = []
    for item in history[-_MAX_HISTORY_TURNS:]:
        if not isinstance(item, dict):
            continue
        role = "model" if item.get("role") in ("assistant", "model") else "user"
        txt = str(item.get("text") or "").strip()[:_MAX_MSG_CHARS]
        if txt:
            contents.append({"role": role, "parts": [{"text": txt}]})
    ctx_json = json.dumps(live_ctx, ensure_ascii=False, separators=(",", ":"))
    contents.append({
        "role": "user",
        "parts": [{"text": f"LIVE_CONTEXT_JSON:\n{ctx_json}\n\nUSER_QUESTION:\n{message.strip()[:_MAX_MSG_CHARS]}"}],
    })
    return contents


def _stream_gemini_sse(
    model: str,
    api_key: str,
    body: Dict[str, Any],
    timeout_s: float = 35.0,
) -> Generator[Dict[str, Any], None, None]:
    url = f"{_GEMINI_BASE}/{model}:streamGenerateContent?alt=sse"
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        for raw_line in resp:
            line = raw_line.decode("utf-8", errors="ignore").strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                yield json.loads(payload)
            except ValueError:
                continue


def _openai_schema(schema: Any) -> Any:
    if isinstance(schema, dict):
        out: Dict[str, Any] = {}
        for k, v in schema.items():
            if k == "type" and isinstance(v, str):
                out[k] = v.lower()
            else:
                out[k] = _openai_schema(v)
        return out
    if isinstance(schema, list):
        return [_openai_schema(x) for x in schema]
    return schema


def _openai_tools() -> List[Dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": d["name"],
                "description": d.get("description", ""),
                "parameters": _openai_schema(d.get("parameters") or {"type": "OBJECT", "properties": {}}),
            },
        }
        for d in _TOOL_DECLARATIONS
    ]


def _contents_to_openai_messages(contents: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    messages: List[Dict[str, Any]] = [{"role": "system", "content": _SYSTEM_INSTRUCTION}]
    call_seq = 0
    pending_ids: List[str] = []
    for item in contents:
        role = item.get("role")
        parts = item.get("parts") or []
        if role == "model":
            text_buf: List[str] = []
            tcalls: List[Dict[str, Any]] = []
            pending_ids = []
            for p in parts:
                if "text" in p and p["text"]:
                    text_buf.append(str(p["text"]))
                elif "functionCall" in p and isinstance(p["functionCall"], dict):
                    fc = p["functionCall"]
                    call_seq += 1
                    cid = f"call_{call_seq}"
                    pending_ids.append(cid)
                    tcalls.append({
                        "id": cid,
                        "type": "function",
                        "function": {
                            "name": str(fc.get("name") or ""),
                            "arguments": json.dumps(fc.get("args") or {}),
                        },
                    })
            msg: Dict[str, Any] = {"role": "assistant", "content": "".join(text_buf) or None}
            if tcalls:
                msg["tool_calls"] = tcalls
            messages.append(msg)
        else:
            fn_resps = [p["functionResponse"] for p in parts if "functionResponse" in p and isinstance(p["functionResponse"], dict)]
            if fn_resps:
                for idx, fr in enumerate(fn_resps):
                    cid = pending_ids[idx] if idx < len(pending_ids) else f"call_{call_seq + idx + 1}"
                    messages.append({
                        "role": "tool",
                        "tool_call_id": cid,
                        "content": json.dumps(fr.get("response") or {}, ensure_ascii=False),
                    })
                pending_ids = []
            else:
                txt = "".join(str(p.get("text") or "") for p in parts if "text" in p)
                if txt:
                    messages.append({"role": "user", "content": txt})
    return messages


def _stream_openai_compat_sse(
    provider: str,
    model_id: str,
    api_key: str,
    gemini_body: Dict[str, Any],
    timeout_s: float = 35.0,
) -> Generator[Dict[str, Any], None, None]:
    """Stream Groq or OpenRouter OpenAI-compatible SSE normalized into Gemini chunk format."""
    base = _GROQ_BASE if provider == "groq" else _OPENROUTER_BASE
    url = f"{base}/chat/completions"
    payload = {
        "model": _strip_provider_prefix(model_id),
        "messages": _contents_to_openai_messages(gemini_body.get("contents") or []),
        "tools": _openai_tools(),
        "temperature": 0.3,
        "max_tokens": 1024,
        "stream": True,
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": _HTTP_UA,
    }
    if provider == "openrouter":
        headers["HTTP-Referer"] = "https://venue-hx8-hub.vercel.app"
        headers["X-Title"] = "Venue HX8 Hub"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    tool_buf: Dict[int, Dict[str, str]] = {}
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        for raw_line in resp:
            line = raw_line.decode("utf-8", errors="ignore").strip()
            if not line.startswith("data:"):
                continue
            chunk_str = line[5:].strip()
            if not chunk_str or chunk_str == "[DONE]":
                break
            try:
                chunk = json.loads(chunk_str)
            except ValueError:
                continue
            choices = chunk.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}
            if isinstance(delta.get("content"), str) and delta["content"]:
                yield {"candidates": [{"content": {"parts": [{"text": delta["content"]}]}}]}
            for tc in delta.get("tool_calls") or []:
                idx = int(tc.get("index") or 0)
                slot = tool_buf.setdefault(idx, {"name": "", "args": ""})
                fn = tc.get("function") or {}
                if fn.get("name"):
                    slot["name"] += str(fn["name"])
                if fn.get("arguments"):
                    slot["args"] += str(fn["arguments"])
    if tool_buf:
        fc_parts: List[Dict[str, Any]] = []
        for idx in sorted(tool_buf):
            slot = tool_buf[idx]
            if not slot["name"]:
                continue
            try:
                parsed_args = json.loads(slot["args"]) if slot["args"].strip() else {}
            except ValueError:
                parsed_args = {}
            if not isinstance(parsed_args, dict):
                parsed_args = {}
            fc_parts.append({"functionCall": {"name": slot["name"], "args": parsed_args}})
        if fc_parts:
            yield {"candidates": [{"content": {"parts": fc_parts}}]}


def stream_chat_events(
    message: str,
    history: List[Dict[str, Any]],
    dashboard: Dict[str, Any],
    ui_context: Optional[Dict[str, Any]] = None,
    *,
    preferred_model: Optional[str] = None,
    sse_fn: Optional[Callable[[str, str, Dict[str, Any]], Generator[Dict[str, Any], None, None]]] = None,
    discover_fn: Optional[Callable[[str], List[str]]] = None,
) -> Generator[Tuple[str, Dict[str, Any]], None, None]:
    """Yield (event_name, payload_dict) tuples for SSE or JSON collection across configured providers."""
    t0 = time.monotonic()
    st = provider_status()
    if not any(st.values()) and sse_fn is None:
        yield "error", {
            "code": "unconfigured",
            "status": 503,
            "error": "Set GEMINI_API_KEY, GROQ_API_KEY, or OPENROUTER_API_KEY on the server to enable AI Copilot.",
        }
        return

    privacy = bool((ui_context or {}).get("privacy_mode", False))
    live_ctx = build_live_context(dashboard, ui_context)
    contents = _build_contents(message, history, live_ctx)
    discover = discover_fn or (discover_gemini_models if sse_fn is None else None)
    models = _provider_model_chain(preferred_model, force_all=(sse_fn is not None and not any(st.values())))
    if not models:
        models = list(active_model_list(preferred_model))
    model_idx = 0
    tried_discovery = False
    saw_gemini_404 = False
    tools_used: List[str] = []
    actions: List[Dict[str, Any]] = []
    full_text_parts: List[str] = []

    for _round in range(_MAX_TOOL_ROUNDS):
        body = {
            "system_instruction": {"parts": [{"text": _SYSTEM_INSTRUCTION}]},
            "contents": contents,
            "tools": [{"functionDeclarations": _TOOL_DECLARATIONS}],
            "generationConfig": {"temperature": 0.3, "maxOutputTokens": 1024},
        }
        round_calls: List[Dict[str, Any]] = []
        round_model_parts: List[Dict[str, Any]] = []
        streamed_any_text = False
        retry_next_model = False

        while model_idx < len(models):
            cur_model = models[model_idx]
            cur_prov = _model_provider(cur_model)
            cur_key = _provider_key(cur_prov)
            try:
                if sse_fn is not None:
                    gen = sse_fn(cur_model, cur_key, body)
                elif cur_prov == "gemini":
                    gen = _stream_gemini_sse(cur_model, cur_key, body)
                else:
                    gen = _stream_openai_compat_sse(cur_prov, cur_model, cur_key, body)
                for chunk in gen:
                    cands = chunk.get("candidates") or []
                    if not cands:
                        continue
                    parts = ((cands[0].get("content") or {}).get("parts")) or []
                    for part in parts:
                        if "functionCall" in part and isinstance(part["functionCall"], dict):
                            round_calls.append(part["functionCall"])
                            round_model_parts.append(part)
                        elif "text" in part and isinstance(part["text"], str) and part["text"]:
                            streamed_any_text = True
                            full_text_parts.append(part["text"])
                            round_model_parts.append(part)
                            yield "delta", {"text": part["text"]}
                break
            except urllib.error.HTTPError as exc:
                detail = _read_http_error_detail(exc)
                if cur_prov == "gemini" and exc.code == 404:
                    saw_gemini_404 = True
                tool_reject = exc.code == 400 and "tool" in detail.lower()
                if (exc.code in (404, 429, 503) or tool_reject) and not streamed_any_text:
                    if model_idx + 1 < len(models):
                        model_idx += 1
                        retry_next_model = True
                        continue
                    if saw_gemini_404 and not tried_discovery and discover is not None and st.get("gemini"):
                        tried_discovery = True
                        extra = [m for m in discover(_provider_key("gemini")) if m not in models]
                        if extra:
                            models.extend(extra)
                            model_idx += 1
                            retry_next_model = True
                            continue
                prov_label = {"gemini": "Gemini", "groq": "Groq", "openrouter": "OpenRouter"}.get(cur_prov, "AI")
                code = "rate_limited" if exc.code == 429 else "upstream_error"
                msg = (
                    f"{prov_label} free-tier rate limit reached — wait a minute or pick another model."
                    if exc.code == 429
                    else (f"{prov_label} API returned HTTP {exc.code}: {detail}" if detail else f"{prov_label} API returned HTTP {exc.code}.")
                )
                yield "error", {"code": code, "status": 429 if exc.code == 429 else 502, "error": msg}
                return
            except TimeoutError:
                yield "error", {"code": "timeout", "status": 504, "error": "AI response timed out — please retry."}
                return
            except Exception as exc:
                yield "error", {"code": "upstream_error", "status": 502, "error": f"AI service error ({type(exc).__name__})."}
                return
        else:
            if retry_next_model:
                yield "error", {"code": "rate_limited", "status": 429, "error": "All configured Gemini models are rate-limited."}
                return

        if not round_calls:
            break

        # Append model's tool-call parts, execute tools locally, and feed responses back.
        contents.append({"role": "model", "parts": round_model_parts})
        fn_resp_parts: List[Dict[str, Any]] = []
        for fc in round_calls[:6]:
            t_name = str(fc.get("name") or "")
            t_args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
            tools_used.append(t_name)
            yield "status", {"tool": t_name, "label": _TOOL_LABELS.get(t_name, f"Running {t_name}…")}
            res_obj, action_card = _execute_tool(t_name, t_args, dashboard, privacy_mode=privacy)
            if action_card:
                actions.append(action_card)
                yield "action", action_card
            fn_resp_parts.append({
                "functionResponse": {
                    "name": t_name,
                    "response": {"result": res_obj},
                }
            })
        contents.append({"role": "user", "parts": fn_resp_parts})

    elapsed_s = round(max(0.0, time.monotonic() - t0), 2)
    yield "done", {
        "ok": True,
        "response": "".join(full_text_parts).strip(),
        "actions": actions,
        "tools_used": tools_used,
        "model": models[min(model_idx, len(models) - 1)],
        "elapsed_s": elapsed_s,
    }


def run_chat_json(
    message: str,
    history: List[Dict[str, Any]],
    dashboard: Dict[str, Any],
    ui_context: Optional[Dict[str, Any]] = None,
    *,
    preferred_model: Optional[str] = None,
    sse_fn: Optional[Callable[[str, str, Dict[str, Any]], Generator[Dict[str, Any], None, None]]] = None,
    discover_fn: Optional[Callable[[str], List[str]]] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Non-streaming wrapper returning (http_status, json_body) for mobile clients."""
    final_done: Optional[Dict[str, Any]] = None
    for ev_name, payload in stream_chat_events(
        message, history, dashboard, ui_context,
        preferred_model=preferred_model, sse_fn=sse_fn, discover_fn=discover_fn,
    ):
        if ev_name == "error":
            return int(payload.get("status") or 502), payload
        if ev_name == "done":
            final_done = payload
    if final_done is None:
        return 502, {"code": "empty", "error": "Empty AI response."}
    return 200, final_done
