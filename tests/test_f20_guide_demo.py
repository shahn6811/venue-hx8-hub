"""Comprehensive F-20 Interactive Guide & Buyer Demo Mode parity tests."""

from pathlib import Path
import re

from features import FEATURE_REGISTRY


def test_f20_demo_mode_flag_parity_and_no_fuelio_badge():
    root = Path(__file__).resolve().parent.parent
    demo_js = (root / "static" / "js" / "demo-mode.js").read_text(encoding="utf-8")
    guide_js = (root / "static" / "js" / "guide.js").read_text(encoding="utf-8")
    index_html = (root / "templates" / "index.html").read_text(encoding="utf-8")

    # Every backend FEATURE_REGISTRY key must exist in Demo Mode's feature_registry
    for item in FEATURE_REGISTRY:
        assert f'key: "{item["key"]}"' in demo_js, f"Demo Mode missing flag {item['key']}"

    # No user-facing source: "fuelio" badge in Demo Mode trips
    assert 'source: "fuelio"' not in demo_js
    assert 'uid: "fuelio:' not in demo_js

    # Guide copy & onboarding modal view count accurate; no stale formulas
    assert "all 12 views" in index_html
    assert not re.search(r'"[^"\n]*fuelio[^"\n]*"', guide_js, flags=re.IGNORECASE)
    assert "avg_price_per_l / (sum(cycle_km)" not in guide_js
    assert "date + ':' + amount + ':' + lowercase(plaza))[:16]" not in guide_js
    assert "sum(cycle_spend) / sum(cycle_km)" in guide_js
    assert "txn_ref" in guide_js

    # Settings HTML bounds match telemetry_store bounds verbatim
    expected_bounds = {
        "setTankCap": ("20", "120"),
        "setJourneyGap": ("5", "120"),
        "setRefuelJump": ("4", "50"),
        "setLow12v": ("40", "90"),
        "setDustAlert": ("30", "500"),
        "setMergeStop": ("0", "15"),
        "setBudget": ("0", "500000"),
        "setWorkRate": ("0", "200"),
    }
    for el_id, (lo, hi) in expected_bounds.items():
        m = re.search(rf'id="{el_id}"[^>]*min="([^"]+)"[^>]*max="([^"]+)"', index_html)
        assert m is not None, f"Missing min/max on {el_id}"
        assert (m.group(1), m.group(2)) == (lo, hi), f"Mismatch on {el_id}: {m.groups()} != {(lo, hi)}"


def test_f20_settings_rejects_non_finite_values(tmp_path, monkeypatch):
    import pytest
    import telemetry_store as ts_mod

    monkeypatch.setattr(ts_mod, "LEGACY_DESKTOP_JSON_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(ts_mod, "LEGACY_JSONL_FILE", tmp_path / "missing.jsonl")
    ts = ts_mod.TelemetryStore(tmp_path / "s.db")
    for bad in ({"tank_capacity_l": "nan"}, {"monthly_budget_inr": "inf"}, {"journey_gap_min": float("inf")}):
        with pytest.raises(ValueError, match="finite"):
            ts.update_settings(bad)
