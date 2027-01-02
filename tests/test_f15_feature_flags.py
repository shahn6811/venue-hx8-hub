"""Comprehensive F-15 Feature Flags Registry tests."""

import app as hub_app
from db_manager import DatabaseManager
from features import FEATURE_REGISTRY, normalize_flags
from fuelio_store import FuelioStore
from telemetry_store import TelemetryStore
from vault_store import CarSuperAppStore


def test_f15_feature_flags_strict_bool_unknown_key_and_sync(tmp_path, monkeypatch):
    import telemetry_store as ts_mod
    monkeypatch.setattr(ts_mod, "LEGACY_DESKTOP_JSON_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(ts_mod, "LEGACY_JSONL_FILE", tmp_path / "missing.jsonl")
    db_path = tmp_path / "f15.db"
    ts = TelemetryStore(db_path)
    fs = FuelioStore(db_path)
    dm = DatabaseManager(db_path)
    vs = CarSuperAppStore(dm)
    monkeypatch.setattr(hub_app, "store", ts)
    monkeypatch.setattr(hub_app, "fuelio", fs)
    monkeypatch.setattr(hub_app, "db_mgr", dm)
    monkeypatch.setattr(hub_app, "vault", vs)
    client = hub_app.app.test_client()

    # Registry has 47 unique keys (20 core + 6 optional API + 16 India Suite + 1 remote controls + 1 live_gps_locate + 1 work_trips + 1 ui_v2_ia + 1 ai_assistant)
    assert len(FEATURE_REGISTRY) == 47
    assert len({x["key"] for x in FEATURE_REGISTRY}) == 47
    opt_keys = {
        "geo_resilience", "air_quality_compare", "enhanced_routing", "receipt_ocr", "expo_push_alerts", "sentry_telemetry",
        "toll_trip_match", "e20_breakeven", "bunk_trust_tags", "india_doc_presets", "service_checklist", "wash_care_counter",
        "seasonal_coach", "highway_corridors", "asc_bill_auditor", "fastag_wallet", "pump_blackbox", "resale_dossier",
        "trip_postcard", "arai_cab_gauge", "driving_streaks", "breakdown_mode", "live_gps_locate", "bluelink_remote_controls", "work_trips", "ui_v2_ia", "ai_assistant",
    }
    defaults = {x["key"]: x["default"] for x in FEATURE_REGISTRY}
    assert all(defaults[k] is False for k in opt_keys)

    # String "false" must NOT be coerced to True via bool("false")
    assert normalize_flags({"smart_insights": "false"})["smart_insights"] is True
    assert client.post("/api/features", json={"key": "smart_insights", "enabled": "false"}).status_code == 400
    assert client.post("/api/features", json={"flags": {"smart_insights": "false"}}).status_code == 400
    assert client.post("/api/features", json={"key": "nonexistent_flag", "enabled": False}).status_code == 400

    # Valid toggle persists across GET /api/features and /api/dashboard
    r_off = client.post("/api/features", json={"key": "smart_insights", "enabled": False})
    assert r_off.status_code == 200
    assert r_off.get_json()["flags"]["smart_insights"] is False
    assert client.get("/api/features").get_json()["flags"]["smart_insights"] is False
    assert client.get("/api/dashboard").get_json()["feature_flags"]["smart_insights"] is False

    # Re-enable via batch flags dict
    r_on = client.post("/api/features", json={"flags": {"smart_insights": True}})
    assert r_on.status_code == 200
    assert r_on.get_json()["flags"]["smart_insights"] is True


def test_ui_v2_ia_presets_css_tokens_and_alignment():
    from pathlib import Path
    import re

    root = Path(__file__).resolve().parent.parent
    styles = (root / "static" / "css" / "styles.css").read_text(encoding="utf-8")
    index_html = (root / "templates" / "index.html").read_text(encoding="utf-8")
    app_js = (root / "static" / "js" / "app.js").read_text(encoding="utf-8")
    features_js = (root / "static" / "js" / "features.js").read_text(encoding="utf-8")

    # v2 CSS rules must only use defined theme tokens (--muted, --border-accent)
    v2_css = styles.split("/* Simplified Layout (IA v2)", 1)[1]
    assert "--text-muted" not in v2_css
    assert "--accent-border" not in v2_css

    # Pre-paint v2 script + Follow Flag switcher + accurate 12 views copy + Timeline under Drives
    assert 'classList.add("ui-v2")' in index_html
    assert 'id="setUiModeFollowBtn"' in index_html
    assert 'id="drawerUiModeBtn"' in index_html
    assert "Classic (11 tabs)" not in index_html
    assert "Classic (11 tabs)" not in app_js
    assert "Classic (12 views)" in index_html
    assert 'id: "drives", parent: "journeys"' in app_js
    assert 'tab: "timeline"' in app_js.split("V2_PILLAR_GROUPS", 1)[1].split("];", 1)[0]

    # Jio-bp regex must precede BPCL /\bbp\b/
    assert app_js.index("jio[\\s-]*bp") < app_js.index("\\bbp\\b")

    # Every key in PRESET_POWER_ON must exist in FEATURE_REGISTRY and exclude sensitive flags
    reg_keys = {item["key"] for item in FEATURE_REGISTRY}
    power_block = features_js.split("const PRESET_ESSENTIAL_ON", 1)[1].split("const PRESET_MANAGED_KEYS", 1)[0]
    preset_keys = set(re.findall(r'"([a-z0-9_]+)"', power_block))
    assert preset_keys and preset_keys.issubset(reg_keys)
    for sensitive in ("bluelink_remote_controls", "hybrid_gps", "external_location", "sentry_telemetry", "ui_v2_ia"):
        assert sensitive not in preset_keys, f"Sensitive flag {sensitive} must stay out of 1-click presets"
