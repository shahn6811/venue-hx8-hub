# Venue HX8 Hub — Final Audit Evidence Log

- **EV-001 (Phase 0 Isolation Self-Test):** `python <scratch>/audit_guard.py` → Exit `0` (`tcp_blocked=true`, `bluelink_reg_blocked=true`, `notifier_reg_blocked=true`, `winreg_blocked=2`, `blocked_connections=1`).
- **EV-002 (Phase 0 Baseline Pytest under `audit_guard.py`):** Exit `1` (`4 failed, 225 passed in 66.80s`; `winreg_blocked=1283`, `attempted_connections=0`, `simulated_provider_ops=0`). Pre-existing failures: 4 tests in `tests/test_app.py` caused by `fuelio_import_seed.csv` auto-import failing with `Fill 1: Volume exceeds tank capacity.`.
- **EV-003 (Phase 0 JS Syntax & CJS Baseline):** Exit `0` (`JS_ERR=0`, `Offline queue tests passed`, `Phone detector passed`).
- **EV-004 (Phase 0 Android & Auto Baseline):** `feat/android-ui-v2-ia` (`db7c08cf5b8c0f07cba467eb0ebb00e315af58d8`) → Exit `0` (15s; `tsc --noEmit`, `test-car.cjs`, `test-queue.cjs`, `test-tracking.cjs`, `test-bt-trigger.cjs`, `node --check plugins/withCarPlatforms.js`).
- **EV-005 (Static Source Review):** Audited `bluelink_client.py`, `poller.py`, `notifier.py`, `external_apis.py`, `db_manager.py`, `telemetry_store.py`, `fuelio_store.py`, `fuelio_importer.py`, `smart_analytics.py`, `app.py`, `static/sw.js`, `static/js/maps.js`, `static/js/app.js`, `static/css/styles.css`, `tests/conftest.py`.
- **EV-006 (Full Integrated Pytest Post-Fix):** `python -m pytest -q --tb=short` (with hardened `tests/conftest.py` directly — no external shim needed) → Exit `0` (**`243 passed in 96.19s`**, `0 failed`, `0 warnings/errors`).
- **EV-007 (Targeted Pre-Fix Red → Post-Fix Green):** `tests/test_audit_phase1_2.py` failed pre-fix (`10 failed, 2 passed in 1.51s`, proving every defect reproduced) and passed 100% post-fix (`EV-006`).
- **EV-008 (Playwright 4-Viewport E2E Audit — Final):** `python <scratch>/audit_e2e_pw.py` across `360×800`, `390×844`, `768×1024`, `1440×900` (Dark/Light, Classic/v2, empty, stale, offline, privacy, demo CSP `connect-src 'none'`, wake modal Escape, zero live provider calls, zero visible `"Fuelio"`, ≥44px touch targets) → Exit `0` (**`72/72 passed, 0 failed, 35s`**).
- **EV-009 (Repo Playwright Regression Suite — ALL 4 Scripts Green):**
  - `scripts/check_overview_ui.py`: **PASS** (`390 Overview passed`, `1366 Overview passed`)
  - `scripts/check_offline_ui.py`: **PASS** (`390` + `1366` two-tab replay, locked shortcut/unlock/revocation, offline logout and demo)
  - `scripts/check_journeys_ui.py`: **PASS** (`390 passed`, `1366 passed`)
  - `scripts/check_gps_ui.py`: **PASS** (`390` + `1366`, 0 paths/tiles/errors in privacy, updated stale assertion `#overviewMap` → `#overviewMapOverlay`)
  - `scripts/check_poll_ui.py`: **PASS** (`1366` + `390` sync, controls, validation, demo isolation, cooldown; caught `FIND-013` and `FIND-016`!)
- **EV-010 (Final JS Syntax + CJS + Whitespace Check):** `node --check static/js/*.js`, `node tests/test_offline_queue.cjs`, `node tests/test_trip_detector.cjs`, `git diff --check` → Exit `0` (`JS_ERR=0 Q=0 T=0 DIFF_CHK=0`).
- **EV-011 (Visual Screenshot Inspection):** Visually inspected rendered PNGs (`home_360_dark_v2.png`, `home_390_light_v2.png`, `home_390_stale.png`, `home_768_dark_v2.png`, `home_1440_dark_v2.png`, `home_1440_light_classic.png`, `settings_1440_layout.png`). Confirmed pre-fix defects `FIND-012`, `FIND-014`, `FIND-015`, then re-inspected post-fix PNGs confirming all 3 resolved cleanly.
