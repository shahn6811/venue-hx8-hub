import { $, esc, fmtCostPerDist, fmtDist, fmtEcon, fmtINR, fmtVol, state } from "./core.js";

const CATEGORIES = [
  "All",
  "Core Views",
  "Telemetry & Battery",
  "Fuel & Math",
  "Smart Insights",
  "Automation & Tools",
  "Safety & Security",
  "Mobile & Car",
];

function buildTopics(data) {
  const isBluelink = data?.smart?.is_bluelink_vehicle !== false;
  const latest = isBluelink ? (data?.latest || null) : null;
  const st = data?.fuelio?.stats || {};
  const sm = data?.smart || {};
  const rc = sm.range_comparison || {};
  const fa = sm.fetch_audit || {};
  const bf = sm.battery_forecast || {};
  const bg = sm.budget || {};
  const s = data?.settings || {};
  const tankL = Number(s.tank_capacity_l || 45);
  const low12v = Number(s.low_12v_alert_pct || 65);
  const wakeCap = Number(fa.modem_wake_calls_24h ?? 0);

  return [
    {
      cat: "Telemetry & Battery",
      title: "Cached Cloud Polling vs. Wake Car (12V Battery Safety)",
      summary: "What Refresh reads and when the app requests a vehicle wake.",
      badge: "CACHE FIRST",
      badgeCls: "badge-ok",
      live: latest
        ? `Recorded wake attempts in the past 24h: ${wakeCap}`
        : "Open the dashboard to see recorded attempts.",
      how: [
        "Opening the dashboard reads saved data. Refresh and scheduled polls request cached cloud status.",
        "The vehicle timestamp can stay unchanged after a successful refresh.",
        "Confirming Wake requests fresh vehicle status and can use 12V battery power.",
        "If the response is unclear, the app keeps the cooldown. Check saved status before trying again.",
      ],
      formula: "Wake attempts include uncertain requests. The physical number of modem wakes is unknown.",
      note: "Pausing automatic polling skips scheduled reads. Manual Refresh remains available and the cloud schedule still runs.",
    },
    {
      cat: "Telemetry & Battery",
      title: "Fuel % Smoothing (Slosh Filter) & Estimated Liters",
      summary: "Why raw tank % can differ by 1% from the hero fuel gauge.",
      badge: "EST",
      badgeCls: "badge-accent",
      live: latest
        ? `Right now: displayed ${latest.fuel_pct_smoothed ?? latest.fuel_pct ?? "—"}% (raw ${latest.fuel_pct ?? "—"}%) · ~${fmtVol(data?.analytics?.fuel_remaining_l_est, 1)} on a ${tankL} L tank`
        : `Uses tank capacity (${tankL} L configured).`,
      how: [
        "Physical fuel sloshes uphill, downhill, and in tight corners, causing single-reading spikes (e.g., 84% → 85% → 84%).",
        "The backend runs a 3-sample rolling median across sequential snapshots to compute fuel_pct_smoothed—your raw fuel_pct is always preserved untouched in the DB and shown as a dashed line on the telemetry chart.",
        "Remaining liters are derived by multiplying the smoothed percentage by your configured tank capacity.",
      ],
      formula: "fuel_pct_smoothed[i] = median(fuel_pct[i-1], fuel_pct[i], fuel_pct[i+1])\nfuel_remaining_l_est = (fuel_pct_smoothed / 100) × tank_capacity_l",
      note: "Hyundai's Venue CCU exposes integer tank % (not exact liters), so liters remain an honest EST badge.",
    },
    {
      cat: "Telemetry & Battery",
      title: "12V Self-Discharge Forecast",
      summary: "Predicts battery drop per day while parked before you leave for a trip.",
      badge: "FORECAST",
      badgeCls: "badge-ok",
      live: bf.drop_pct_per_day != null
        ? `Right now: -${bf.drop_pct_per_day}%/day (${bf.health_status}) · ${bf.days_to_warning != null ? `~${bf.days_to_warning}d to ${bf.warning_threshold_pct}%` : "safe"}`
        : "Needs at least one continuous parked span ≥ 6 hours.",
      how: [
        "Scans historical snapshots in chronological order and groups continuous parked/sleeping segments lasting at least 6 hours.",
        "Ignores driving/charging bumps and filters impossible sensor jumps (>35% drop in one segment).",
        "Averages the normalized daily drop across valid parked segments and estimates days remaining until your low-12V warning threshold.",
      ],
      formula: "segment_drop_per_day = ((start_12v% - end_12v%) / parked_hours) × 24\ndays_to_warning = (current_12v% - warning_threshold%) / avg_drop_per_day",
      note: "Healthy: ≤ 1.2%/day · Elevated drain: 1.2–2.8%/day · Check battery/dashcam: > 2.8%/day. Threshold configured in Settings (currently " + low12v + "%).",
    },
    {
      cat: "Fuel & Math",
      title: "Exact Tank-to-Tank Efficiency Math",
      summary: "How Full, Partial, Missed prev, and First full after missed chains are calculated accurately.",
      badge: "REAL IMPORT",
      badgeCls: "badge-ok",
      live: st.weighted_avg_kml
        ? `Your weighted average: ${fmtEcon(st.weighted_avg_kml)} across ${st.fill_count ?? 0} fills (Best ${fmtEcon(st.best_kml)}, Worst ${fmtEcon(st.worst_kml)})`
        : "Log at least 2 full tank fill-ups to compute exact tank-to-tank efficiency.",
      how: [
        "Fuel efficiency is only truly accurate between two FULL tanks: distance driven divided by the exact liters pumped to refill back to full.",
        "Partial fill-ups accumulate liters into the pending cycle without dividing prematurely—so their fuel is counted properly when the next full tank closes the cycle.",
        "If you tick 'Missed previous fill-up' (missed_prev), the broken chain resets cleanly so missing data never produces fake 30 km/L or 3 km/L numbers. The next full tank is tagged 'First full after missed' and starts a clean new cycle.",
        "Weighted Average divides TOTAL valid cycle km by TOTAL valid cycle liters—NOT a naive average of averages, which would overweight tiny top-ups.",
      ],
      formula: "cycle_kml = (odo_full_end - odo_full_start) / sum(liters in cycle)\nweighted_avg_kml = sum(all valid cycle km) / sum(all valid cycle liters)",
      note: "Same exact formula works on imported CSV backups and passes duplicate-free re-import checks.",
    },
    {
      cat: "Fuel & Math",
      title: "Monthly Budget Projection & All-In TCO (₹/km)",
      summary: "Why lump-sum expenses (like insurance) aren't multiplied by 30 on day 1 of the month.",
      badge: "TCO",
      badgeCls: "badge-accent",
      live: bg.budget_inr
        ? `Current month: ${fmtINR(bg.spent_inr)} / ${fmtINR(bg.budget_inr)} (${bg.used_pct ?? 0}%) · Projected ${bg.projected_inr != null ? fmtINR(bg.projected_inr) : "pending day 5"} · TCO ${st.tco_per_km ? fmtCostPerDist(st.tco_per_km) : "—"}`
        : `Fuel cost/km: ${st.fuel_cost_per_km ? fmtCostPerDist(st.fuel_cost_per_km) : "—"}`,
      how: [
        "Recurring fuel spend is projected linearly based on the current day of the month (using the exact calendar month length—including leap-year Februaries!).",
        "During days 1–4, if average km/day velocity and estimated cost/km aren't available yet, projection stays blank until day 5 to avoid multiplying a single fill by 31.",
        "One-time/other costs (Insurance, Service, FASTag bulk recharge) are added ONCE instead of being falsely multiplied by 30.",
        "When you have ₹0 in other expenses, All-In TCO equals Fuel ₹/km honestly so numbers never contradict each other.",
      ],
      formula: "projected_month_end = (fuel_spend_this_mo / day_of_month) × days_in_month + other_cost_this_mo\ntco_per_km = (fuel_spend + other_expenses) / odometer_span_km",
      note: "Income / reimbursements logged in Costs are tracked separately and shown cleanly on the Costs tab.",
    },
    {
      cat: "Smart Insights",
      title: "Real-World Range vs. Hyundai MID & Refuel Predictor",
      summary: "Why the car dashboard's DTE is often optimistic—and how we compute honest range.",
      badge: "EST",
      badgeCls: "badge-accent",
      live: rc.real_world_dte_km != null
        ? `Right now: Real ${fmtDist(rc.real_world_dte_km, 0)} vs MID ${fmtDist(rc.mid_dte_km, 0)} (${rc.delta_km != null ? `${rc.delta_km > 0 ? "+" : rc.delta_km < 0 ? "-" : ""}${fmtDist(Math.abs(rc.delta_km), 0)}` : "—"}) · Refuel in ~${rc.days_to_refuel ?? "—"}d`
        : (isBluelink ? "Needs weighted tank average to compare against Hyundai MID." : "Primary Bluelink vehicle only."),
      how: [
        "Hyundai's MID Distance-to-Empty (DTE) uses rolling internal estimates that often overshoot real city traffic mileage.",
        "Real-World Range multiplies your smoothed estimated remaining liters by your actual weighted average economy.",
        "Next Refuel Predictor assumes a 15% reserve buffer (so you don't run dry!) and divides km-to-reserve by your observed average km/day velocity.",
      ],
      formula: "real_dte_km = remaining_liters_est × weighted_avg_kml\nreserve_l = 0.15 × tank_capacity_l\ndays_to_refuel = max(0, (remaining_liters_est - reserve_l) × weighted_avg_kml) / avg_km_per_day",
      note: "The amber tick mark on the Monthly Budget bar shows projected month-end spend alongside current spend.",
    },
    {
      cat: "Smart Insights",
      title: "Efficiency Drift, Driving Score & City/Highway Mix",
      summary: "Separates normal heavy city traffic from genuine mechanical or driving-style drops.",
      badge: "SMART",
      badgeCls: "badge-ok",
      live: sm.efficiency_drift
        ? `Recent 3 cycles: ${fmtEcon(sm.efficiency_drift.recent_3_avg_kml)} (${sm.efficiency_drift.delta_pct > 0 ? "+" : ""}${sm.efficiency_drift.delta_pct}%) · Status: ${sm.efficiency_drift.status} · Score ${sm.driving_score_avg ?? "—"}/100`
        : "Needs ≥ 3 completed full-tank cycles for drift detection.",
      how: [
        "Compares the last 3 valid full-tank cycles against prior cycles when ≥4 measured cycles exist (or against overall weighted average with exactly 3 cycles, tagged accordingly).",
        "A drop ≥ 3% with recent trip average speed < 25 km/h is labeled 'city_traffic_drag' instead of a scary mechanical warning.",
        "Trips are auto-tagged City (<25 km/h), Mixed (25–48 km/h), or Highway (≥48 km/h) to reveal why mileage shifts week to week.",
        "Driving Score (0–100) starts at 80 and adjusts using real trip signals: top speed, average speed band, economy vs. baseline, and cabin fine dust PM.",
      ],
      formula: "baseline = prior cycles (if ≥4) else weighted_avg_kml\ndelta_pct = ((avg_last_3_cycles - baseline) / baseline) × 100\nCity: < 25 km/h · Mixed: 25–48 km/h · Highway: ≥ 48 km/h",
      note: "Disable City vs Highway Context anytime from Feature Flags if you prefer a simpler view.",
    },
    {
      cat: "Smart Insights",
      title: "Fuel Grade Comparison (91 vs. 95 vs. E20 Tie Guard)",
      summary: "Prevents a single lucky highway fill from declaring a fake 'winning' petrol grade.",
      badge: "NOISE GUARD",
      badgeCls: "badge-accent",
      live: "Compares actual ₹/km (Avg ₹/L ÷ Avg km/L), not just sticker pump price.",
      how: [
        "Groups every fill-up by fuel grade (Petrol 91, Petrol 95, 95 E20, etc.) and calculates true ₹/km from measured full-tank cycles.",
        "Requires at least 2 measured cycles per grade before declaring a grade competitive ('Need ≥2' otherwise).",
        "If two measured grades sit within ±3% (or ≤ ₹0.35/km) of each other, both are marked 'Tie (±3%)' because normal traffic variance is larger than that gap.",
      ],
      formula: "grade_cost_per_km = sum(cycle_spend) / sum(cycle_km)  (fallback: avg_price / avg_kml)\nTie band = max(₹0.35/km, min_cost_per_km × 3%)",
      note: "Sticker price alone misleads—a pricier fuel only costs more per km if mileage stays flat.",
    },
    {
      cat: "Automation & Tools",
      title: "Auto-Refuel Detection & Draft Isolation",
      summary: "How the app detects a pump visit automatically without corrupting your confirmed stats.",
      badge: "AUTO",
      badgeCls: "badge-accent",
      live: `Current jump threshold: +${s.refuel_jump_pct || 12}% between sequential snapshots.`,
      how: [
        "Whenever fuel % jumps by at least your configured refuel_jump_pct threshold between snapshots, the backend creates a draft fill-up pre-filled with odometer, DTE before/after, timestamp, and nearest known station.",
        "Drafts are completely isolated from confirmed totals, efficiency math, and CSV exports until you tap Confirm and add ₹ & Liters.",
        "Tapping Dismiss ignores the draft cleanly without touching real fuel logs.",
      ],
      formula: "if (fuel_pct[t] - fuel_pct[t-1]) >= refuel_jump_pct → create status='draft' row",
      note: "10-Second Quick Fill-Up on both Web & Mobile keeps Cost, Liters, Grade, and Full Tank front and center.",
    },
    {
      cat: "Automation & Tools",
      title: "Journey Tracking, Stop Merging & 'Poll Gap' Recovery",
      summary: "How drives are stitched together—even across cloud polling gaps.",
      badge: "POLL GAP",
      badgeCls: "badge-warn",
      live: `Current split gap: ${s.journey_gap_min || 20} min · Short-stop merge: ≤ ${s.merge_stop_gap_min || 6} min.`,
      how: [
        "Sequential driving snapshots are grouped into journeys; a pause longer than journey_gap_min splits them into separate drives.",
        "If two drives are separated by a tiny coffee/signal stop (≤ merge_stop_gap_min), the app suggests merging them into one clean trip—while preserving any custom labels and notes you typed.",
        "If your odometer jumps > 0.5 km across a > 3h gap without intermediate cloud readings (e.g., throttled cron or Bluelink skipped updates), a 'Poll Gap' recovered row records the missing km honestly. Enable Optional phone trips (hybrid_gps) for full route maps on short drives.",
      ],
      formula: "split if stop_gap > journey_gap_min\nrecovered_gap if odometer_delta > 0.5 km with no active ignition telemetry",
      note: "Home Trip Log explicitly shows '% of odometer tracked' so you always know data coverage.",
    },
    {
      cat: "Automation & Tools",
      title: "Receipt/UPI Parser, FASTag Webhook & Offline Parking Pillar",
      summary: "Zero-typing shortcuts that keep data entry fast on your phone.",
      badge: "TOOLS",
      badgeCls: "badge-ok",
      live: "All three are toggleable from Feature Flags & work identically on Web and Mobile.",
      how: [
        "Receipt / UPI Parser (POST /api/receipt/parse): extracts ₹ amount, liters, ₹/L rate, grade (91/95/E20/Diesel/CNG), brand (HP/IOCL/BPCL/Shell/Jio-bp/Nayara), and date/time using regex rules—zero paid OCR API needed.",
        "FASTag Webhook (POST /api/webhooks/fastag): authenticated via your rotatable webhook key (X-Fastag-Key header) or Bearer token. Ignores recharges/refunds, deduplicates identical SMS by SHA-256 hash (time + txn ref), and auto-logs toll debits under Costs.",
        "Use Glovebox to save a temporary protected copy of your parking note before losing signal.",
      ],
      formula: "FASTag dedup hash = sha256(date + ':' + hhmm + ':' + amount + ':' + lowercase(plaza) + ':' + txn_ref)[:16]\nFASTag event_id = sha256('txn:' + txn_ref  OR  normalized SMS text)",
      note: "Set up iOS Shortcuts or Android MacroDroid to POST toll SMS JSON {\"text\": \"...\"} to your generated webhook URL.",
    },
    {
      cat: "Safety & Security",
      title: "Valet Guard, Emergency Card, Service Brief & Trash/Undo",
      summary: "Built-in protection before handing keys over, facing checkpoints, or visiting Hyundai service.",
      badge: "SAFE",
      badgeCls: "badge-ok",
      live: `Valet Guard is currently ${data?.valet_mode?.enabled ? "ACTIVE" : "OFF"} · Trash contains ${data?.trash_count ?? 0} soft-deleted item(s).`,
      how: [
        "Valet / Service Center Guard anchors your current GPS & odometer. On every cached cloud poll (0 extra wakes), it checks speed cap, geofence radius, and after-hours movement (22:00–07:00), storing alerts and dispatching Telegram/ntfy notifications if configured.",
        "The optional protected device copy includes your emergency contacts. Refresh it after updates.",
        "1-Tap Service Brief generates a clean printable 1-page HTML/PDF report summarizing odometer, efficiency trend, 12V drain rate, tyres, active warnings, and due reminders.",
        "Every Delete (fill-up, cost, trip, document, tyre log) is a soft delete—items land safely in Trash / Undo where you can Restore or permanently Purge them.",
      ],
      formula: "Geofence distance = Haversine(anchor_lat/lon, latest_lat/lon) in meters",
      note: "Active warnings and critical Valet alerts bypass alert quiet hours (22:00–07:00).",
    },
    {
      cat: "Safety & Security",
      title: "Passcode Auth, Revocable Mobile Tokens, Privacy & Feature Flags",
      summary: "How your private car hub stays safe on a public Vercel URL—and how you customize what shows.",
      badge: "SECURITY",
      badgeCls: "badge-ok",
      live: "Privacy Mode masks plates, coordinates, map links, and station names instantly (press P).",
      how: [
        "Web uses VENUE_PASSCODE to set an HttpOnly session cookie. Mobile never receives your master VENUE_API_TOKEN—instead POST /api/auth/login issues a signed 90-day revocable token (vm1.<exp>.<jti>.<hmac>) derived from FLASK_SECRET_KEY + VENUE_PASSCODE + token epoch.",
        "Rotating VENUE_PASSCODE in Vercel immediately revokes every issued phone/Android Auto token.",
        "Brute-force lockout persists in Turso/SQLite: 8 wrong guesses lock an IP for 15 min; 20 consecutive global failures lock logins for 10 min (429).",
        "Feature Flags (GET/POST /api/features) live in the same cloud database, so hiding a feature on Web hides it in React Native automatically on the next sync.",
      ],
      formula: "vm1 token = 'vm1.' + exp_unix + '.' + jti + '.' + HMAC-SHA256(key=sha256('venue-mobile-v1:' + secret + ':' + passcode + ':ep' + epoch), msg='vm1.' + exp_unix + '.' + jti)",
      note: "GitHub Actions uses the separate VENUE_API_TOKEN secret strictly for 15-min cached polling and weekly JSON backups.",
    },
    {
      cat: "Mobile & Car",
      title: "Pure React Native App, Android Auto, Home Widget & iOS Sideload",
      summary: "How the native apps connect, why CarPlay needs $99/yr, and how another Venue owner can reuse the APK.",
      badge: "NATIVE",
      badgeCls: "badge-accent",
      live: "100% pure React Native (zero WebView) · Syncs the same Feature Flags & Passcode auth.",
      how: [
        "Android APK (GitHub Actions build_apk.yml): builds the latest release APK with native Kotlin Android Auto screens (6 templates) and an Android launcher widget reading the synced cache.",
        "To enable sideloaded Android Auto: Settings → Connected devices → Android Auto → tap Version 10× → Developer settings → check Unknown sources.",
        "iOS IPA (manual build_ios_ipa.yml): builds an unsigned .ipa for Sideloadly. Free Apple IDs expire every 7 days and cannot carry Apple's CarPlay entitlement (paid $99/yr Apple Developer Program required for hardware CarPlay). Safari PWA stays free with zero expiry.",
        "Multi-owner / selling the app: expand 'Change server URL' on the Passcode screen—the exact same APK works for any car owner pointing at their own Vercel + Turso hub.",
      ],
      formula: "Phone sync → AsyncStorage + Native SharedPreferences/AppGroup → Android Auto & Home Widget (0 extra wakes)",
      note: "Optional local 'Lock after 2 min in background' on mobile re-prompts Passcode without wiping Android Auto's background token.",
    },
    {
      cat: "Core Views",
      title: "Home Dashboard & State-Aware Bento Cockpit",
      summary: "How the Home cards automatically adapt when the car is Parked vs. Driving.",
      badge: "HOME",
      badgeCls: "badge-accent",
      live: latest
        ? `Current state: ${latest.activity || "unknown"} · Odometer ${fmtDist(latest.odometer_km, 1)} · ${data?.analytics?.total_snapshots ?? 0} total readings`
        : "Shows live Bento cards once telemetry loads.",
      how: [
        "Tier 1 shows 3 focused hero cards: Fuel & Real Range (10-segment tank bar + MID vs Real), Odometer & True Tank Avg, and 12V Battery Arc with warning tick.",
        "When Parked or Sleeping, the two compact context tiles inside the 12V card switch from dead zeros (0.0 km/h, HVAC Off) to high-utility Security (Locked/Unlocked/Panel open) and Location (Geofence / Last GPS age).",
        "Tier 2 displays the editorial Annual Snapshot strip (links straight to Year in Review); Tier 3 splits Fuel Summary and Trip Log (with '% of odo tracked'), followed by trend charts, the Live Telemetry Chart (6h/24h/7d/All), and the GPS history map.",
      ],
      formula: "if activity in ('parked', 'sleeping') → show Security + Location\nelse → show Wheel/GPS Speed + Cabin PM2.5 / HVAC",
      note: "The 2-tap Quick Action strip (+ Log Fill-Up, Glovebox, Tyre PSI, Find Parked Car) stays pinned right above the hero cards.",
    },
    {
      cat: "Core Views",
      title: "Car Life Timeline (Unified Activity Feed)",
      summary: "Every drive, parked dwell, fill-up, cost, tyre check, document & alert in one searchable feed.",
      badge: "TIMELINE",
      badgeCls: "badge-ok",
      live: "Groups events by Day, Week, Month, or Year with instant kind filtering and search.",
      how: [
        "Merges imported/manual/Bluelink trips, parked dwell intervals (with 12V drain), refuels, non-fuel costs, tyre events, Glovebox documents, and alerts chronologically.",
        "Filter pills narrow down to Drives, Parked Dwell, Refuels, Costs, Tyres, Docs, or Alerts; typing in Search queries across titles, notes, and dates.",
        "Clicking any trip row jumps straight to the Trip Log detail view with its map and stats.",
      ],
      formula: "GET /api/timeline?group_by={day|week|month|year}&kind={filter}&q={text}&offset={n}&limit=50",
      note: "Pagination keeps large multi-year histories fast without loading thousands of DOM cards at once.",
    },
    {
      cat: "Core Views",
      title: "Fuel Log Views (Log, Stats, Charts, Map), Weather & Receipts",
      summary: "Everything inside the Fuel Log tab beyond tank-to-tank efficiency.",
      badge: "FUEL HUB",
      badgeCls: "badge-accent",
      live: `Stored fill-ups: ${st.fill_count ?? 0} · Total volume: ${fmtVol(st.total_fuel_liters, 2)} · Total spend: ${fmtINR(st.total_fuel_spend)}`,
      how: [
        "Log view uses a clean 3-zone card anatomy (Cost/Volume/Odo top, deduplicated Station/Grade/Chain tag middle, Notes/Edit/Delete footer) grouped by month with instant search.",
        "Stats shows weighted average, best/worst, total spend, and fuel cost/km; Charts renders per-fill consumption bars plus monthly Spend vs. Liters dual-axis chart; Map pins every fill-up with GPS coordinates.",
        "Inside Edit / Receipt, Auto-Fetch Weather calls free Open-Meteo (live forecast for recent fills or historical archive for fills ≥ 2 days old). Receipt photos/PDFs upload atomically alongside new or confirmed fill-ups.",
      ],
      formula: "Open-Meteo: age ≥ 2 days → archive-api.open-meteo.com | recent → api.open-meteo.com",
      note: "Duplicate station names inside imported notes are automatically stripped so cards never repeat the pump name twice.",
    },
    {
      cat: "Core Views",
      title: "Costs, Income, Quick Chips & Work Mileage Deduction",
      summary: "Track every rupee beyond petrol—FASTag, wash, parking, service, insurance & reimbursements.",
      badge: "TCO",
      badgeCls: "badge-accent",
      live: `Other expenses: ${fmtINR(st.total_other_expense ?? 0)} · Income: ${fmtINR(st.total_income ?? 0)} · Work trips: ${sm.work_deduction?.work_trips ?? 0}`,
      how: [
        "Quick Cost chips pre-fill common Indian expenses (FASTag, Wash, Parking, Toll) with the current odometer in 1 tap. You can also create custom categories.",
        "Marking an entry as Income tracks reimbursements separately from expenses. Costs also support repeat odometer/month intervals and reminder dates.",
        "Donut & stacked monthly charts break down Fuel vs. non-fuel spend. Work Mileage Deduction stays hidden unless enabled in Settings or when Work trips exist, multiplying Work km × your configured ₹/km rate.",
      ],
      formula: "work_deduction_inr = sum(distance_km where category == 'Work') × reimburse_rate_per_km",
      note: "Deleting a cost moves it to Trash / Undo safely—never permanently deleted on a single tap.",
    },
    {
      cat: "Core Views",
      title: "Stations, route estimates and location privacy",
      summary: "Control external maps, trip estimates and optional phone recording.",
      badge: "EXT",
      badgeCls: "badge-accent",
      live: `Visited pumps: ${(data?.fuelio?.visited_stations || []).length} · Saved favorites: ${(data?.fuelio?.fav_stations || []).length}`,
      how: [
        "Nearby Stations queries the free OpenStreetMap Overpass API around either your phone's GPS or your car's parked GPS (radius up to 30 km, cached 10 min).",
        "On-Route Pumps finds fuel stations inside a corridor along any selected trip's coordinates (interpolating waypoints when only start/end exist).",
        "Visited Stations automatically aggregates fill count, liters, total spend, and latest ₹/L from your Fuel Log. Sparse trip pins can draw an estimated road path via free OSRM routing (honestly labeled as estimated).",
        "Enable online maps in Features to share map areas and coordinates with external map providers. Manual station searches and directions also use outside services.",
        "Phone trips are off by default. Enable them in Features to record this phone separately. Only a standalone mobile build supports background recording.",
      ],
      formula: "Overpass query: node/way[amenity=fuel](around:radius_m, lat, lon) · cached 600s",
      note: "Privacy Mode hides station names, GPS coordinates, and Open in Maps links across all station views.",
    },
    {
      cat: "Core Views",
      title: "Side-by-Side Trip Comparison & Route Playback",
      summary: "Compare any two drives head-to-head and replay recorded routes with a timeline slider.",
      badge: "TRIPS",
      badgeCls: "badge-ok",
      live: `Total trips tracked: ${st.all_trips_count ?? 0} (${fmtDist(st.all_trips_dist_km, 1)})`,
      how: [
        "Trip Log splits into Trips, Weekly, Monthly, and Compare sub-views—plus a Rebuild button if you change journey split gap settings.",
        "Selecting a Bluelink trip with GPS points activates the Play / Slider replay marker stepping through time, speed, and position.",
        "Compare (GET /api/trips/compare?a=...&b=...) puts distance, duration, avg/max speed, and MID economy of any two trips side by side.",
      ],
      formula: "Compare accepts uid pairs from Bluelink, manual, or imported trips (e.g. import:12 vs bluelink:4).",
      note: "Manual trips can be added and edited anytime with custom titles, start/end labels, cost ₹, and categories.",
    },
    {
      cat: "Automation & Tools",
      title: "Pre-Trip 'Can I Make It?' Planner & Road-Trip Cost Split",
      summary: "Check real-world arrival fuel before leaving—and split fuel + tolls via WhatsApp in 1 tap.",
      badge: "PLANNER",
      badgeCls: "badge-ok",
      live: `Uses real ${fmtEcon(st.weighted_avg_kml)} economy (falls back to 10 km/L only if unlogged) and latest pump price.`,
      how: [
        "Pre-Trip Planner doubles one-way km when Round Trip is checked, calculates liters needed using your true weighted average, and checks arrival liters against your buffer % (default 15%).",
        "Verdicts: 'Good to go' (above reserve), 'Top up recommended' (below buffer), or 'Must refuel' (not enough fuel to arrive).",
        "Road-Trip Split totals either actual fill-ups inside a date range OR distance × ₹/km, adds logged tolls/costs + any extra manual tolls, divides by passenger count (1–20), and formats clean WhatsApp-ready share text.",
      ],
      formula: "reserve_l = tank_l × (buffer_pct / 100)\nper_person_inr = (fuel_inr + logged_costs_inr + extra_tolls_inr) / passengers",
      note: "When destination lat/lon are passed to /api/trip-planner, it also attaches up to 10 stations along the route.",
    },
    {
      cat: "Safety & Security",
      title: "Digital Glovebox, Offline PDF Cache & Tyre Tracker",
      summary: "Zero-signal RC/Insurance/PUC access and Venue-spec 4-wheel + spare PSI tracking.",
      badge: "OFFLINE",
      badgeCls: "badge-ok",
      live: `Stored docs: ${(data?.documents || []).length} · Tyre logs: ${(data?.tyre_logs || []).length}`,
      how: [
        "Documents require a connection by default. Save a protected 24-hour copy on your own device with a separate passphrase.",
        "Document expiry dates automatically merge into Unified Reminders and warn at 30d, 7d, 0d, and overdue.",
        "Tyre Tracker records PSI checks, rotations, alignments, and replacements with a 1-tap Venue spec preset (33/33/32/32 PSI), optional spare PSI, and tread depth (mm) per wheel.",
      ],
      formula: "Allowed uploads: .png .jpg .jpeg .webp .gif .pdf .heic (25 MB max, strict MIME magic-byte check)",
      note: "Remove the device copy before sharing your device. Downloads remain in your files.",
    },
    {
      cat: "Safety & Security",
      title: "Vehicle Health (RHD Mapped), Reminders, Vehicles & Demo Mode",
      summary: "Right-hand-drive door mapping, Hyundai Care Defaults, multi-vehicle garage & Buyer Demo.",
      badge: "CARE",
      badgeCls: "badge-ok",
      live: `Active reminders: ${(data?.fuelio?.reminders || []).length} · Vehicles: ${(data?.fuelio?.vehicles || []).length}`,
      how: [
        "Health maps front-right as Driver and front-left as Passenger for India right-hand-drive (RHD) Hyundai Venue, alongside hood, boot, sunroof, 4 window levels, TPMS flag, 12V pre-warn, oil/brake/washer warnings, and key-fob low battery.",
        "Load Care Defaults seeds standard Hyundai service reminders idempotently (running it twice creates zero duplicates) tracking both due date and live odometer.",
        "Vehicles supports adding/editing multiple cars with separate tank capacities (used automatically in remaining-liters and real-range math). Buyer Demo Mode previews all views with realistic sample data without touching your real DB.",
      ],
      formula: "Active vehicle tank_capacity_l overrides global default for remaining L & Real DTE.",
      note: "OBD-II endpoint (/api/obd) is built in for optional future RPM, coolant °C, and 12V voltage dongle logging.",
    },
    {
      cat: "Safety & Security",
      title: "Reports, Year in Review, Trip Calculator, Backups & Raw Archive",
      summary: "Every export format, SHA-256 verified ZIP restore, weekly cloud backup & raw JSON viewer.",
      badge: "BACKUP",
      badgeCls: "badge-ok",
      live: `DB integrity: ${(data?.backups?.integrity || "ok").toUpperCase()} · Daily backups: ${data?.backups?.daily_count ?? 0}`,
      how: [
        "Year in Review summarizes annual liters, fuel + other spend, odometer span, trip distance, best/worst efficiency, price range, and longest drive (print-ready with Print / PDF).",
        "Trip & Fuel Cost Calculator lets you estimate any drive using custom distance, efficiency, ₹/L, and passenger count—pre-seeded from your real weighted average.",
        "Exports include Full Backup (.zip with manifest.json SHA-256 checksums for DB + uploads), SQLite .db (online safe backup), full JSON, and formula-sanitized CSVs (snapshots, trips, fuel, costs). Restoring a ZIP verifies every checksum first and takes a safety backup before replacing anything.",
        "GitHub Actions weekly_backup.yml exports a verified JSON snapshot every Sunday at 03:00 IST (90-day private artifact). Snapshot Archive lets you search all rows and inspect raw JSON payloads.",
      ],
      formula: "Restore rejects ZIP if manifest.json missing OR any file SHA-256 mismatches.",
      note: "CSV exports prefix formulas (=, +, -, @) with a leading quote to prevent Excel formula-injection attacks.",
    },
    {
      cat: "Automation & Tools",
      title: "Proactive Alerts, Keyboard Shortcuts & Offline Write Queue",
      summary: "Telegram/ntfy/Discord push alerts, quiet hours, power-user keys & offline PWA syncing.",
      badge: "PRO",
      badgeCls: "badge-accent",
      live: `Push alerts: ${data?.app_meta?.notifier_configured ? "Configured" : "Off (env vars unset)"} · Quiet hours: ${s.notify_quiet_hours !== false ? "ON (22:00–07:00)" : "OFF"}`,
      how: [
        "Proactive alerts evaluate automatically on cached polls via NOTIFY_WEBHOOK_URL (ntfy / Discord / generic JSON) or TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID. Quiet hours (22:00–07:00 IST) mute non-critical notices while critical unlocked/Valet alerts still fire immediately.",
        "Cooldowns stop spam: unlocked away 1h, low 12V 6h (re-arms after recovering +5%), low range 24h, draft refuel 7d, reminders 7d.",
        "Power-user keyboard shortcuts on Web: R (Refresh cached), P (Privacy Mode), T (Cycle Theme), F (Quick Fill-Up), / (Search), Ctrl/⌘+K (Command Palette), Esc (Close modals).",
        "With the dashboard already open, offline changes are stored on this device. Reconnect and keep the hub open to sync. Open the badge for review. A fresh offline start is locked.",
      ],
      formula: "Low 12V re-arm rule: battery_12v_pct > (low_12v_alert_pct + 5)",
      note: "Test notification delivery anytime from Settings → Send Test Alert (never wakes the car).",
    },
    ...buildIndiaGuideTopics(data),
  ];
}

function buildIndiaGuideTopics(data) {
  const flags = data?.feature_flags || {};
  const ind = data?.india || {};
  const all = [
    {
      flag: "toll_trip_match",
      cat: "India Suite",
      title: "Door-to-Door Trip Cost (Fuel + FASTag Tolls)",
      summary: "Auto-matches logged FASTag toll debits to trips by timestamp.",
      badge: "INDIA",
      badgeCls: "badge-accent",
      live: `Matched tolls: ${fmtINR(ind.toll_match?.total_matched_inr || 0)} · Unmatched: ${ind.toll_match?.unmatched_count ?? 0}`,
      how: [
        "Open any trip inside Trip Log to view its Fuel + Tolls badge when a FASTag/toll cost falls inside that trip window.",
        "Works with both manually logged tolls and your free /api/webhooks/fastag SMS forwarder.",
      ],
      formula: "Match window: [trip.start_time − 10 min, trip.end_time + 15 min] (excludes recharges & income).",
      note: "Zero paid NPCI/bank APIs — uses your existing costs table only.",
    },
    {
      flag: "e20_breakeven",
      cat: "India Suite",
      title: "E20 vs. XP95 / Power95 Break-Even Verdict",
      summary: "Shows the mileage gain needed to justify paying extra for premium petrol.",
      badge: "INDIA",
      badgeCls: "badge-ok",
      live: ind.e20_breakeven ? ind.e20_breakeven.verdict : "Log ≥ 2 fuel grades with full-tank cycles to compare.",
      how: [
        "Compares your lowest-priced grade (e.g. Petrol 91 / E20) against your highest-priced grade (e.g. XP95 / Power95) in Smart Insights.",
        "Calculates real cost per km and projects monthly rupee savings/cost at your 30-day km/day pace.",
      ],
      formula: "Required gain % = ((price_premium ÷ price_base) − 1) × 100",
      note: "Shown in Smart Insights whenever the e20_breakeven flag is enabled.",
    },
    {
      flag: "bunk_trust_tags",
      cat: "India Suite",
      title: "Trusted / COCO Bunk Tags",
      summary: "Tag petrol stations as Trusted, COCO, Highway Pit Stop, or Avoid.",
      badge: "INDIA",
      badgeCls: "badge-ok",
      live: `Tagged stations: ${Object.keys(ind.bunk_tags || {}).length}`,
      how: [
        "Open Stations → Trusted / COCO Bunk Tags to pick any visited or favorite pump and attach a status + short note (e.g. clean washrooms).",
        "Stored cleanly in app_meta JSON with zero DB migrations.",
      ],
      formula: "Allowed tags: trusted · coco · pit_stop · avoid",
      note: "Tags and notes are hidden automatically under Privacy Mode.",
    },
    {
      flag: "india_doc_presets",
      cat: "India Suite",
      title: "Indian Paperwork Presets (PUC, Insurance & FASTag KYC)",
      summary: "One-tap renewal presets inside Glovebox → Add Document.",
      badge: "INDIA",
      badgeCls: "badge-accent",
      live: `Stored documents: ${(data?.documents || []).length}`,
      how: [
        "Use PUC 6m, PUC 1y, Insurance, or FASTag KYC chips at the top of Add Document to prefill titles, issue/expiry dates, and IDV/NCB/Zero-Dep templates.",
        "Edit the exact policy number and dates before saving.",
      ],
      formula: "PUC 6m = today + 6 months · PUC 1y / Insurance = today + 12 months",
      note: "Never replaces official DigiLocker/mParivahan copies — stores personal reference securely.",
    },
    {
      flag: "service_checklist",
      cat: "India Suite",
      title: "Pre-Service ASC & Pickup Checklist",
      summary: "Interactive handover and pickup verification checklist for Hyundai ASC visits.",
      badge: "INDIA",
      badgeCls: "badge-ok",
      live: "Saved locally on this device (localStorage).",
      how: [
        "Open Health & Reminders → Pre-Service ASC & Pickup Checklist before dropping the car at a service center.",
        "Check off walkaround photos, dashcam disconnect, quote verification, odo delta, and old-parts inspection; Reset anytime.",
      ],
      formula: "State persisted locally under venue_asc_checklist (zero cloud uploads).",
      note: "Pairs well with Valet Guard when leaving keys at an ASC.",
    },
    {
      flag: "wash_care_counter",
      cat: "India Suite",
      title: "Since Last Wash & Post-Highway Dust Counter",
      summary: "Tracks km, days, highway runs & PM2.5 spikes since your last Wash/Detailing entry.",
      badge: "INDIA",
      badgeCls: "badge-warn",
      live: ind.wash_care?.last_wash_date ? `Last wash: ${ind.wash_care.last_wash_date} (${fmtDist(ind.wash_care.km_since ?? 0, 0)} since)` : "Log a Wash/Detailing cost entry to begin tracking.",
      how: [
        "Displays on Home Overview whenever a Wash / Detailing / PPF / Ceramic cost entry is tracked.",
        "Flags due after 21 days, 800 km, or 2+ highway drives (≥50 km).",
      ],
      formula: "km_since = latest.odometer_km − last_wash.odometer_km",
      note: "Uses cached fine_dust_pm snapshots only (0 car wakes).",
    },
    {
      flag: "seasonal_coach",
      cat: "India Suite",
      title: "Seasonal Indian Care Coach",
      summary: "Summer heat, monsoon wet grip & winter smog care guidance.",
      badge: "INDIA",
      badgeCls: "badge-accent",
      live: ind.seasonal_coach ? `Current season: ${ind.seasonal_coach.season}` : "IST seasonal rules active.",
      how: [
        "Adapts care reminders automatically by IST month (Summer Mar–May, Monsoon Jun–Sep, Winter/Smog Oct–Jan).",
        "Escalates alerts using logged tread depth (<3 mm in monsoon), 12V discharge slope (>1.8%/d), and cached cabin PM2.5.",
      ],
      formula: "100% offline-capable using IST month + cached telemetry & tyre logs.",
      note: "Zero extra car wakes or billed weather APIs.",
    },
    {
      flag: "highway_corridors",
      cat: "India Suite",
      title: "Highway Corridor Profiles",
      summary: "Auto-clusters repeat drives (≥5 km) to compare avg duration, mileage & Fuel + Toll.",
      badge: "INDIA",
      badgeCls: "badge-accent",
      live: `Repeat corridors detected: ${(ind.corridors || []).length}`,
      how: [
        "Appears at the bottom of Trip Log once you have 2+ GPS trips between the same ~1.5 km start/end buckets.",
        "Pairs matched FASTag tolls so you can compare true corridor cost.",
      ],
      formula: "Grid bucket = rounded(lat/lon, 0.015° ≈ 1.5 km), symmetric start ↔ end.",
      note: "Corridor labels are masked under Privacy Mode.",
    },
    {
      flag: "asc_bill_auditor",
      cat: "India Suite",
      title: "ASC Bill Auditor (Estimate vs Actual)",
      summary: "Tracks ASC quotes, warranty/SOT status & flags bills >10% over estimate.",
      badge: "INDIA",
      badgeCls: "badge-warn",
      live: `Service visits: ${(ind.asc_audit?.visits || []).length} · Over-quote flags: ${ind.asc_audit?.flagged_count ?? 0}`,
      how: [
        "Open Costs → ASC Bill Auditor to view all Service/Repair/ASC cost entries.",
        "Click Quote on any visit to log the ASC name, quoted estimate ₹, and Warranty / Shield of Trust flag.",
      ],
      formula: "Variance % = ((final_amount − estimate) ÷ estimate) × 100 · flagged when > 10%.",
      note: "Hidden under Privacy Mode to avoid exposing workshop quotes.",
    },
    {
      flag: "fastag_wallet",
      cat: "India Suite",
      title: "FASTag Wallet Balance & Low-Balance Guard",
      summary: "Running ledger estimate of your FASTag balance (Recharges − Tolls).",
      badge: "INDIA",
      badgeCls: "badge-ok",
      live: `Est. balance: ${fmtINR(ind.fastag_wallet?.est_balance_inr || 0)} (${ind.fastag_wallet?.status || "unset"})`,
      how: [
        "Open Costs → FASTag Wallet Balance to track estimated balance automatically from FASTag Recharge and Toll entries.",
        "Set an Anchor balance anytime from your bank/FASTag app to reset drift going forward.",
      ],
      formula: "est_balance = anchor_balance + recharges_since_anchor − tolls_since_anchor",
      note: "Uses logged SMS/manual entries only (no paid NPCI API).",
    },
    {
      flag: "pump_blackbox",
      cat: "India Suite",
      title: "Traffic-Adjusted Pump Quality Blackbox",
      summary: "Checks burned full-tank cycles against trips in the same speed bucket.",
      badge: "INDIA",
      badgeCls: "badge-warn",
      live: `Cycles checked: ${(ind.pump_blackbox || []).length}`,
      how: [
        "Appears in Smart Insights and separates bad petrol from bad traffic by bucketing each cycle as city (<25 km/h), mixed (25–48), or highway (≥48).",
        "Flags cycles ≤ −12% below expected baseline as Check bunk.",
      ],
      formula: "delta % = ((cycle_kml − expected_bucket_kml) ÷ expected_bucket_kml) × 100",
      note: "Falls back to overall average when fewer than 2 cycles share the same speed bucket.",
    },
    {
      flag: "resale_dossier",
      cat: "India Suite",
      title: "Verified Resale / Buyer Dossier",
      summary: "Adds odometer integrity, tyre cadence & compliance proof to Seller's Report PDF.",
      badge: "INDIA",
      badgeCls: "badge-ok",
      live: ind.resale_dossier ? `Odo monotonic: ${ind.resale_dossier.odo_monotonic ? "YES" : "CHECK"} · Tyre checks: ${ind.resale_dossier.tyre_check_count}` : "Enabled in Seller's Report PDF.",
      how: [
        "Open Reports → Report Center → Seller's Report to generate the upgraded PDF dossier.",
        "Checks odometer monotonicity across fill-ups, avg days between tyre checks, valid/expired doc counts, and trusted/COCO bunks.",
      ],
      formula: "Plate stays omitted unless you tick Include license plate.",
      note: "Print-ready HTML/PDF with zero external PDF libraries.",
    },
    {
      flag: "trip_postcard",
      cat: "India Suite",
      title: "Shareable Road-Trip Postcard (PNG)",
      summary: "Exports a clean WhatsApp/IG-ready PNG card of any trip locally on canvas.",
      badge: "INDIA",
      badgeCls: "badge-accent",
      live: "Available via Share Card button inside Trip Log details.",
      how: [
        "Select any drive in Trip Log and tap Share Card to preview distance, duration, mileage, Fuel + Toll total, and route silhouette.",
        "Click Download PNG to save directly from your browser.",
      ],
      formula: "100% client-side HTML5 <canvas> render (zero uploads).",
      note: "Privacy Mode automatically hides the trip title and GPS route silhouette.",
    },
    {
      flag: "arai_cab_gauge",
      cat: "India Suite",
      title: "ARAI Claim & Car-vs-Cab Reality Gauge",
      summary: "Compares real mileage vs ARAI claim and all-in ₹/km vs local cab rates.",
      badge: "INDIA",
      badgeCls: "badge-ok",
      live: ind.arai_cab ? `ARAI ${ind.arai_cab.arai_kml} km/L · Cab ₹${ind.arai_cab.cab_rate_per_km}/km` : "Configurable in Smart Insights.",
      how: [
        "Open Smart Insights → ARAI Claim & Car-vs-Cab Reality Gauge to customize your ARAI reference and local Uber/Ola ₹/km rate.",
        "Compares real blended & highway economy plus estimated monthly savings vs cabs.",
      ],
      formula: "monthly_delta = (cab_rate_per_km − real_tco_per_km) × (avg_km_per_day × 30)",
      note: "Saved cleanly in app_meta JSON.",
    },
    {
      flag: "driving_streaks",
      cat: "India Suite",
      title: "Driving Streaks & 6-Month Fuel-Price Window",
      summary: "Highlights longest drive, best full tank, night run, top pump & price spread.",
      badge: "INDIA",
      badgeCls: "badge-accent",
      live: ind.streaks?.price_window_6m ? `6-mo range: ₹${ind.streaks.price_window_6m.min_l}–₹${ind.streaks.price_window_6m.max_l}/L` : "Aggregates inside Reports tab.",
      how: [
        "Appears inside Reports above the archive & calculator sections.",
        "Summarizes personal milestones across trips and fill-ups from the past 6 months.",
      ],
      formula: "Night run window: trip start 22:00–04:59 IST with distance ≥ 10 km.",
      note: "Trip titles and station names respect Privacy Mode masking.",
    },
    {
      flag: "breakdown_mode",
      cat: "India Suite",
      title: "One-Tap Offline Roadside Breakdown Screen",
      summary: "High-contrast emergency card with cached GPS, RSA, policy & ICE numbers.",
      badge: "INDIA",
      badgeCls: "badge-danger",
      live: "Accessible from Glovebox, Mobile More drawer (SOS), or Ctrl/⌘+K.",
      how: [
        "Tap Breakdown (Glovebox) or SOS (More drawer) for instant high-contrast read-aloud details: cached lat/lon, Maps link, policy number, blood group & 1-tap tel: buttons.",
        "Always reads cached location only — never wakes the car during a low-signal breakdown.",
      ],
      formula: "0 Wake Car calls · works offline via cached dashboard / Glovebox pack.",
      note: "All sensitive fields mask automatically when Privacy Mode is active.",
    },
    {
      flag: "bluelink_remote_controls",
      cat: "Telemetry",
      title: "Remote Car Controls (Lock / Engine / Climate / Lights)",
      summary: "PIN-protected, cooldown-gated Hyundai Bluelink remote actions modeled after the official app.",
      badge: "REMOTE",
      badgeCls: "badge-warn",
      live: "Accessible from Home Quick Strip (Remote) when enabled.",
      how: [
        "Supports Lock, Unlock, Start Engine (with 14.0–29.5°C slider, AC On/Off/Last Temp, Windscreen Defogger, Rear Window Heating & 5/10m duration), Stop Engine, Lights, and Lights / Horn.",
        "High-risk commands (Unlock, Start Engine, Lights / Horn) require explicit confirmation and display a ventilation warning before Start Engine.",
        "Every attempt enforces a 30-second persisted cooldown, never auto-retries on timeout, and writes a redacted audit line to Car Timeline.",
      ],
      formula: "POST /api/remote/command · CSRF + auth + 30s cooldown + ephemeral PIN",
      note: "PINs entered in the confirm box are never saved to localStorage, database, or logs. Demo Mode is completely simulated.",
    },
    {
      flag: "ui_v2_ia",
      cat: "System",
      title: "Simplified Layout (IA v2)",
      summary: "Streamlines 12 views into 5 intent pillars (Now, Drives & Timeline, Fuel & Costs, Care, Around) plus Reports/Flags utilities and 4 safe Feature-Flag Presets.",
      badge: "LAYOUT",
      badgeCls: "badge-info",
      live: "Switch live anytime via Sidebar Layout Pill, Mobile More Drawer, Settings → Account (Follow Flag / Classic / v2), or ?ui=v2 / ?ui=classic.",
      how: [
        "Groups related screens behind contextual sub-nav pills (Drives | Activity Timeline, Fuel Log | Costs & FASTag | Analysis, Glovebox & Tyres | Health & Reminders, Flags | Guide) identically across Web and Android.",
        "Adds 4 safe Feature-Flag Presets (Essential, Road-Tripper, India Pro, Power User) with diff confirmation before turning off flags. Sensitive toggles (Remote Car Controls, Optional phone trips, Online maps) always remain manual opt-in.",
        "Settings → Account includes Follow Flag so a local device override never silently locks out the synced ui_v2_ia server flag.",
      ],
      formula: "URL (?ui=v2|classic) → local override (Follow Flag resets it) → server flag (ui_v2_ia)",
      note: "Zero data migration or lost bookmarks — Demo Mode previews layout changes without overwriting your saved preference.",
    },
  ];
  return all.filter((item) => flags[item.flag] === true);
}

let activeCat = "All";
let searchQ = "";

function runSim() {
  const out = $("simOutput");
  const badge = $("simBadge");
  if (!out || !badge) return;
  const isImp = state.unit === "imperial";
  const dUnit = isImp ? "mi" : "km";
  const vUnit = isImp ? "gal" : "L";
  const eUnit = isImp ? "mpg" : "km/L";
  if ($("simDistLbl")) $("simDistLbl").textContent = `Distance Driven (${dUnit})`;
  if ($("simLitersLbl")) $("simLitersLbl").textContent = `Fuel Filled (${vUnit})`;
  const rawDist = Number($("simDist")?.value);
  const rawLit = Number($("simLiters")?.value);
  const badDist = !Number.isFinite(rawDist) || rawDist < 0;
  const badLit = !Number.isFinite(rawLit) || rawLit < 0;
  if ($("simDist")) {
    $("simDist").classList.toggle("calc-input-invalid", badDist);
    if (badDist) $("simDist").setAttribute("aria-invalid", "true");
    else $("simDist").removeAttribute("aria-invalid");
  }
  if ($("simLiters")) {
    $("simLiters").classList.toggle("calc-input-invalid", badLit);
    if (badLit) $("simLiters").setAttribute("aria-invalid", "true");
    else $("simLiters").removeAttribute("aria-invalid");
  }
  const dist = badDist ? 0 : rawDist;
  const lit = badLit ? 0 : rawLit;
  const full = Boolean($("simFull")?.checked);
  const missed = Boolean($("simMissed")?.checked);
  if (missed) {
    badge.textContent = "Chain Reset";
    badge.className = "badge badge-warn";
    out.textContent = `Missed previous fill-up ticked → cycle resets cleanly so missing fuel never creates a fake ${eUnit} spike. Next full fill starts a fresh baseline.`;
  } else if (!full) {
    badge.textContent = "Pending Cycle";
    badge.className = "badge badge-accent";
    out.textContent = `Partial fill-up: ${lit.toFixed(1)} ${vUnit} is banked into the pending cycle without dividing yet. Exact ${eUnit} calculates when you next fill to Full.`;
  } else if (dist <= 0 || lit <= 0) {
    badge.textContent = "Invalid";
    badge.className = "badge badge-danger";
    out.textContent = `Enter distance > 0 ${dUnit} and fuel > 0 ${vUnit}.`;
  } else {
    const eco = dist / lit;
    badge.textContent = "Exact Tank-to-Tank";
    badge.className = "badge badge-ok tabular-nums";
    out.textContent = `${dist.toFixed(1)} ${dUnit} ÷ ${lit.toFixed(2)} ${vUnit} = ${eco.toFixed(isImp ? 1 : 2)} ${eUnit} (exact full-to-full cycle, weighted into your lifetime average).`;
  }
}

export function renderGuidePage(data) {
  runSim();
  const host = $("guideContent");
  if (!host) return;
  const topics = buildTopics(data);
  const hasIndiaTopics = topics.some((t) => t.cat === "India Suite");
  const visibleCats = hasIndiaTopics ? [...CATEGORIES, "India Suite"] : CATEGORIES;
  if (activeCat === "India Suite" && !hasIndiaTopics) activeCat = "All";

  const catBar = $("guideCategoryBar");
  if (catBar) {
    catBar.innerHTML = visibleCats.map((c) => `
      <button type="button" class="subtab-btn ${activeCat === c ? "active" : ""}" aria-pressed="${activeCat === c}" data-guide-cat="${esc(c)}">${esc(c)}</button>
    `).join("");
    catBar.querySelectorAll("[data-guide-cat]").forEach((b) => {
      b.onclick = () => {
        activeCat = b.dataset.guideCat;
        renderGuidePage(data);
      };
    });
  }

  const q = searchQ.trim().toLowerCase();
  const filtered = topics.filter((t) => {
    if (activeCat !== "All" && t.cat !== activeCat) return false;
    if (!q) return true;
    return `${t.title} ${t.summary} ${t.cat} ${t.how.join(" ")} ${t.formula} ${t.note}`.toLowerCase().includes(q);
  });

  if ($("guideCountLabel")) {
    $("guideCountLabel").textContent = `${filtered.length} of ${topics.length} guides`;
  }

  host.innerHTML = filtered.length
    ? filtered.map((t, idx) => `
      <details class="card overflow-hidden" ${idx === 0 && !q ? "open" : ""}>
        <summary class="p-4 sm:p-5 flex flex-wrap items-start justify-between gap-3 cursor-pointer select-none">
          <div class="min-w-0 flex-1">
            <div class="flex flex-wrap items-center gap-2 mb-1">
              <span class="micro-label">${esc(t.cat)}</span>
              <span class="badge ${t.badgeCls}">${esc(t.badge)}</span>
            </div>
            <h3 class="text-sm sm:text-[15px] font-semibold text-primary">${esc(t.title)}</h3>
            <p class="text-xs text-muted mt-0.5">${esc(t.summary)}</p>
          </div>
          <span class="text-xs text-accent font-semibold shrink-0">Details ▾</span>
        </summary>
        <div class="px-4 sm:px-5 pb-5 pt-3 border-t space-y-3 text-xs" style="border-color:var(--border)">
          <div class="card-subtle px-3.5 py-2.5 text-[11.5px] font-medium text-primary tabular-nums">${esc(t.live)}</div>
          <div>
            <div class="micro-label mb-1.5">How It Works</div>
            <ul class="space-y-1.5 text-secondary leading-relaxed list-disc pl-5">
              ${t.how.map((line) => `<li>${esc(line)}</li>`).join("")}
            </ul>
          </div>
          <div>
            <div class="micro-label mb-1.5">Exact Formula / Rule</div>
            <pre class="p-3 rounded-lg text-[11px] leading-relaxed overflow-x-auto tabular-nums" style="background:var(--input-bg);color:var(--text-2);border:1px solid var(--border)">${esc(t.formula)}</pre>
          </div>
          <div class="text-[11.5px] text-muted leading-relaxed">
            <strong class="text-secondary">Note:</strong> ${esc(t.note)}
          </div>
        </div>
      </details>
    `).join("")
    : '<div class="card p-8 text-center text-xs text-muted">No guides match your search. Clear the filter to view all topics.</div>';
}

export function wireGuideEvents(getData) {
  const input = $("guideSearchInput");
  if (input) {
    input.addEventListener("input", () => {
      searchQ = input.value || "";
      renderGuidePage(getData());
    });
  }
  $("guideExpandAllBtn")?.addEventListener("click", () => {
    document.querySelectorAll("#guideContent details").forEach((d) => { d.open = true; });
  });
  $("guideCollapseAllBtn")?.addEventListener("click", () => {
    document.querySelectorAll("#guideContent details").forEach((d) => { d.open = false; });
  });

  ["simDist", "simLiters", "simFull", "simMissed"].forEach((id) => {
    const el = $(id);
    if (el) { el.addEventListener("input", runSim); el.addEventListener("change", runSim); }
  });
  runSim();
}
