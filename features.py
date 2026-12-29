"""
Single source of truth for Venue HX8 Hub feature flags shared across
Flask backend, Web PWA, and React Native (iOS / Android) clients.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List

FEATURE_REGISTRY: List[Dict[str, Any]] = [
    {"key": "hybrid_gps", "label": "Optional phone trips", "group": "System",
     "description": "Allow separate phone routes. Recording requires consent. Turning off stops uploads and preserves saved history.",
     "default": False, "applies_to": "Both"},
    {"key": "external_location", "label": "Online maps and place names", "group": "System",
     "description": "Send map areas, parking coordinates and sparse routes to OpenStreetMap, Nominatim and OSRM. Leave off for local viewing.",
     "default": False, "applies_to": "Both"},
    {
        "key": "smart_insights",
        "label": "Smart Insights",
        "group": "Telemetry",
        "description": "Real vs MID range, refuel predictor, efficiency drift, grade comparison & heatmaps.",
        "default": True,
        "applies_to": "Both",
    },
    {
        "key": "battery_forecast",
        "label": "12V Self-Discharge Forecast",
        "group": "Telemetry",
        "description": "Estimates parked %/day drop and days until hitting the low-12V warning threshold.",
        "default": True,
        "applies_to": "Both",
    },
    {
        "key": "city_highway_split",
        "label": "City vs Highway Context",
        "group": "Telemetry",
        "description": "Auto-tags trips/cycles as City, Mixed, or Highway so traffic doesn't skew comparisons.",
        "default": True,
        "applies_to": "Both",
    },
    {
        "key": "parking_note",
        "label": "Offline Pillar Note & Timer",
        "group": "Automation",
        "description": "Basement parking spot note (e.g. B2 · Pillar 14) with optional meter countdown timer.",
        "default": True,
        "applies_to": "Both",
    },
    {
        "key": "receipt_parser",
        "label": "Receipt / UPI Text Parser",
        "group": "Automation",
        "description": "Paste fuel SMS, UPI payment text, or pump receipt copy to auto-fill Cost, L, ₹/L & Station.",
        "default": True,
        "applies_to": "Both",
    },
    {
        "key": "fastag_webhook",
        "label": "FASTag Toll Auto-Logger",
        "group": "Automation",
        "description": "Webhook endpoint + setup guide for iOS Shortcuts / MacroDroid toll SMS auto-import.",
        "default": True,
        "applies_to": "Both",
    },
    {
        "key": "trip_planner",
        "label": "Pre-Trip Range & Pump Planner",
        "group": "Ownership",
        "description": "Checks if current fuel covers a trip using real economy + finds pumps along the route.",
        "default": True,
        "applies_to": "Both",
    },
    {
        "key": "trip_split",
        "label": "Road-Trip Cost Split",
        "group": "Ownership",
        "description": "Splits fuel, FASTag tolls & other expenses by passengers with WhatsApp-ready share text.",
        "default": True,
        "applies_to": "Both",
    },
    {
        "key": "costs_tab",
        "label": "Costs & All-In TCO",
        "group": "Ownership",
        "description": "Tracks non-fuel costs, FASTag, wash, parking, service, income & all-in ₹/km.",
        "default": True,
        "applies_to": "Both",
    },
    {
        "key": "stations_tab",
        "label": "Petrol Stations & Nearby",
        "group": "Ownership",
        "description": "OSM nearby search, favorite pumps, price history & one-tap navigation.",
        "default": True,
        "applies_to": "Both",
    },
    {
        "key": "emergency_card",
        "label": "Offline Glovebox & Emergency Card",
        "group": "Safety & Care",
        "description": "Zero-signal Hyundai RSA, insurer helpline, policy #, ICE contact & blood group card.",
        "default": True,
        "applies_to": "Both",
    },
    {
        "key": "valet_guard",
        "label": "Valet / Service Center Guard",
        "group": "Safety & Care",
        "description": "Alerts on geofence exit, speed cap breach, or after-hours movement (0 extra wakes).",
        "default": True,
        "applies_to": "Both",
    },
    {
        "key": "service_brief",
        "label": "1-Tap Service Visit Brief",
        "group": "Safety & Care",
        "description": "Printable 1-page Hyundai service brief with odo trend, warnings, tyres & reminders.",
        "default": True,
        "applies_to": "Both",
    },
    {
        "key": "home_widget",
        "label": "Launcher Home Widget Sync",
        "group": "System",
        "description": "Controls native Android Home Widget sync status card and launcher telemetry updates.",
        "default": True,
        "applies_to": "Mobile",
    },
    {
        "key": "app_lock",
        "label": "Local Passcode Lock on Resume",
        "group": "System",
        "description": "Allows locking the mobile app after returning from background (>2 min idle).",
        "default": True,
        "applies_to": "Mobile",
    },
    {
        "key": "offsite_backups",
        "label": "Automated Off-Site Backups",
        "group": "System",
        "description": "Displays weekly GitHub Actions off-site backup status & download guide in Reports.",
        "default": True,
        "applies_to": "Web",
    },
    {
        "key": "report_center",
        "label": "Report Center (8 PDF/CSV Reports)",
        "group": "Ownership",
        "description": "Seller's Report, Custom Report, TCO + Depreciation, Trip Log PDF/CSV, Annual, Efficiency & Maintenance.",
        "default": True,
        "applies_to": "Both",
    },
    {
        "key": "route_planner",
        "label": "A→B Route Planner & Pumps",
        "group": "Ownership",
        "description": "OSRM driving route with ETA, real-world fuel needed, ₹ cost & petrol stations along the route ($0).",
        "default": True,
        "applies_to": "Both",
    },
    {
        "key": "geo_resilience",
        "label": "Resilient Geo, Mirrors & Dark Tiles",
        "group": "System",
        "description": "Free-only: persistent DB cache, Overpass mirror fallback, CartoDB Dark/Light tiles, and optional free-tier GEOAPIFY_API_KEY / LOCATIONIQ_API_KEY (no card). Needs Online maps ON.",
        "default": False,
        "applies_to": "Both",
    },
    {
        "key": "air_quality_compare",
        "label": "Outside AQI vs Cabin PM2.5",
        "group": "Telemetry",
        "description": "Zero-key Open-Meteo Air Quality comparison against your Venue cabin fine dust sensor. Needs Online maps ON.",
        "default": False,
        "applies_to": "Both",
    },
    {
        "key": "enhanced_routing",
        "label": "Free OpenRouteService Routing",
        "group": "Ownership",
        "description": "Free-only: optional free-tier ORS_API_KEY (no card) routing in Route Planner with zero-key OSRM fallback. Needs Online maps ON.",
        "default": False,
        "applies_to": "Both",
    },
    {
        "key": "receipt_ocr",
        "label": "Fuel Bill Photo OCR Auto-Fill",
        "group": "Automation",
        "description": "Free-only: scan petrol bill photos using free-tier GEMINI_API_KEY (AI Studio, no card) or OCR_SPACE_API_KEY free tier. Never auto-saves without review.",
        "default": False,
        "applies_to": "Both",
    },
    {
        "key": "expo_push_alerts",
        "label": "Native Expo Push Relay",
        "group": "System",
        "description": "Zero-key Expo Push relay endpoint (/api/push/register) for native lock-screen alerts alongside Telegram/webhooks.",
        "default": False,
        "applies_to": "Both",
    },
    {
        "key": "sentry_telemetry",
        "label": "Optional Sentry Error Tracking",
        "group": "System",
        "description": "Free-tier Sentry (no card): initializes sentry_sdk when SENTRY_DSN is set and package is installed, scrubbing VIN, tokens, and GPS coordinates.",
        "default": False,
        "applies_to": "Web",
    },
]

DEFAULT_FEATURE_FLAGS: Dict[str, bool] = {item["key"]: bool(item["default"]) for item in FEATURE_REGISTRY}
VALID_FEATURE_KEYS = set(DEFAULT_FEATURE_FLAGS.keys())


def normalize_flags(raw: Any) -> Dict[str, bool]:
    merged = dict(DEFAULT_FEATURE_FLAGS)
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k in VALID_FEATURE_KEYS and isinstance(v, bool):
                merged[k] = v
    return merged


def get_feature_flags(get_meta: Callable[[str, Any], Any]) -> Dict[str, bool]:
    return normalize_flags(get_meta("feature_flags", {}))


def get_feature_registry_with_state(get_meta: Callable[[str, Any], Any]) -> List[Dict[str, Any]]:
    state = get_feature_flags(get_meta)
    return [{**item, "enabled": state.get(item["key"], True)} for item in FEATURE_REGISTRY]
