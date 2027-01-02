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
        "description": "Free-only: persistent DB cache, Overpass mirror fallback, themed OpenStreetMap Dark/Light tiles (or native CartoDB Dark/Light when CARTO_BASEMAPS_API_KEY is set), and optional free-tier GEOAPIFY_API_KEY / LOCATIONIQ_API_KEY (no card). Needs Online maps ON.",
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
    # -------------------- India Connected-Car Suite (100% Free, Zero Paid APIs) --------------------
    {"key": "toll_trip_match", "label": "Door-to-Door Trip Cost (Fuel + Tolls)", "group": "India Suite", "description": "Matches logged FASTag toll debits to trips by timestamp to show true Fuel + Toll total.", "default": False, "applies_to": "Both"},
    {"key": "e20_breakeven", "label": "E20 vs. XP95 Break-Even Verdict", "group": "India Suite", "description": "Calculates required mileage gain to justify XP95/Power95 over regular/E20 and monthly ₹ delta.", "default": False, "applies_to": "Both"},
    {"key": "bunk_trust_tags", "label": "Trusted / COCO Bunk Tags", "group": "India Suite", "description": "Tag petrol pumps as Trusted, COCO, Highway Pit Stop, or Avoid across Stations & Fuel logs.", "default": False, "applies_to": "Both"},
    {"key": "india_doc_presets", "label": "Indian Paperwork Presets", "group": "India Suite", "description": "1-tap PUC (+6m/+12m), Insurance (IDV/NCB/Zero-Dep), and FASTag KYC presets in Glovebox.", "default": False, "applies_to": "Web"},
    {"key": "service_checklist", "label": "Pre-Service ASC & Pickup Checklist", "group": "India Suite", "description": "Interactive handover and pickup verification checklist for Hyundai ASC visits.", "default": False, "applies_to": "Web"},
    {"key": "wash_care_counter", "label": "Since Last Wash & Dust Counter", "group": "India Suite", "description": "Tracks km, days, trips, and high-PM2.5 spikes since your last Wash/Detailing cost entry.", "default": False, "applies_to": "Both"},
    {"key": "seasonal_coach", "label": "Seasonal Indian Care Coach", "group": "India Suite", "description": "Summer heat, monsoon wet, and winter smog care guidance using IST month + cached sensors.", "default": False, "applies_to": "Both"},
    {"key": "highway_corridors", "label": "Highway Corridor Profiles", "group": "India Suite", "description": "Groups repeat drives to compare average duration, km/L, and Fuel + Toll cost per corridor.", "default": False, "applies_to": "Both"},
    {"key": "asc_bill_auditor", "label": "ASC Bill Auditor (Estimate vs Actual)", "group": "India Suite", "description": "Tracks ASC quote vs final invoice, warranty/SOT flag, and flags >10% bill variance.", "default": False, "applies_to": "Web"},
    {"key": "fastag_wallet", "label": "FASTag Wallet & Low-Balance Guard", "group": "India Suite", "description": "Tracks estimated FASTag balance (Recharges − Tolls) from your costs log with anchor support.", "default": False, "applies_to": "Both"},
    {"key": "pump_blackbox", "label": "Traffic-Adjusted Pump Quality Alert", "group": "India Suite", "description": "Compares each burned tank against trips in the same city/mixed/highway speed context.", "default": False, "applies_to": "Web"},
    {"key": "resale_dossier", "label": "Verified Resale / Buyer Dossier", "group": "India Suite", "description": "Adds verified continuity, odo integrity, tyre & document health checks to Seller's Report PDF.", "default": False, "applies_to": "Web"},
    {"key": "trip_postcard", "label": "Shareable Road-Trip Postcard (PNG)", "group": "India Suite", "description": "Renders a WhatsApp/IG-ready PNG card of any trip locally on HTML5 canvas (Privacy-safe).", "default": False, "applies_to": "Web"},
    {"key": "arai_cab_gauge", "label": "ARAI Claim & Car-vs-Cab Gauge", "group": "India Suite", "description": "Compares real mileage vs ARAI claim and all-in ₹/km ownership cost vs local cab rate.", "default": False, "applies_to": "Both"},
    {"key": "driving_streaks", "label": "Driving Streaks & Fuel-Price Timing", "group": "India Suite", "description": "Highlights longest drive, best tank, quietest night run, top pump & 6-mo price range.", "default": False, "applies_to": "Both"},
    {"key": "breakdown_mode", "label": "One-Tap Roadside Breakdown Screen", "group": "India Suite", "description": "High-contrast offline emergency card with cached GPS, RSA, policy & ICE numbers (0 wakes).", "default": False, "applies_to": "Web"},
    {
        "key": "live_gps_locate",
        "label": "Manual Live GPS Locate Probe (Experimental)",
        "group": "Telemetry",
        "description": "Adds a manual-only Locate Car button calling GET /location (5m cooldown, 6/24h cap, 65% parked 12V floor, 0 auto-retries, circuit-breaks on 4xx/retCode=F). Never runs on cron or in the background.",
        "default": False,
        "applies_to": "Web",
    },
    {
        "key": "bluelink_remote_controls",
        "label": "Remote Car Controls (Lock / Engine / Climate / Lights)",
        "group": "Telemetry",
        "description": "Adds PIN-protected, cooldown-gated Hyundai Bluelink remote actions (Lock, Unlock, Start/Stop Engine with Climate/Defrost/Temp slider, Lights, Lights & Horn). Off by default; never runs automatically.",
        "default": False,
        "applies_to": "Web",
    },
    {
        "key": "work_trips",
        "label": "Work / Private Trip Tagging & Deduction",
        "group": "Ownership",
        "description": "Shows Work/Private filter chips, trip card quick-tag buttons, tag selector, and Work Mileage Deduction card. Off by default; keeps any previously saved tags intact.",
        "default": False,
        "applies_to": "Web",
    },
    {
        "key": "ai_assistant",
        "label": "AI Copilot (Ask AI Drawer)",
        "group": "System",
        "description": "Free-tier Gemini assistant with live vehicle context, proactive insights, streaming replies, and review-before-save draft actions. Never runs Wake/Remote commands.",
        "default": False,
        "applies_to": "Both",
    },
    {
        "key": "ui_v2_ia",
        "label": "Simplified Layout (IA v2)",
        "group": "System",
        "description": "Streamlined 5-pillar navigation (Now, Drives & Timeline, Fuel & Costs, Care, Around) + Reports/Flags utilities + 4 safe feature-flag presets + Follow Flag / Classic / v2 switcher. Data stays identical; switch back anytime.",
        "default": False,
        "applies_to": "Both",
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
