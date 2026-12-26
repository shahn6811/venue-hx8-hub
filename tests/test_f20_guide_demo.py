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

    # Guide copy & onboarding modal view count accurate
    assert "all 12 views" in index_html
    assert not re.search(r'"[^"\n]*fuelio[^"\n]*"', guide_js, flags=re.IGNORECASE)
