# Free Backend Hosting on Vercel (No Credit Card, Mumbai Region)

Uses Vercel's Python 3.13 Fluid Compute (`bom1` Mumbai — right next to your Turso India DB) + your already-migrated Turso database (`venue-dashboard`) + GitHub Actions 15-min cached poller.

---

## 1. Deploy to Vercel (2 min, GitHub Login, No Card)
1. Open **https://vercel.com/new** and sign in with **GitHub**.
2. Import **`shahn6811/venue-hx8-hub`** (`main` branch).
   *(Vercel auto-detects `.python-version` (`3.13`), `vercel.json` (`bom1` Mumbai), and `api/index.py`.)*
3. Expand **Environment Variables** and add:
   - `TURSO_DATABASE_URL` = `libsql://venue-dashboard-shahn6811.aws-ap-south-1.turso.io`
   - `TURSO_AUTH_TOKEN` = *(your Turso token)*
   - `VENUE_PASSCODE` = *(your web `/login` passcode)*
   - `VENUE_API_TOKEN` = *(same strong token for GitHub Actions + React Native app)*
   - `FLASK_SECRET_KEY` = *(any random string)*
   - `BLUELINK_REGION` = `India`
   - `BLUELINK_BRAND` = `Hyundai`
   - `BLUELINK_USERNAME`, `BLUELINK_PASSWORD`, `BLUELINK_PIN`
4. Click **Deploy** (~45–60 seconds!).

## 2. Turn On 15-Min Background Polling (GitHub Actions)
In **`https://github.com/shahn6811/venue-hx8-hub/settings/secrets/actions`**:
- Set `RENDER_APP_URL` = your new `https://....vercel.app` URL (no trailing slash)
- Set `VENUE_API_TOKEN` = the exact token you added in Vercel
- Run **Cloud Cached Poll (Render Keep-Alive)** once in **Actions** to verify `200 OK`.

## 3. Connect Your Phone / React Native App
- **Web / iPhone PWA:** Open `https://....vercel.app`, enter `VENUE_PASSCODE`, tap **Share → Add to Home Screen**.
- **React Native (`venue-hx8-mobile`):** Settings → paste `https://....vercel.app` + `VENUE_API_TOKEN` → **Save & Test Connection**.
