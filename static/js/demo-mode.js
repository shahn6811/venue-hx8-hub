/**
 * Zero-DB-impact Buyer Sandbox Demo Mode & Privacy Masking helpers.
 * Lets any prospective buyer, friend, or owner preview the full Car OS UI
 * with synthetic sample data without exposing or modifying the real SQLite DB.
 */

export function isPrivacyMode() {
  return localStorage.getItem("venue_privacy") === "1";
}

export function setPrivacyMode(on) {
  localStorage.setItem("venue_privacy", on ? "1" : "0");
}

export function maskText(str) {
  if (!isPrivacyMode() || !str) return str;
  return String(str)
    .replace(/\b[A-Z]{2}\s*\d{2}\s*[A-Z]{1,2}\s*\d{4}\b/gi, "•• •• ••••")
    .replace(/\b\d{2}\s*BH\s*\d{4}\s*[A-Z]{1,2}\b/gi, "•• BH ••••")
    .replace(/\bMAL[A-Z0-9]{14}\b/g, "MAL••••••••••••••")
    .replace(/(-?\d{1,2}\.\d{4,})\s*,\s*(-?\d{1,3}\.\d{4,})/g, "XX.XXXX, XX.XXXX")
    .replace(/Dec-\d+-[A-Z]+/gi, "BILL-XXXXXX");
}

export function maskStation(name) {
  if (!isPrivacyMode() || !name) return name;
  return "Fuel Station (Masked)";
}

export function buildDemoDashboard() {
  const now = new Date();
  const iso = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")} ${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}:00`;
  const ago = (mins) => iso(new Date(now.getTime() - mins * 60000));
  const daysAgo = (days) => iso(new Date(now.getTime() - days * 86400000));

  const snaps = [];
  for (let i = 15; i >= 0; i--) {
    snaps.push({
      id: 1000 - i,
      vehicle_time: ago(i * 18),
      source: "cached",
      odometer_km: Number((12480.5 - i * 2.1).toFixed(1)),
      fuel_pct: 68 + Math.round(i * 0.4),
      fuel_pct_smoothed: 68 + Math.round(i * 0.4),
      range_km: 412 + i * 3,
      avg_drive_kml: Number((14.2 + (i % 4) * 0.4).toFixed(1)),
      avg_refuel_kml: 13.8,
      avg_accum_kml: 13.6,
      battery_12v_pct: 89 - (i % 3),
      wheel_speed_kmh: i === 0 ? 0 : 28 + (i % 5) * 9,
      fine_dust_pm: 22 + (i % 4) * 6,
      activity: i === 0 ? "parked" : "driving",
      lat: 28.6139 + (i * 0.002),
      lon: 77.2090 + (i * 0.0025),
    });
  }
  const latest = {
    ...snaps[snaps.length - 1],
    battery_warning_level: 65,
    battery_pre_warning: false,
    low_fuel_warning: false,
    tire_pressure_low: false,
    oil_level_warning: false,
    brake_fluid_warning: false,
    washer_fluid_low: false,
    fob_low_battery: false,
    all_locked: true,
    doors_ok: true,
    any_window_open: false,
    hood_open: false,
    trunk_open: false,
    sunroof_open: false,
    driving_mode: "Eco",
    hvac_temp_c: 22.0,
    fine_dust_level: 1,
    air_cleaning: true,
    location_time: ago(3),
    doors: {
      front_left: { open: false, locked: true, role: "Passenger" },
      front_right: { open: false, locked: true, role: "Driver" },
      rear_left: { open: false, locked: true, role: "Rear Left" },
      rear_right: { open: false, locked: true, role: "Rear Right" },
    },
    windows: {
      front_left: { open: false, level: 0 },
      front_right: { open: false, level: 0 },
      rear_left: { open: false, level: 0 },
      rear_right: { open: false, level: 0 },
    },
    tires: {
      front_left: { low: false, pressure: 33 },
      front_right: { low: false, pressure: 33 },
      rear_left: { low: false, pressure: 32 },
      rear_right: { low: false, pressure: 32 },
    },
  };

  const refuels = [
    { id: 1, event_time: daysAgo(6), odometer_km: 12340, distance_since_prev_km: 412, liters_actual: 29.8, price_per_l: 96.72, cost_inr: 2882.26, effective_cost_inr: 2882.26, discount: 0, fuel_type: "Petrol 95", full_tank: 1, missed_prev: false, status_badge: "full", computed_kml: 13.83, station: "Highway Express Fuel (Demo)", city: "Metro North", lat: 28.62, lon: 77.21, weather_temp_c: 24, weather_desc: "Clear sky", notes: "Demo receipt entry", attachments: [] },
    { id: 2, event_time: daysAgo(21), odometer_km: 11928, distance_since_prev_km: 398, liters_actual: 28.1, price_per_l: 95.40, cost_inr: 2680.74, effective_cost_inr: 2680.74, discount: 0, fuel_type: "Petrol 91", full_tank: 1, missed_prev: false, status_badge: "full", computed_kml: 14.16, station: "City Center Pump (Demo)", city: "Central", lat: 28.60, lon: 77.22, weather_temp_c: 26, weather_desc: "Partly cloudy", notes: "Auto-cut fill", attachments: [] },
    { id: 3, event_time: daysAgo(37), odometer_km: 11530, distance_since_prev_km: 430, liters_actual: 31.2, price_per_l: 96.10, cost_inr: 2998.32, effective_cost_inr: 2998.32, discount: 0, fuel_type: "95 E20", full_tank: 1, missed_prev: false, status_badge: "full", computed_kml: 13.78, station: "Ring Road Station (Demo)", city: "West", lat: 28.59, lon: 77.18, weather_temp_c: 27, weather_desc: "Sunny", notes: "", attachments: [] },
  ];

  const trips = [
    { uid: "bluelink:901", id: 901, title: "Morning Airport Run", start_time: ago(180), end_time: ago(120), distance_km: 34.6, duration_min: 52, avg_speed_kmh: 39.9, max_speed_kmh: 78.4, trip_cost: 241.5, source: "bluelink", status: "completed", category_id: 2, category_name: "Work", start_lat: 28.6139, start_lon: 77.2090, end_lat: 28.5562, end_lon: 77.1000, point_count: 2 },
    { uid: "bluelink:902", id: 902, title: "Weekend Expressway Drive", start_time: daysAgo(2), end_time: daysAgo(2), distance_km: 142.0, duration_min: 128, avg_speed_kmh: 66.6, max_speed_kmh: 98.2, trip_cost: 991.2, source: "bluelink", status: "completed", category_id: 1, category_name: "Private", start_lat: 28.6139, start_lon: 77.2090, end_lat: 28.4595, end_lon: 77.0266, point_count: 2 },
    { uid: "import:903", id: 903, title: "City Errands", start_time: daysAgo(4), end_time: daysAgo(4), distance_km: 14.2, duration_min: 38, avg_speed_kmh: 22.4, max_speed_kmh: 49.0, trip_cost: 99.1, source: "import", status: "completed", category_id: 1, category_name: "Private", start_lat: null, start_lon: null, end_lat: null, end_lon: null, point_count: 0 },
  ];

  return {
    demo_mode: true,
    latest,
    snapshots: snaps,
    journeys: trips,
    events: [
      { id: 1, event_time: ago(10), event_type: "JOURNEY_ENDED", severity: "info", message: "Demo trip completed: 34.6 km (avg 39.9 km/h)." },
      { id: 2, event_time: daysAgo(1), event_type: "AIR_QUALITY", severity: "success", message: "Cabin air purifier active — PM2.5 healthy (22)." },
    ],
    documents: [
      { id: 1, title: "Comprehensive Insurance 2026-27", doc_type: "Insurance", doc_number: "POL-DEMO-8821", issue_date: "2026-04-01", expiry_date: "2027-03-31", days_until_expiry: 96, status: "ok", notes: "Zero-dep • RSA included", filename: null },
      { id: 2, title: "Pollution Under Control (PUC)", doc_type: "PUC", doc_number: "PUC-DEMO-4402", issue_date: "2026-06-15", expiry_date: "2027-06-14", days_until_expiry: 171, status: "ok", notes: "Valid across India", filename: null },
    ],
    tyre_logs: [
      { id: 1, event_time: daysAgo(9), event_type: "inspection", odometer_km: 12210, fl_psi: 33, fr_psi: 33, rl_psi: 32, rr_psi: 32, spare_psi: 34, fl_tread_mm: 6.4, fr_tread_mm: 6.4, rl_tread_mm: 6.6, rr_tread_mm: 6.6, notes: "Nitrogen top-up" },
    ],
    obd: { count: 0, latest: null, samples: [] },
    geofences: [],
    trash_count: 0,
    backups: { integrity: "ok", schema_version: 3, db_size_bytes: 245760, daily_count: 7, weekly_count: 4 },
    settings: { auto_poll_enabled: true, driving_interval_s: 25, idle_interval_s: 180, sleep_interval_s: 600, force_cooldown_s: 120, tank_capacity_l: 45, journey_gap_min: 15, refuel_jump_pct: 12, low_12v_alert_pct: 65, high_dust_alert: 100, monthly_budget_inr: 12000, reimburse_rate_per_km: 12, merge_stop_gap_min: 6, track_business_mileage: false, notify_quiet_hours: true },
    poller: { activity: "parked", state: "idle", interval_s: 180, next_poll_in_s: 95, force_cooldown_remaining_s: 0, wake_attempts_24h: 0, wake_budget_24h: 6, wake_budget_remaining: 6, battery_12v_safety: { state: "ok", battery_12v_pct: 84, min_pct: 65, max_stale_hours: 24, daily_budget: 6 }, last_error: "" },
    analytics: {
      total_snapshots: 428,
      fuel_remaining_l_est: 30.6,
      since_refuel_km: 140.5,
      parked_drain_pct: 1,
      parked_hours: 14,
      alerts: [],
      active_journey: null,
      maintenance: [
        { item_name: "Engine Oil & Filter", interval_km: 10000, next_due_km: 20000, remaining_km: 7520 },
        { item_name: "Wheel Alignment & Rotation", interval_km: 10000, next_due_km: 15000, remaining_km: 2520 },
      ],
    },
    fuelio: {
      vehicles: [{ id: 1, name: "Demo Turbo SUV", make: "AutoPulse", model: "2026 Demo", year: 2026, plate: "DEMO • 0000", tank_capacity_l: 45 }],
      cost_categories: [{ id: 1, name: "Service" }, { id: 2, name: "Wash" }, { id: 3, name: "Parking" }, { id: 4, name: "Toll" }],
      trip_categories: [{ id: 1, name: "Private" }, { id: 2, name: "Work" }],
      period_choices: [{ id: "all", label: "All time" }, { id: "month", label: "This month" }, { id: "ytd", label: "Year-To-Date" }],
      active_period: "all",
      refuels,
      draft_refuels: [],
      costs: [
        { id: 1, event_time: daysAgo(12), title: "Ceramic Foam Wash", category_id: 2, category_name: "Wash", amount: 850, is_income: false, odometer_km: 12150 },
        { id: 2, event_time: daysAgo(4), title: "FASTag Highway Toll", category_id: 4, category_name: "Toll", amount: 340, is_income: false, odometer_km: 12410 },
      ],
      trips,
      reminders: [
        { id: 1, source: "custom", title: "Insurance Renewal", category: "Insurance", due_date: "2027-03-31", remaining_km: null, remaining_days: 96, status: "ok", notes: "Demo policy reminder" },
      ],
      visited_stations: [
        { name: "Highway Express Fuel (Demo)", visits: 5, total_liters: 148, total_spend: 14210, last_price_l: 96.72, avg_kml: 13.8, lat: 28.62, lon: 77.21 },
        { name: "City Center Pump (Demo)", visits: 3, total_liters: 84, total_spend: 8013, last_price_l: 95.4, avg_kml: 14.2, lat: 28.60, lon: 77.22 },
      ],
      fav_stations: [],
      stats: {
        weighted_avg_kml: 13.92,
        last_kml: 13.83,
        best_kml: 15.10,
        worst_kml: 12.10,
        total_fuel_spend: 8561.32,
        total_fuel_liters: 89.1,
        total_other_expense: 1190,
        total_income: 0,
        fuel_cost_per_km: 6.98,
        non_fuel_cost_per_km: 0.97,
        all_fill_spend_per_km: 6.98,
        tco_per_km: 7.95,
        est_cost_per_km: 6.98,
        last_fuel_price: 96.72,
        last_fuel_type: "Petrol 95",
        last_price_days_ago: 6,
        fill_count: 3,
        draft_count: 0,
        all_trips_count: 3,
        all_trips_dist_km: 190.8,
        live_timed_km: 190.8,
        recovered_gap_km: 0,
        all_trips_min: 218,
        all_trips_cost: 1331.8,
        all_trips_avg_speed: 52.5,
      },
      period_trip_summary: { count: 3, distance_km: 190.8, duration_min: 218, total_cost: 1331.8, avg_speed_kmh: 52.5 },
      trends: {
        consumption_points: refuels.map((r) => ({ date: r.event_time.slice(0, 10), kml: r.computed_kml, odo: r.odometer_km, fuel_type: r.fuel_type })),
        price_by_type: [
          {
            fuel_type: "Petrol 95",
            last: 96.72,
            avg: 96.07,
            min: 95.40,
            max: 96.72,
            change_pct: 1.2,
            points: refuels.map((r) => ({ date: r.event_time.slice(0, 10), price: r.price_per_l })),
          },
        ],
        monthly: [
          { month: "2026-10", fuel_spend: 4200, fuel_liters: 43.8, other_cost: 650, trip_count: 14, trip_dist_km: 410, trip_min: 540 },
          { month: "2026-11", fuel_spend: 3900, fuel_liters: 40.5, other_cost: 350, trip_count: 16, trip_dist_km: 465, trip_min: 610 },
          { month: "2026-12", fuel_spend: 2882.26, fuel_liters: 29.8, other_cost: 1190, trip_count: 11, trip_dist_km: 312, trip_min: 410 },
        ],
        weekly_trips: [
          { week: "2026-W52", trips: 3, distance_km: 190.8, duration_min: 218, cost: 1331.8 },
        ],
        cost_by_category: [
          { name: "Fuel", total: 8561.32, color: "#8b5cf6" },
          { name: "Wash", total: 850, color: "#06b6d4" },
          { name: "Toll", total: 340, color: "#f59e0b" },
        ],
      },
      year_in_review: {
        year: "2026",
        fill_count: 14,
        total_liters: 412.5,
        fuel_spend_inr: 39810,
        other_spend_inr: 4200,
        odo_distance_km: 5740,
        trip_count: 41,
        trip_distance_km: 5740,
        avg_kml: 13.92,
        best_kml: 15.10,
        cheapest_price_l: 94.8,
        priciest_price_l: 98.2,
        longest_trip: { title: "Weekend Expressway Drive", distance_km: 318.4, date: daysAgo(2) },
      },
    },
    smart: {
      is_bluelink_vehicle: true,
      avg_km_per_day: 31.4,
      velocity_basis_days: 60,
      velocity_confidence: "high",
      tracked_coverage_pct: 61.2,
      driving_score_avg: 92,
      range_comparison: { mid_dte_km: 412, real_world_dte_km: 426, delta_km: 14, days_to_refuel: 13.6, predicted_refuel_date: "2027-01-08" },
      budget: { budget_inr: 12000, spent_inr: 4072, projected_inr: 5120, used_pct: 33.9, month: "2026-12", early_month: false },
      work_deduction: { work_trips: 1, work_km: 34.6, deduction_inr: 415.2, rate_per_km: 12 },
      efficiency_drift: { baseline_kml: 13.92, recent_3_avg_kml: 13.92, baseline_includes_recent: false, delta_pct: 0.4, status: "steady", avg_speed_kmh: 52.5, speed_context: "highway" },
      grade_comparison: [
        { fuel_type: "Petrol 91", fills: 6, total_liters: 168.2, avg_price_l: 95.4, avg_kml: 14.16, cost_per_km: 6.74, cycles_measured: 6, sample_status: "tie" },
        { fuel_type: "Petrol 95", fills: 5, total_liters: 145.6, avg_price_l: 96.72, avg_kml: 13.83, cost_per_km: 6.99, cycles_measured: 5, sample_status: "tie" },
      ],
      station_ranking: [
        { name: "Highway Express Fuel (Demo)", last_price_l: 96.72, avg_kml: 13.83 },
        { name: "City Center Pump (Demo)", last_price_l: 95.4, avg_kml: 14.16 },
      ],
      service_forecasts: [
        { item_name: "Engine Oil & Filter", remaining_km: 7520, est_due_date: "2027-08-18", est_days_left: 236 },
        { item_name: "Wheel Alignment & Rotation", remaining_km: 2520, est_due_date: "2027-03-14", est_days_left: 79 },
      ],
      parking: { is_parked: true, lat: 28.6139, lon: 77.2090, location_time: ago(3), locked: true, geofence: "Home Garage (Demo)", google_maps_url: "https://maps.google.com/?q=28.6139,77.2090" },
      fetch_audit: {
        battery_drain_risk: "Safe · 0 wakes (24h)",
        cached_polls: 428,
        modem_wake_calls_24h: 0,
        modem_wake_calls_total: 0,
        vehicle_data_age_min: 3,
        gps_lag_vs_vehicle_min: 4,
        truth_matrix: [
          { metric: "Live Odometer, Fuel %, 12V, Doors, HVAC", source: "LIVE", detail: "Synthetic demo telemetry for buyer preview." },
          { metric: "Tank-to-Tank Math & Grade Comparison", source: "REAL IMPORT", detail: "Sample multi-fill economy dataset." },
        ],
      },
      heatmap: {
        peak_hour: 18,
        peak_day: "Sat",
        by_hour: Array.from({ length: 24 }, (_, hour) => ({ hour, trips: hour >= 8 && hour <= 20 ? (hour % 4) + 1 : 0 })),
        by_day: ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"].map((day, i) => ({ day, distance_km: [120, 95, 110, 140, 165, 210, 180][i] })),
      },
      merge_suggestions: [],
      battery_forecast: { current_pct: 89, warning_threshold_pct: 65, drop_pct_per_day: 0.9, days_to_warning: 26, segments_analyzed: 4, total_parked_hours: 48.5, confidence: "high", health_status: "Healthy" },
      city_highway_split: {
        total_classified_km: 190.8,
        modes: [
          { key: "city", label: "City (<25 km/h)", min_kmh: null, max_kmh: 25, trips: 1, distance_km: 14.2, pct: 7, avg_kml: 11.4 },
          { key: "mixed", label: "Mixed (25–48 km/h)", min_kmh: 25, max_kmh: 48, trips: 1, distance_km: 34.6, pct: 18, avg_kml: 13.8 },
          { key: "highway", label: "Highway (≥48 km/h)", min_kmh: 48, max_kmh: null, trips: 1, distance_km: 142.0, pct: 75, avg_kml: 15.1 },
        ],
      },
    },
    feature_flags: {
      hybrid_gps: false, external_location: false,
      smart_insights: true, battery_forecast: true, city_highway_split: true, parking_note: true,
      receipt_parser: true, fastag_webhook: true, trip_planner: true, trip_split: true,
      costs_tab: true, stations_tab: true, emergency_card: true, valet_guard: true,
      service_brief: true, home_widget: true, app_lock: true, offsite_backups: true,
      report_center: true, route_planner: true,
      geo_resilience: false, air_quality_compare: false, enhanced_routing: false,
      receipt_ocr: false, expo_push_alerts: false, sentry_telemetry: false,
      toll_trip_match: false, e20_breakeven: false, bunk_trust_tags: false, india_doc_presets: false,
      service_checklist: false, wash_care_counter: false, seasonal_coach: false, highway_corridors: false,
      asc_bill_auditor: false, fastag_wallet: false, pump_blackbox: false, resale_dossier: false,
      trip_postcard: false, arai_cab_gauge: false, driving_streaks: false, breakdown_mode: false, work_trips: false, live_gps_locate: false, ai_assistant: false,
    },
    feature_registry: [
      { key: "hybrid_gps", label: "Optional phone trips", group: "System", description: "Unavailable in demo.", default: false, applies_to: "Both", enabled: false },
      { key: "external_location", label: "Online maps and place names", group: "System", description: "Unavailable in demo.", default: false, applies_to: "Both", enabled: false },
      { key: "smart_insights", label: "Smart Insights", group: "Telemetry", description: "Real vs MID range, refuel predictor, efficiency drift, grade comparison & heatmaps.", default: true, applies_to: "Both", enabled: true },
      { key: "battery_forecast", label: "12V Self-Discharge Forecast", group: "Telemetry", description: "Estimates parked %/day drop and days until hitting the low-12V warning threshold.", default: true, applies_to: "Both", enabled: true },
      { key: "city_highway_split", label: "City vs Highway Context", group: "Telemetry", description: "Auto-tags trips/cycles as City, Mixed, or Highway so traffic doesn't skew comparisons.", default: true, applies_to: "Both", enabled: true },
      { key: "parking_note", label: "Offline Pillar Note & Timer", group: "Automation", description: "Basement parking spot note (e.g. B2 · Pillar 14) with optional meter countdown timer.", default: true, applies_to: "Both", enabled: true },
      { key: "receipt_parser", label: "Receipt / UPI Text Parser", group: "Automation", description: "Paste fuel SMS, UPI payment text, or pump receipt copy to auto-fill Cost, L, ₹/L & Station.", default: true, applies_to: "Both", enabled: true },
      { key: "fastag_webhook", label: "FASTag Toll Auto-Logger", group: "Automation", description: "Webhook endpoint + setup guide for iOS Shortcuts / MacroDroid toll SMS auto-import.", default: true, applies_to: "Both", enabled: true },
      { key: "trip_planner", label: "Pre-Trip Range & Pump Planner", group: "Ownership", description: "Checks if current fuel covers a trip using real economy + finds pumps along the route.", default: true, applies_to: "Both", enabled: true },
      { key: "trip_split", label: "Road-Trip Cost Split", group: "Ownership", description: "Splits fuel, FASTag tolls & other expenses by passengers with WhatsApp-ready share text.", default: true, applies_to: "Both", enabled: true },
      { key: "costs_tab", label: "Costs & All-In TCO", group: "Ownership", description: "Tracks non-fuel costs, FASTag, wash, parking, service, income & all-in ₹/km.", default: true, applies_to: "Both", enabled: true },
      { key: "stations_tab", label: "Petrol Stations & Nearby", group: "Ownership", description: "OSM nearby search, favorite pumps, price history & one-tap navigation.", default: true, applies_to: "Both", enabled: true },
      { key: "report_center", label: "Report Center (8 PDF/CSV Reports)", group: "Ownership", description: "Seller's Report, Custom Report, TCO + Depreciation, Trip Log PDF/CSV, Annual, Efficiency & Maintenance.", default: true, applies_to: "Both", enabled: true },
      { key: "route_planner", label: "A→B Route Planner & Pumps", group: "Ownership", description: "OSRM driving route with ETA, real-world fuel needed, ₹ cost & petrol stations along the route ($0).", default: true, applies_to: "Both", enabled: true },
      { key: "geo_resilience", label: "Resilient Geo, Mirrors & Dark Tiles", group: "System", description: "Free-only: persistent DB cache, Overpass mirror fallback, themed OpenStreetMap Dark/Light tiles (or native CartoDB when CARTO_BASEMAPS_API_KEY is set), and optional free-tier Geoapify/LocationIQ.", default: false, applies_to: "Both", enabled: false },
      { key: "air_quality_compare", label: "Outside AQI vs Cabin PM2.5", group: "Telemetry", description: "Zero-key Open-Meteo Air Quality comparison against cabin fine dust.", default: false, applies_to: "Both", enabled: false },
      { key: "enhanced_routing", label: "Free OpenRouteService Routing", group: "Ownership", description: "Free-only: optional ORS_API_KEY routing with zero-key OSRM fallback.", default: false, applies_to: "Both", enabled: false },
      { key: "receipt_ocr", label: "Fuel Bill Photo OCR Auto-Fill", group: "Automation", description: "Free-only: bill photo OCR via free-tier Gemini / OCR.space. Never auto-saves.", default: false, applies_to: "Both", enabled: false },
      { key: "expo_push_alerts", label: "Native Expo Push Relay", group: "System", description: "Zero-key Expo Push relay endpoint for native alerts.", default: false, applies_to: "Both", enabled: false },
      { key: "sentry_telemetry", label: "Optional Sentry Error Tracking", group: "System", description: "Free-tier Sentry error tracking with VIN/token/GPS scrubbing.", default: false, applies_to: "Web", enabled: false },
      { key: "emergency_card", label: "Offline Glovebox & Emergency Card", group: "Safety & Care", description: "Zero-signal Hyundai RSA, insurer helpline, policy #, ICE contact & blood group card.", default: true, applies_to: "Both", enabled: true },
      { key: "valet_guard", label: "Valet / Service Center Guard", group: "Safety & Care", description: "Alerts on geofence exit, speed cap breach, or after-hours movement (0 extra wakes).", default: true, applies_to: "Both", enabled: true },
      { key: "service_brief", label: "1-Tap Service Visit Brief", group: "Safety & Care", description: "Printable 1-page Hyundai service brief with odo trend, warnings, tyres & reminders.", default: true, applies_to: "Both", enabled: true },
      { key: "home_widget", label: "Launcher Home Widget Sync", group: "System", description: "Controls native Android Home Widget sync status card and launcher telemetry updates.", default: true, applies_to: "Mobile", enabled: true },
      { key: "app_lock", label: "Local Passcode Lock on Resume", group: "System", description: "Allows locking the mobile app after returning from background (>2 min idle).", default: true, applies_to: "Mobile", enabled: true },
      { key: "offsite_backups", label: "Automated Off-Site Backups", group: "System", description: "Displays weekly GitHub Actions off-site backup status & download guide in Reports.", default: true, applies_to: "Web", enabled: true },
      { key: "toll_trip_match", label: "Door-to-Door Trip Cost (Fuel + Tolls)", group: "India Suite", description: "Matches FASTag toll debits to trips by timestamp.", default: false, applies_to: "Both", enabled: false },
      { key: "e20_breakeven", label: "E20 vs. XP95 Break-Even Verdict", group: "India Suite", description: "Required mileage gain to justify premium fuel over regular/E20.", default: false, applies_to: "Both", enabled: false },
      { key: "bunk_trust_tags", label: "Trusted / COCO Bunk Tags", group: "India Suite", description: "Tag petrol pumps as Trusted, COCO, Pit Stop, or Avoid.", default: false, applies_to: "Both", enabled: false },
      { key: "india_doc_presets", label: "Indian Paperwork Presets", group: "India Suite", description: "1-tap PUC, Insurance IDV/NCB/Zero-Dep, and FASTag KYC presets.", default: false, applies_to: "Web", enabled: false },
      { key: "service_checklist", label: "Pre-Service ASC & Pickup Checklist", group: "India Suite", description: "Handover and pickup checklist for Hyundai ASC visits.", default: false, applies_to: "Web", enabled: false },
      { key: "wash_care_counter", label: "Since Last Wash & Dust Counter", group: "India Suite", description: "Tracks km, trips, and dust spikes since last Wash entry.", default: false, applies_to: "Both", enabled: false },
      { key: "seasonal_coach", label: "Seasonal Indian Care Coach", group: "India Suite", description: "Summer, monsoon, and smog care tips from cached sensors.", default: false, applies_to: "Both", enabled: false },
      { key: "highway_corridors", label: "Highway Corridor Profiles", group: "India Suite", description: "Repeat corridor avg duration, mileage, and Fuel + Toll cost.", default: false, applies_to: "Both", enabled: false },
      { key: "asc_bill_auditor", label: "ASC Bill Auditor (Estimate vs Actual)", group: "India Suite", description: "Compares quote vs invoice and flags >10% variance.", default: false, applies_to: "Web", enabled: false },
      { key: "fastag_wallet", label: "FASTag Wallet & Low-Balance Guard", group: "India Suite", description: "Tracks estimated FASTag balance from your costs log.", default: false, applies_to: "Both", enabled: false },
      { key: "pump_blackbox", label: "Traffic-Adjusted Pump Quality Alert", group: "India Suite", description: "Compares burned tanks within the same speed context.", default: false, applies_to: "Web", enabled: false },
      { key: "resale_dossier", label: "Verified Resale / Buyer Dossier", group: "India Suite", description: "Adds continuity checks to Seller's Report PDF.", default: false, applies_to: "Web", enabled: false },
      { key: "trip_postcard", label: "Shareable Road-Trip Postcard (PNG)", group: "India Suite", description: "Client-side PNG trip summary card (Privacy-safe).", default: false, applies_to: "Web", enabled: false },
      { key: "arai_cab_gauge", label: "ARAI Claim & Car-vs-Cab Gauge", group: "India Suite", description: "Real mileage vs ARAI and ownership ₹/km vs cab rate.", default: false, applies_to: "Both", enabled: false },
      { key: "driving_streaks", label: "Driving Streaks & Fuel-Price Timing", group: "India Suite", description: "Longest drive, best tank, night run, top pump & 6-mo price range.", default: false, applies_to: "Both", enabled: false },
      { key: "breakdown_mode", label: "One-Tap Roadside Breakdown Screen", group: "India Suite", description: "Offline emergency card with cached GPS, RSA, policy & ICE.", default: false, applies_to: "Web", enabled: false },
      { key: "live_gps_locate", label: "Manual Live GPS Locate Probe (Experimental)", group: "Telemetry", description: "Manual 1-shot GET /location probe (5m cooldown, 6/24h cap, 0 auto-retries).", default: false, applies_to: "Web", enabled: false },
      { key: "bluelink_remote_controls", label: "Remote Car Controls (Lock / Engine / Climate / Lights)", group: "Telemetry", description: "PIN-protected, cooldown-gated Hyundai Bluelink remote actions. Off by default.", default: false, applies_to: "Web", enabled: false },
      { key: "work_trips", label: "Work / Private Trip Tagging & Deduction", group: "Ownership", description: "Work/Private chips, quick-tag pills, tag toggle, and mileage deduction card. Off by default.", default: false, applies_to: "Web", enabled: false },
      { key: "ai_assistant", label: "AI Copilot (Ask AI Drawer)", group: "System", description: "Free-tier Gemini assistant with live context, streaming & draft actions. Off by default.", default: false, applies_to: "Both", enabled: false },
      { key: "ui_v2_ia", label: "Simplified Layout (IA v2)", group: "System", description: "Streamlined 5-pillar navigation + flag presets + instant Classic/v2 switcher.", default: false, applies_to: "Both", enabled: false },
    ],
    india: {
      toll_match: { trip_tolls: {}, unmatched_count: 0, total_tolls_logged: 1, total_matched_inr: 0 },
      e20_breakeven: { base_grade: "Petrol 91", premium_grade: "Petrol 95", base_price_l: 95.4, premium_price_l: 96.72, base_kml: 14.16, premium_kml: 13.83, base_cpk: 6.74, premium_cpk: 6.99, req_gain_pct: 1.38, actual_gain_pct: -2.33, delta_cpk: 0.25, monthly_delta_inr: 235, monthly_km_basis: 942, status: "base_wins", verdict: "Petrol 91 is cheaper by ~₹235/mo (needs +1.38% km/L to break even)." },
      bunk_tags: {},
      wash_care: { last_wash_title: "Foam Wash (Demo)", last_wash_date: daysAgo(9), last_wash_odo: 12180, km_since: 300, days_since: 9, trips_since: 6, highway_trips_since: 1, dust_spikes_since: 0, urgency: "ok", message: "Paint & underbody look fresh." },
      seasonal_coach: { season: "Winter / Smog", month: 12, headline: "Cool mornings, fog visibility & peak AQI stress cabin filters.", tips: [{ kind: "tyres", severity: "info", text: "Cold air drops pressure ~1 PSI per 5°C — verify 33/33/32/32 PSI." }, { kind: "aqi", severity: "warn", text: "Use cabin recirculation in heavy smog; inspect PM2.5 filter every 5,000 km." }] },
      corridors: [{ key: "demo", label: "Weekend Expressway (Demo)", trips: 3, avg_km: 142.0, avg_min: 148, avg_kml: 15.1, best_kml: 15.6, avg_fuel_inr: 908, avg_toll_inr: 320, avg_total_inr: 1228 }],
      asc_audit: { visits: [], flagged_count: 0, total_service_inr: 0, avg_variance_pct: null },
      fastag_wallet: { est_balance_inr: 840, total_recharges_inr: 1000, total_tolls_inr: 160, anchor_balance_inr: null, anchor_at: null, low_threshold_inr: 500, avg_toll_per_highway_km: 2.25, status: "ok" },
      pump_blackbox: [],
      resale_dossier: { odo_monotonic: true, odo_points_checked: 14, max_odo_jump_km: 412, tyre_check_count: 3, avg_days_between_tyre_checks: 45, service_count: 1, doc_valid_count: 3, doc_expired_count: 0, doc_expiring_count: 1, trusted_bunks_count: 1 },
      arai_cab: { arai_kml: 18.3, cab_rate_per_km: 18.0, real_avg_kml: 13.92, real_hwy_kml: 15.1, pct_of_arai: 76.1, pct_hwy_of_arai: 82.5, real_tco_per_km: 7.82, savings_per_km_vs_cab: 10.18, monthly_delta_vs_cab_inr: 9590, monthly_km_basis: 942 },
      streaks: { longest_trip: { title: "Weekend Expressway Drive", distance_km: 318.4, date: daysAgo(2) }, best_tank: { kml: 15.1, station: "Highway Express Fuel (Demo)", date: daysAgo(6) }, quietest_night_run: null, top_pump: { name: "City Center Pump (Demo)", visits: 6 }, price_window_6m: { min_l: 94.8, max_l: 98.2, spread_l: 3.4, samples: 14 } },
      baselines: { arai_kml: 18.3, cab_rate_per_km: 18.0, fastag_low_inr: 500 },
    },
    parking_note: { pillar: "B2 · Pillar 14", note: "Near North Lift (Demo)", timer_ends_at: new Date(now.getTime() + 90 * 60000).toISOString() },
    emergency_card: { rsa_name: "Hyundai Road Side Assistance", rsa_phone: "1800-11-4645", insurer_name: "Demo General Insurance", insurer_phone: "1800-100-200", policy_number: "DEMO-POL-2026", towing_phone: "1800-11-4645", ice_name: "Emergency Contact", ice_phone: "+91-90000-00000", blood_group: "O+" },
    valet_mode: { enabled: false, max_speed_kmh: 60, radius_m: 500, alerts: [] },
    fastag_webhook: { configured: false, recent_count: 1 },
    ownership_value: { purchase_price_inr: 1350000, current_value_inr: 1180000 },
    remote_status: { enabled: false, pin_configured: false, cooldown_s: 30, cooldown_remaining_s: 0, recent: [] },
    locate_status: { enabled: false, fresh_driving: false, today: 0, budget_24h: 6, remaining_24h: 6, cooldown_s: 300, cooldown_remaining_s: 0, circuit_remaining_s: 0, last_outcome: null, last_http_status: null, last_res_code: "", last_tz_detected: "" },
  };
}
