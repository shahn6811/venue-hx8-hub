# Hyundai Venue CCS2 Telemetry (v2 — SQLite + Refuel & Sleep Analytics)

A local Flask + Vanilla JS telemetry dashboard backed by SQLite (`data/telemetry.db`) with automatic JSON mirroring (`data/telemetry_logs.json`), refuel detection, parked 12V sleep-drain analytics, and an external connector hook.

## What's New in v2
- **SQLite Primary Storage + JSON Mirror:** All entries are stored in `data/telemetry.db` and mirrored to `data/telemetry_logs.json`.
- **Refuel Detection & Tank Cycle Stats:** Automatically detects fuel jumps (`>= +12%`), marks refuels on the chart and log table, and computes distance and fuel consumed since the last fill.
- **Parked 12V Sleep-Drain Tracking:** Tracks auxiliary battery percentage and voltage (`battery_12v_v`) across contiguous `Sleep 1` entries.
- **Real vs. Simulated Separation:** Tags simulated poll entries (`Sim`) and includes a **Clear Simulated** button (`DELETE /api/telemetry/simulated`).
- **Date Range Filter & Expandable Row Inspector:** Filter by All Dates, Latest Day, Last 24 Hours, or Last 7 Days, and click any table row to inspect its JSON payload and exact deltas.
- **External Telemetry Bridge Hook:** Set `EXTERNAL_TELEMETRY_URL` in your environment so `Live Poll` pulls directly from your local vehicle bridge script.

## Setup & Run

```powershell
cd venue-ccs2-telemetry
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python app.py
```

Open `http://127.0.0.1:5000` in your browser.
