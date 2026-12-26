# Free Backend Setup on Leapcell (No Credit Card, <250ms Cold Starts)

Switch off Render anytime while keeping your **exact Turso DB (`venue-dashboard`)** and **React Native app**.

---

## 1. Deploy Backend on Leapcell (2 min)
1. Sign up free at **https://leapcell.io** (Sign in with GitHub — no credit card).
2. Click **Create Service → Import GitHub Repo** → select **`shahn6811/venue-hx8-hub`** (`main`).
3. Configure:
   - **Runtime:** Python `3.13`
   - **Build Command:** `pip install -r requirements.txt`
   - **Start Command:** `python server.py`
   - **Port:** `8080` *(or whatever Leapcell pre-fills — `config.py` reads `PORT` automatically)*
4. Add these **Environment Variables**:
   - `TELEMETRY_HOST` = `0.0.0.0`
   - `VENUE_DISABLE_POLLER` = `1` *(scale-to-zero containers pause background threads; GitHub Actions drives polling instead)*
   - `TURSO_DATABASE_URL` = `libsql://venue-dashboard-shahn6811.aws-ap-south-1.turso.io`
   - `TURSO_AUTH_TOKEN` = *(your Turso read-write token)*
   - `VENUE_PASSCODE` = *(your web `/login` passcode)*
   - `VENUE_API_TOKEN` = *(generate a strong random string — used by GitHub Actions + React Native app)*
   - `FLASK_SECRET_KEY` = *(another random string)*
   - `BLUELINK_REGION` = `India`
   - `BLUELINK_BRAND` = `Hyundai`
   - `BLUELINK_USERNAME`, `BLUELINK_PASSWORD`, `BLUELINK_PIN`
5. Click **Deploy** and note your live `https://....leapcell.dev` URL.

## 2. Point GitHub Actions 15-Min Poller at Leapcell
In **`https://github.com/shahn6811/venue-hx8-hub/settings/secrets/actions`**:
- Update `RENDER_APP_URL` → your new Leapcell URL (no trailing slash).
- Update `VENUE_API_TOKEN` → the `VENUE_API_TOKEN` you set on Leapcell.
- Run **Cloud Cached Poll (Render Keep-Alive)** once in **Actions** to verify `200 OK` (0 extra 12V wakes).

## 3. Connect the React Native App (`venue-hx8-mobile`)
Open the app → **Settings**:
- **Server URL:** your Leapcell (or Render) `https://...` URL
- **API Token (`VENUE_API_TOKEN`):** paste the matching token
- Tap **Save & Test Connection** — you should see `Venue HX8 Hub v3.3.0 · storage: turso`.

> **Tip:** Once Leapcell is verified live, suspend/delete the old Render service so only one host polls Hyundai.
