# Venue HX8 Hub — Phase 0 System Inventory

**Recorded:** 2026-12-31T23:06 IST  
**Audit Branch (Web):** `audit/vehicle-hardening` (created from `feat/ui-v2-ia` at `effbf4e7cb7c3cfa4ed2034e44c66094d0146975`; working tree clean at baseline)  
**Companion Repo (Android / Android Auto):** `feat/android-ui-v2-ia` at `db7c08cf5b8c0f07cba467eb0ebb00e315af58d8` (working tree clean; not branched yet during Phase 0)

## 1. Architecture & Tech Stack
- **Backend (`venue-ccs2-telemetry`):** Python 3.14.4, Flask, SQLite (WAL) / optional Turso (`turso_adapter.py`, required when `VERCEL=1`), `hyundai_kia_connect_api` for Bluelink India CCS2, deployed via Vercel (`vercel.json`, `regions: ["bom1"]`, `maxDuration: 60`).
- **Frontend Web PWA:** Vanilla ES modules (`static/js/*.js`, 20 modules), Jinja templates (`templates/index.html`, `login.html`, `phone_gps.html`), Service Worker (`static/sw.js`), Leaflet/Chart.js vendored under `static/vendor/`.
- **Mobile & Auto (`venue-hx8-mobile`):** Expo SDK 58 / React Native 0.88.2 / TypeScript 5.8, native Android Auto Kotlin templates (`native-templates/android-auto/`).

## 2. Environment & Safety Boundary (Proven Isolated)
- Real credential env var **names** detected on host (values never read/printed): `BLUELINK_BRAND`, `BLUELINK_PASSWORD`, `BLUELINK_PIN`, `BLUELINK_REGION`, `BLUELINK_USERNAME`.
- **Critical isolation gap discovered (`FIND-001`):** `bluelink_client.py:42-52` and `notifier.py:32-41` fall through to Windows `HKCU\Environment` via `winreg` even when `os.environ` is stripped. `tests/conftest.py` did not block `winreg`, outbound sockets, or strip `GEMINI_*`, `OCR_*`, `ORS_*`, `GEOAPIFY_*`, `LOCATIONIQ_*`, `CARTO_*`, `SENTRY_*`, `NTFY_*`, `EXTERNAL_*`, `VENUE_*`.
- **Audit Harness Guard (`scratch/audit_guard.py`):**
  - Strips all sensitive env var prefixes + `VERCEL`.
  - Sets `TELEMETRY_DATA_DIR` to disposable temp dir, `VENUE_DISABLE_POLLER=1`, disables desktop legacy file imports.
  - Blocks all non-loopback `socket.connect` / `connect_ex` / `create_connection`.
  - Replaces `bluelink_client.winreg` and `notifier.winreg` with blocking stubs.
  - Self-test (`EV-001`): `tcp_blocked=true`, `bluelink_reg_blocked=true`, `notifier_reg_blocked=true`.
  - Full pytest run (`EV-002`): `attempted_connections=0`, `blocked_connections=0`, `winreg_blocked=1283`, `simulated_provider_ops=0`.

## 3. Reconciled Surface Counts

### A. Implementation Surfaces (Web Backend)
- **Flask decorators in `app.py`:** 121 total (`@app.before_request` x2, `@app.after_request` x1, `@app.errorhandler` x2, **116 route registrations** across `/`, `/login`, `/logout`, `/phone-gps`, `/manifest.webmanifest`, `/sw.js`, `/favicon.ico`, and `/api/*`).
- **Database tables:** 29 `CREATE TABLE` statements across `db_manager.py` (9), `telemetry_store.py` (11), `fuelio_store.py` (9), plus 1 lazy runtime table `external_api_cache` created in `app.py:126,149` (discrepancy `DISC-001`: not registered in `db_manager.py` schema migrations).
- **Feature Registry:** 44 flags (`features.py`).
- **Background jobs / workflows:** `poller.py` (`AdaptivePoller` daemon thread, disabled when `VENUE_DISABLE_POLLER=1` or `VERCEL=1`), backup rotation thread (`app.py:323`), `.github/workflows/ci.yml`, `cloud_poll.yml`, `weekly_backup.yml`.
- **External boundaries:** Bluelink CCS2 (`bluelink_client.py`), Open-Meteo weather/AQI, OSM Overpass/Nominatim, OSRM/ORS (`api.heigit.org`), Geoapify/LocationIQ, CartoDB tiles, Gemini/OCR.space, Telegram Bot API, `ntfy.sh`/Discord/JSON webhooks, Expo Push API, optional Sentry SDK, Turso HTTP Hrana.

### B. Customer Surfaces (Web + Android)
- **Web views (12 tabs):** `overview` (Now), `timeline`, `smart`, `fuel`, `journeys` (Drives), `costs`, `stations` (Around), `vault` (Glovebox & Tyres), `health`, `reports`, `features`, `guide`, plus `/login`, `/phone-gps`, `/static/offline.html`.
- **Web overlays/modals:** Wake confirm, Remote controls, Settings (multi-pane + Layout Mode), Onboarding/Demo, Trash/Undo, Command Palette (`Ctrl+K`), Shortcuts (`?`), Breakdown SOS, Postcard PNG, Refuel/Cost/Trip/Doc/Tyre/Reminder/Station/Vehicle/Geofence sheets, Mobile More Drawer, Quick-Action FAB.
- **Web JS modules (20):** `app.js` (409 KB), `charts.js`, `core.js`, `demo-mode.js`, `features.js`, `guide.js`, `hybrid-map.js`, `hybrid.js`, `icons.js`, `india-features.js`, `maps.js`, `offline-pack.js`, `offline-page.js`, `offline-queue.js`, `pwa.js`, `session-lock.js`, `theme.js`, `timeline.js`, `trip-detector.js`, `ui-shell.js`.
- **Android screens (17) + components (9) + native Auto templates.**

### C. Inventory Discrepancies & Stale Docs
- **`DISC-001`:** `external_api_cache` table created lazily in `app.py:126,149` outside `db_manager.py` migrations.
- **`DISC-002`:** `README.md` is severely outdated (describes v2, `EXTERNAL_TELEMETRY_URL`, `>= +12%` refuel jump, `Sleep 1`, omits Turso/Vercel/auth/remote/v3.3 features).
- **`DISC-003`:** `.github/workflows/ci.yml:21` names step `"Setup Python 3.12"` while installing `python-version: "3.13"`.
- **`DISC-004`:** `config.py:46-47` hardcodes Windows Desktop absolute paths for legacy imports (`C:\Users\Administrator\Desktop\...`).
- **`DISC-005`:** Authoritative 12V **hard wake-lockout floor** and **daily wake budget** are **missing** from `config.py`, `poller.py`, `telemetry_store.py`, and `app.py`. Only `low_12v_alert_pct` (default `75`, alert threshold, bounds 40–90) and `force_cooldown_s` (default `120`, bounds 30–900) exist.
- **`DISC-006`:** Internal legacy identifier `fuelio` remains in DB/routes/JS property names (permissible compatibility contract); 0 customer-facing `"Fuelio"` visible labels found in HTML/RN text scan (full DOM/export check pending Phase 10).
- **`DISC-007`:** `tests/test_app.py` (4 tests) failed in baseline under isolated temp dir due to `fuelio_import_seed.csv` auto-import throwing `Fill 1: Volume exceeds tank capacity.` — under immediate Phase 0/6 investigation.

## 4. Exclusions & Justifications
- **Live Bluelink / vehicle traffic:** Excluded by mandatory safety boundary (zero live requests, zero `force: true` to live endpoints).
- **Live external API calls (OSM, OSRM, Open-Meteo, Gemini, OCR.space, Telegram, ntfy, Expo Push, Sentry, Turso cloud):** Excluded; exercised via local fakes/doubles only.
- **Physical Android Auto head-unit & live FCM APK push delivery:** Outside local safe environment; JVM parity tests + Node suites cover projection/policy contracts.
- **Production `data/telemetry.db` & `data/fuelio_import_seed.csv` contents:** Excluded from inspection/logging/modification to protect real personal data.
