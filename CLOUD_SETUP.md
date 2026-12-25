# 24/7 Free Cloud Hosting Setup (No Credit Card Required)

**Stack:** **Turso** (persistent SQLite DB, 5 GB free, no card) + **Render Free** (Flask/Waitress web app, no card) + **GitHub Actions** (15-min cached Bluelink poller + keep-alive).

---

## Step 1 — Create Your Free Turso Database (2 min)
1. Sign up free at **https://app.turso.tech** (Sign in with GitHub — no credit card).
2. Create a database named `venue-hx8` (pick **Mumbai / ap-south-1** or closest region).
3. Copy:
   - **Database URL** (`libsql://venue-hx8-...turso.io`) → `TURSO_DATABASE_URL`
   - **Auth Token** (read/write token) → `TURSO_AUTH_TOKEN`

## Step 2 — Push Your Existing Local Data to Turso (1 min)
From PowerShell inside `C:\Users\Administrator\Documents\venue-ccs2-telemetry`:
```powershell
$env:TURSO_DATABASE_URL = "libsql://your-db-url.turso.io"
$env:TURSO_AUTH_TOKEN   = "your-turso-token"
& "C:\Users\Administrator\AppData\Local\Python\pythoncore-3.14-64\python.exe" scripts\migrate_to_turso.py
```
This uploads all your snapshots, Fuelio fill-ups, trips, and settings into Turso.

## Step 3 — Deploy to Render Free (3 min)
1. Push this repo to a **private** GitHub repository (never commit `data/telemetry.db` or secrets — `.gitignore` protects `data/`).
2. Sign up free at **https://dashboard.render.com** (Sign in with GitHub — no credit card).
3. Click **New → Blueprint** (or **Web Service**), connect your private repo (`render.yaml` is pre-configured!).
4. Fill in the secret environment variables in Render:
   - `TURSO_DATABASE_URL`
   - `TURSO_AUTH_TOKEN`
   - `VENUE_PASSCODE` *(choose a strong passcode for your `/login` screen!)*
   - `BLUELINK_USERNAME`, `BLUELINK_PASSWORD`, `BLUELINK_PIN`
   *(Render auto-generates `VENUE_API_TOKEN` and `FLASK_SECRET_KEY`.)*
5. Deploy! Open `https://your-service.onrender.com`, sign in with `VENUE_PASSCODE`, and on iPhone tap **Share → Add to Home Screen**.

## Step 4 — Enable 24/7 Background Poller (1 min)
In your private GitHub repo → **Settings → Secrets and variables → Actions**, add:
- `RENDER_APP_URL`: `https://your-service.onrender.com`
- `VENUE_API_TOKEN`: *(copy the generated value from Render Environment)*

GitHub Actions (`.github/workflows/cloud_poll.yml`) will poll Hyundai's **cloud cache** every 15 minutes (`force: false`, **0 extra 12V car wakes**) and keep Render & Turso synced 24/7.

> **Important:** Once Render is live, stop your local Windows `server.py` so two pollers don't hit Hyundai simultaneously.
