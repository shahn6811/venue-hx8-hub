# Venue HX8 Hub (v3.3.0)

Privacy-first, free-API-only connected-car cockpit and ownership hub for the Hyundai Venue HX8 in India. Built with Flask, SQLite/Turso, and a responsive offline-capable PWA (paired with the companion Android / Android Auto app in `venue-hx8-mobile`).

## Highlights
- **Cached-Only Telemetry Polling:** Reads Hyundai Bluelink cached cloud state (`force: false`) via local adaptive polling or cloud scheduler (`cron-job.org`), without waking the car in the background.
- **Server-Enforced 12V Safety Policy:** Manual `Wake Car` and remote `start_engine` are hard-blocked below **`65%`** 12V (no override). Manual wakes are capped atomically at **`6` per 24h**. Missing or stale (`> 24h`) 12V readings require an explicit `override_stale_12v: true` confirmation. `Lock` and cached `Refresh` remain available.
- **Full Ownership Logs:** Weighted tank-to-tank fuel log (partial/missed fill math, receipt photo/PDF OCR via free Gemini/OCR.space, SMS/UPI parser), trip log (Bluelink, manual, optional hybrid GPS, sparse poll-gap recovery, GPX/JSON export), non-fuel costs, FASTag webhook & wallet, Glovebox documents, tyre logs, maintenance forecasts, and reminders.
- **India Smart Insights & Reports:** E20 vs XP95 comparison, budget projection, ARAI vs real-world, city/highway mix, outside AQI vs cabin PM2.5, A→B free routing (`api.heigit.org` ORS with zero-key OSRM fallback), and 8 CSV/PDF reports.
- **Proactive Alerts:** Configurable `ntfy.sh`, Telegram, and Expo Push alerts (including critical unlocked/open-window/hazard-light rules) plus browser OS alerts and a 10-type Alert Tester.
- **Progressive Disclosure & Privacy:** 44 feature flags, 4 safe Quick Presets, and the flag-gated **Simplified Layout (IA v2)** (`Follow Flag / Classic / Simplified v2`). Full **Privacy Mode** masking and isolated **Demo Mode** (`?demo=1`).

## Setup & Run (Local)

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python app.py
```

Open `http://127.0.0.1:5000` (or `/?demo=1` for the isolated read-only demo sandbox).

## Key Environment Variables (Free Tiers Only)
- **Storage:** `TURSO_DATABASE_URL`, `TURSO_AUTH_TOKEN` (required on Vercel)
- **Auth & Security:** `VENUE_PASSCODE`, `FLASK_SECRET_KEY`, `VENUE_API_TOKEN`
- **Bluelink:** `BLUELINK_USERNAME`, `BLUELINK_PASSWORD`, `BLUELINK_PIN`, `BLUELINK_REGION`, `BLUELINK_BRAND`
- **Optional Free APIs:** `GEMINI_API_KEY`, `OCR_SPACE_API_KEY`, `ORS_API_KEY`, `CARTO_API_KEY`
- **Optional Push Alerts:** `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `NOTIFY_WEBHOOK_URL`
- **Optional Backups/Telemetry:** `BACKUP_COPY_DIR`, `SENTRY_DSN`

Never commit real credentials, VINs, tokens, or vehicle exports.

## Verification

```powershell
python -m pytest -q --tb=short
node tests\test_offline_queue.cjs
node tests\test_trip_detector.cjs
```

Tests run fully isolated (`VENUE_DISABLE_WINREG=1`, `VENUE_DISABLE_LIVE_VEHICLE=1`, outbound non-loopback sockets blocked in `tests/conftest.py`). See `docs/audit/` for the production audit matrix, findings, and evidence log.
