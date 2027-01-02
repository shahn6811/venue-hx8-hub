"""Unit & API tests for Venue HX8 AI Copilot (100% mocked — zero live Gemini calls)."""

import json
import urllib.error

import ai_assistant as ai
import app as hub_app


def _sample_dashboard():
    return {
        "active_vehicle_id": 1,
        "active_period": "all",
        "latest": {
            "activity": "parked",
            "vehicle_time": "2027-01-02 15:08:40",
            "location_time": "2027-01-02 15:06:02",
            "odometer_km": 3498.9,
            "fuel_pct": 39,
            "fuel_pct_smoothed": 39,
            "range_km": 244,
            "battery_12v_pct": 72,
            "all_locked": True,
            "doors_ok": True,
            "any_window_open": False,
            "hood_open": False,
            "trunk_open": False,
            "sunroof_open": False,
            "fine_dust": 42,
            "lat": 25.419544,
            "lon": 83.672846,
            "vin": "MALC1234567890SECRET",
        },
        "poller": {"wake_budget_remaining_24h": 4},
        "analytics": {
            "alerts": [{"level": "warning", "title": "Low 12V", "detail": "Battery at 72%"}],
            "fuel_remaining_l_est": 17.6,
            "parked_drain_per_day_pct": 5.5,
            "maintenance": [{"item_name": "Engine oil", "remaining_km": 6500, "status": "ok"}],
        },
        "fuelio": {
            "vehicles": [{"id": 1, "name": "Hyundai Venue UP61AB1234"}],
            "stats": {
                "weighted_avg_kml": 9.17,
                "best_kml": 11.29,
                "worst_kml": 7.17,
                "last_kml": 9.85,
                "fuel_cost_per_km": 11.52,
                "tco_per_km": 11.52,
                "last_fuel_price": 101.95,
                "last_fuel_type": "95 E20",
                "total_fuel_spend": 36184.41,
                "total_other_expense": 0,
                "fill_count": 11,
                "all_trips_count": 60,
                "all_trips_dist_km": 915.6,
            },
            "refuels": [
                {
                    "event_time": "2026-12-14 22:26:00",
                    "odometer_km": 3224,
                    "liters_actual": 25.01,
                    "cost_inr": 2549.76,
                    "price_per_l": 101.95,
                    "fuel_type": "95 E20",
                    "full_tank": 1,
                    "computed_kml": 9.85,
                    "station": "HPCL Secret Station Name",
                    "lat": 25.41,
                    "lon": 83.67,
                }
            ],
            "trips": [
                {
                    "id": 101,
                    "title": "Venue Drive #30",
                    "source": "bluelink",
                    "quality": "verified",
                    "start_time": "2027-01-02 12:41:59",
                    "distance_km": 4.4,
                    "duration_min": 23.3,
                    "avg_speed_kmh": 11.3,
                    "max_speed_kmh": 29.2,
                    "trip_avg_kml": 7.2,
                    "trip_cost": 48.93,
                    "start_lat": 25.41,
                    "start_lon": 83.67,
                },
                {
                    "id": 100,
                    "title": "Venue Drive #29",
                    "source": "bluelink",
                    "quality": "verified",
                    "start_time": "2027-01-02 12:31:09",
                    "distance_km": 1.3,
                    "duration_min": 7.7,
                    "avg_speed_kmh": 10.1,
                    "max_speed_kmh": 2.8,
                    "trip_avg_kml": 6.5,
                    "trip_cost": 14.46,
                },
            ],
            "reminders": [
                {"title": "PUC Renewal", "status": "due_soon", "remaining_days": 5, "notes": "Call 9876543210"},
            ],
        },
        "smart": {
            "range_check": {"real_world_range_km": 161},
            "battery_forecast": {"drain_per_day_pct": 5.5, "days_to_warn": 1.2},
            "budget": {"budget_inr": 10000, "spent_inr": 8500, "used_pct": 85, "early_month": False},
            "efficiency_drift": {"delta_pct": -12.4},
            "fetch_audit": {"gps_lag_vs_vehicle_min": 2.6},
        },
        "india": {"e20_breakeven": {"verdict": "XP95 needs +6% km/L to break even"}},
        "documents": [],
    }


def test_privacy_scrubbing_and_proactive_insights():
    dash = _sample_dashboard()
    ctx = ai.build_live_context(dash, {"active_tab": "fuel", "privacy_mode": True, "selected_trip_id": 101})
    dump = json.dumps(ctx)
    assert "MALC1234567890SECRET" not in dump
    assert "UP61AB1234" not in dump
    assert "25.419544" not in dump
    assert "83.672846" not in dump
    assert "HPCL Secret Station Name" not in dump
    assert ctx["ui_context"]["active_tab"] == "fuel"
    assert ctx["selected_trip"]["id"] == 101

    cards = ai.compute_proactive_insights(dash)
    assert len(cards) >= 3 and len(cards) <= 4
    titles = " ".join(c["title"] for c in cards)
    assert "Low 12V" in titles or "12V" in titles
    assert "Fuel Budget Pace" in titles


def test_tool_calling_stream_and_draft_actions():
    dash = _sample_dashboard()
    calls = {"n": 0}

    def fake_sse(model, key, body):
        calls["n"] += 1
        if calls["n"] == 1:
            yield {
                "candidates": [{
                    "content": {
                        "parts": [
                            {"functionCall": {"name": "plan_trip_range", "args": {"distance_km": 150}}},
                            {"functionCall": {"name": "draft_fuel_log", "args": {"cost_inr": 2000, "liters_actual": 19.6, "fuel_type": "95 E20"}}},
                        ]
                    }
                }]
            }
        else:
            # Verify tool response was fed back cleanly in round 2
            last_parts = body["contents"][-1]["parts"]
            assert any(p.get("functionResponse", {}).get("name") == "plan_trip_range" for p in last_parts)
            yield {"candidates": [{"content": {"parts": [{"text": "Your tank covers "}]}}]}
            yield {"candidates": [{"content": {"parts": [{"text": "150 km? Tight."}]}}]}

    events = list(ai.stream_chat_events("Can I drive 150 km and draft ₹2000 fill?", [], dash, {"privacy_mode": False}, sse_fn=fake_sse))
    names = [e[0] for e in events]
    assert "status" in names and "action" in names and "delta" in names and names[-1] == "done"
    action = next(p for n, p in events if n == "action")
    assert action["kind"] == "draft_fuel_log" and action["payload"]["cost_inr"] == 2000.0
    done = events[-1][1]
    assert done["response"] == "Your tank covers 150 km? Tight."
    assert set(done["tools_used"]) == {"plan_trip_range", "draft_fuel_log"}


def test_model_fallback_on_429_and_hard_safety_exclusion(monkeypatch):
    dash = _sample_dashboard()
    # Hard safety rule: no wake / locate / remote control tools exposed!
    declared = {d["name"] for d in ai._TOOL_DECLARATIONS}
    for forbidden in ("wake_car", "locate_car", "lock", "unlock", "start_engine", "stop_engine"):
        assert forbidden not in declared

    seen_models = []

    def fallback_sse(model, key, body):
        seen_models.append(model)
        if len(seen_models) == 1:
            raise urllib.error.HTTPError("https://invalid", 429, "Too Many Requests", {}, None)
        yield {"candidates": [{"content": {"parts": [{"text": "Fallback worked."}]}}]}

    monkeypatch.setenv("GEMINI_API_KEY", "test-key-synthetic")
    status, body = ai.run_chat_json("hello", [], dash, {}, sse_fn=fallback_sse)
    assert status == 200 and body["response"] == "Fallback worked."
    assert len(seen_models) == 2 and seen_models[0] != seen_models[1]


def test_ai_api_endpoints_flag_unconfigured_ratelimit_and_sse(monkeypatch):
    ai.reset_rate_limits()
    c = hub_app.app.test_client()

    # 1. Disabled flag -> 403
    monkeypatch.setattr(hub_app, "get_feature_flags", lambda *_: {"ai_assistant": False})
    assert c.get("/api/ai/insights").status_code == 403
    assert c.post("/api/ai/chat", json={"message": "hi"}).status_code == 403

    # 2. Enabled flag, no key -> insights 200 (configured=False), chat 503
    monkeypatch.setattr(hub_app, "get_feature_flags", lambda *_: {"ai_assistant": True})
    monkeypatch.setattr(hub_app, "_build_dashboard", lambda **kw: _sample_dashboard())
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    r_ins = c.get("/api/ai/insights")
    assert r_ins.status_code == 200 and r_ins.get_json()["configured"] is False
    assert len(r_ins.get_json()["insights"]) >= 1
    assert c.post("/api/ai/chat", json={"message": "hi"}).status_code == 503

    # 3. Configured -> JSON mode + SSE mode work cleanly
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-test-key")
    fake_stream = lambda *a, **kw: iter([("delta", {"text": "Hi "}), ("delta", {"text": "owner!"}), ("done", {"ok": True, "response": "Hi owner!", "actions": [], "tools_used": [], "model": "gemini-3.5-flash-lite", "elapsed_s": 0.2})])
    monkeypatch.setattr(ai, "stream_chat_events", fake_stream)
    monkeypatch.setattr(hub_app, "stream_chat_events", fake_stream)
    r_json = c.post("/api/ai/chat", json={"message": "status?", "stream": False})
    assert r_json.status_code == 200 and r_json.get_json()["response"] == "Hi owner!"

    r_sse = c.post("/api/ai/chat", json={"message": "status?", "stream": True})
    assert r_sse.status_code == 200 and "text/event-stream" in r_sse.content_type
    txt = r_sse.get_data(as_text=True)
    assert "event: delta" in txt and "event: done" in txt

    # 4. Rate limit kicks in cleanly after 20 calls
    ai.reset_rate_limits()
    monkeypatch.setattr(ai, "check_ai_rate_limit", lambda *a, **kw: (False, 45))
    monkeypatch.setattr(hub_app, "check_ai_rate_limit", lambda *a, **kw: (False, 45))
    assert c.post("/api/ai/chat", json={"message": "spam"}).status_code == 429


def test_model_404_discovers_live_models_and_redacts_error_detail(monkeypatch):
    import io
    ai.reset_model_cache()
    dash = _sample_dashboard()
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-synthetic")
    seen = []

    def all_404_then_discovered(model, key, body):
        seen.append(model)
        if model != "gemini-next-flash":
            payload = json.dumps({"error": {"message": "Model retired key=SECRET123 AIzaFakeKeyValue123456"}}).encode("utf-8")
            raise urllib.error.HTTPError("https://invalid", 404, "Not Found", {}, io.BytesIO(payload))
        yield {"candidates": [{"content": {"parts": [{"text": "Recovered via discovery."}]}}]}

    status, body = ai.run_chat_json(
        "hello",
        [],
        dash,
        {},
        sse_fn=all_404_then_discovered,
        discover_fn=lambda key: ["gemini-next-flash"],
    )
    assert status == 200 and body["response"] == "Recovered via discovery."
    assert body["model"] == "gemini-next-flash"
    assert "gemini-next-flash" in seen

    def always_404(model, key, body):
        payload = json.dumps({"error": {"message": "Model not found key=LEAK999 AIzaSySecretToken99999"}}).encode("utf-8")
        raise urllib.error.HTTPError("https://invalid", 404, "Not Found", {}, io.BytesIO(payload))

    st_err, err_body = ai.run_chat_json("hello", [], dash, {}, sse_fn=always_404, discover_fn=lambda key: [])
    assert st_err == 502
    assert "HTTP 404" in err_body["error"] and "Model not found" in err_body["error"]
    assert "LEAK999" not in err_body["error"] and "AIzaSySecretToken99999" not in err_body["error"]


def test_model_picker_endpoint_selection_and_validation(monkeypatch):
    import pytest
    ai.reset_model_cache()
    ai.reset_rate_limits()
    dash = _sample_dashboard()
    c = hub_app.app.test_client()

    # Flag OFF -> 403
    monkeypatch.setattr(hub_app, "get_feature_flags", lambda *_: {"ai_assistant": False})
    assert c.get("/api/ai/models").status_code == 403

    # Flag ON -> returns defaults + live discovered models (incl. gemini-helium / gemini-4-hydrogen)
    monkeypatch.setattr(hub_app, "get_feature_flags", lambda *_: {"ai_assistant": True})
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-synthetic")
    monkeypatch.setattr(
        ai,
        "discover_gemini_model_details",
        lambda key: [
            {"id": "gemini-3.5-flash-lite", "label": "Gemini 3.5 Flash Lite"},
            {"id": "gemini-helium", "label": "Gemini Helium"},
            {"id": "gemini-4-hydrogen", "label": "Gemini 4 Hydrogen"},
        ],
    )
    r = c.get("/api/ai/models")
    assert r.status_code == 200
    ids = [m["id"] for m in r.get_json()["models"]]
    assert "gemini-3.5-flash-lite" in ids and "gemini-helium" in ids and "gemini-4-hydrogen" in ids

    # Malformed or excluded non-chat model rejected with 400 / ValueError
    assert c.post("/api/ai/chat", json={"message": "hi", "model": "../../evil"}).status_code == 400
    assert c.post("/api/ai/chat", json={"message": "hi", "model": "gemini-3.8-flash-tts"}).status_code == 400
    with pytest.raises(ValueError):
        ai.sanitize_model_id("gemini-3.8-flash-image")

    # Preferred model tried first, then falls back cleanly on 429
    seen = []

    def prefer_then_429(model, key, body):
        seen.append(model)
        if model == "gemini-helium":
            raise urllib.error.HTTPError("https://invalid", 429, "Too Many Requests", {}, None)
        yield {"candidates": [{"content": {"parts": [{"text": "Fallback ok."}]}}]}

    st, body = ai.run_chat_json("hi", [], dash, {}, preferred_model="gemini-helium", sse_fn=prefer_then_429)
    assert st == 200 and body["response"] == "Fallback ok."
    assert seen[0] == "gemini-helium" and len(seen) >= 2


def test_multi_provider_groq_openrouter_free_guard_and_sse_tools(monkeypatch):
    import io
    import pytest

    ai.reset_model_cache()
    ai.reset_rate_limits()
    dash = _sample_dashboard()

    # 1. OpenRouter strictly requires :free suffix (prevents accidental paid usage)
    assert ai.sanitize_model_id("groq:llama-3.3-70b-versatile") == "groq:llama-3.3-70b-versatile"
    assert ai.sanitize_model_id("openrouter:meta-llama/llama-3.3-70b-instruct:free") == "openrouter:meta-llama/llama-3.3-70b-instruct:free"
    with pytest.raises(ValueError):
        ai.sanitize_model_id("openrouter:openai/gpt-4o")
    with pytest.raises(ValueError):
        ai.sanitize_model_id("groq:whisper-large-v3")

    # 2. Key redaction covers Groq (gsk_...) and OpenRouter (sk-or-...)
    err_payload = json.dumps({"error": {"message": "Bad key gsk_supersecret12345 sk-or-v1-secret98765"}}).encode("utf-8")
    err = urllib.error.HTTPError("https://invalid", 401, "Unauthorized", {}, io.BytesIO(err_payload))
    detail = ai._read_http_error_detail(err)
    assert "gsk_supersecret12345" not in detail and "sk-or-v1-secret98765" not in detail

    # 3. OpenAI-compatible SSE chunk assembly (streamed text + chunked tool_calls)
    sse_lines = [
        b'data: {"choices":[{"delta":{"content":"Checking "}}]}\n',
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"plan_trip_","arguments":"{\\"distance_"}}]}}]}\n',
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"range","arguments":"km\\":120}"}}]}}]}\n',
        b'data: [DONE]\n',
    ]

    class _FakeSSE:
        def __enter__(self):
            return iter(sse_lines)
        def __exit__(self, *a):
            return False

    captured = {}

    def fake_urlopen(req, timeout=35.0):
        captured["url"] = req.full_url
        captured["ua"] = req.get_header("User-agent")
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return _FakeSSE()

    monkeypatch.setattr(ai.urllib.request, "urlopen", fake_urlopen)
    chunks = list(ai._stream_openai_compat_sse(
        "groq",
        "groq:llama-3.3-70b-versatile",
        "gsk_test",
        {"contents": [{"role": "user", "parts": [{"text": "120 km?"}]}]},
    ))
    assert captured["url"] == "https://api.groq.com/openai/v1/chat/completions"
    assert captured["ua"] == "VenueHX8Hub/1.0"
    assert captured["body"]["model"] == "llama-3.3-70b-versatile"
    assert captured["body"]["tools"][0]["function"]["parameters"]["type"] == "object"
    assert chunks[0]["candidates"][0]["content"]["parts"][0]["text"] == "Checking "
    fc = chunks[1]["candidates"][0]["content"]["parts"][0]["functionCall"]
    assert fc == {"name": "plan_trip_range", "args": {"distance_km": 120}}

    # 4. Cross-provider fallback chain: Gemini 429 -> Groq 429 -> OpenRouter :free 200
    monkeypatch.setenv("GEMINI_API_KEY", "test-gem")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    listed = ai.list_available_models(
        discover_details_fn=lambda k: [{"id": "gemini-3.5-flash-lite", "label": "Gemini 3.5 Flash Lite"}],
        discover_groq_fn=lambda k: [{"id": "groq:llama-3.3-70b-versatile", "label": "Groq · Llama 3.3 70B", "provider": "groq"}],
        discover_openrouter_fn=lambda k: [{"id": "openrouter:meta-llama/llama-3.3-70b-instruct:free", "label": "OpenRouter · Llama 3.3 70B (free)", "provider": "openrouter"}],
    )
    provs = {m["provider"] for m in listed["models"]}
    assert provs == {"gemini", "groq", "openrouter"}

    seen_chain = []

    def cross_fallback(model, key, body):
        seen_chain.append(model)
        if not model.startswith("openrouter:"):
            raise urllib.error.HTTPError("https://invalid", 429, "Rate limit", {}, None)
        yield {"candidates": [{"content": {"parts": [{"text": "OpenRouter saved the day."}]}}]}

    st, res = ai.run_chat_json("hello", [], dash, {}, sse_fn=cross_fallback)
    assert st == 200 and res["response"] == "OpenRouter saved the day."
    assert res["model"].startswith("openrouter:")
    assert any(m.startswith("gemini-") for m in seen_chain)
    assert any(m.startswith("groq:") for m in seen_chain)


def test_discover_ranks_helium_and_hydrogen_above_preview_flash(monkeypatch):
    ai.reset_model_cache()
    models_payload = {
        "models": [
            {"name": f"models/gemini-2.5-flash-preview-0{i}", "displayName": f"Flash P{i}", "supportedGenerationMethods": ["generateContent"]}
            for i in range(1, 10)
        ] + [
            {"name": f"models/gemini-3.{i}-flash", "displayName": f"Gemini 3.{i} Flash", "supportedGenerationMethods": ["generateContent"]}
            for i in range(1, 6)
        ] + [
            {"name": "models/gemini-helium", "displayName": "Gemini Helium", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-4-hydrogen", "displayName": "Gemini 4 Hydrogen", "supportedGenerationMethods": ["generateContent"]},
        ]
    }

    class _FakeResp:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def read(self, _n=-1):
            return json.dumps(models_payload).encode("utf-8")

    monkeypatch.setattr(ai.urllib.request, "urlopen", lambda req, timeout=10.0: _FakeResp())
    found = [d["id"] for d in ai.discover_gemini_model_details("test-gem-key")]
    assert "gemini-helium" in found and "gemini-4-hydrogen" in found
    assert set(found[:2]) == {"gemini-helium", "gemini-4-hydrogen"}
