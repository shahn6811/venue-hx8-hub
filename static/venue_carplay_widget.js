// Variables used by Scriptable.
// These must be at the very top of the file. Do not edit.
// icon-color: deep-purple; icon-glyph: car;

/**
 * Venue HX8 Hub v3.3.0 — iPhone & iOS 26+ CarPlay Dashboard Widget (Scriptable)
 * Works over your private Tailscale HTTPS URL with offline caching.
 * Zero Apple Developer fee & zero CarPlay entitlement needed on iOS 26+.
 *
 * Setup:
 *  1. Install free "Scriptable" from the App Store on your iPhone 13.
 *  2. Create a new script named "Venue HX8" and paste this entire file.
 *  3. Keep Tailscale ON on your iPhone.
 *  4. Add a Scriptable widget (Small) to your iPhone Home Screen, pick script "Venue HX8".
 *  5. On iOS 26+, open Settings > General > CarPlay > [Your Car] > Widgets
 *     and add the Scriptable widget stack slot!
 */

const BASE_URL = "https://desktop-37nol79.tailb1b44a.ts.net";
const API_URL = `${BASE_URL}/api/dashboard?period=all`;
const CACHE_NAME = "venue_hx8_carplay_cache.json";

const fm = FileManager.local();
const cachePath = fm.joinPath(fm.documentsDirectory(), CACHE_NAME);

async function loadData() {
  try {
    const req = new Request(API_URL);
    req.timeoutInterval = 8;
    req.headers = { Accept: "application/json" };
    const data = await req.loadJSON();
    if (data && data.latest) {
      fm.writeString(cachePath, JSON.stringify({ savedAt: Date.now(), data }));
      return { data, offline: false };
    }
  } catch (_) {
    // Fall back to cached snapshot when PC is asleep or signal drops
  }

  if (fm.fileExists(cachePath)) {
    try {
      const cached = JSON.parse(fm.readString(cachePath));
      if (cached && cached.data) {
        return { data: cached.data, offline: true, savedAt: cached.savedAt };
      }
    } catch (_) {}
  }
  return { data: null, offline: true };
}

function windowIssuesText(latest) {
  if (!latest || !latest.windows) return "";
  const map = {
    front_right: "FR",
    front_left: "FL",
    rear_left: "RL",
    rear_right: "RR",
  };
  const out = [];
  for (const [k, w] of Object.entries(latest.windows)) {
    if (w && (w.open || w.level > 0)) {
      out.push(`${map[k] || k}${w.open ? " open" : ` L${w.level}`}`);
    }
  }
  return out.join(" ");
}

function formatAge(ts) {
  if (!ts) return "";
  const mins = Math.max(0, Math.round((Date.now() - ts) / 60000));
  if (mins < 60) return `${mins}m ago`;
  return `${Math.round(mins / 60)}h ago`;
}

function makeWidget(payload) {
  const w = new ListWidget();
  w.url = BASE_URL;

  const grad = new LinearGradient();
  grad.locations = [0, 1];
  grad.colors = [new Color("#0d0b1a"), new Color("#191433")];
  w.backgroundGradient = grad;
  w.setPadding(12, 14, 12, 14);
  w.refreshAfterDate = new Date(Date.now() + 5 * 60 * 1000);

  if (!payload.data || !payload.data.latest) {
    const t = w.addText("VENUE HX8");
    t.font = Font.boldSystemFont(11);
    t.textColor = new Color("#a78bfa");
    w.addSpacer(6);
    const m = w.addText("Hub Offline");
    m.font = Font.heavySystemFont(18);
    m.textColor = Color.white();
    const s = w.addText("Check Tailscale & PC server");
    s.font = Font.systemFont(11);
    s.textColor = new Color("#94a3b8");
    return w;
  }

  const d = payload.data;
  const latest = d.latest;
  const stats = (d.fuelio && d.fuelio.stats) || {};
  const smart = d.smart || {};

  const fuelPct =
    latest.fuel_pct_smoothed != null
      ? latest.fuel_pct_smoothed
      : latest.fuel_pct != null
        ? latest.fuel_pct
        : 0;
  const estL = ((fuelPct / 100) * 45).toFixed(1);
  const avgKml = stats.weighted_avg_kml != null ? Number(stats.weighted_avg_kml) : null;
  const realDte =
    (smart.range_comparison && smart.range_comparison.real_dte_km != null
      ? Math.round(smart.range_comparison.real_dte_km)
      : avgKml
        ? Math.round((fuelPct / 100) * 45 * avgKml)
        : null);
  const midDte = latest.range_km != null ? Math.round(latest.range_km) : null;
  const odo = latest.odometer_km != null ? `${Number(latest.odometer_km).toFixed(0)} km` : "--";
  const bat = latest.battery_12v_pct != null ? `${latest.battery_12v_pct}%` : "--";
  const winAlert = windowIssuesText(latest);
  const status = !latest.all_locked
    ? "UNLOCKED"
    : winAlert
      ? `WIN ${winAlert}`
      : "LOCKED";
  const badgeColor = payload.offline
    ? new Color("#fbbf24")
    : latest.activity === "driving"
      ? new Color("#34d399")
      : new Color("#a78bfa");
  const badgeText = payload.offline
    ? `CACHE ${formatAge(payload.savedAt)}`
    : (latest.activity || "PARKED").toUpperCase();

  // Header
  const hdr = w.addStack();
  hdr.centerAlignContent();
  const title = hdr.addText("VENUE HX8");
  title.font = Font.heavySystemFont(10);
  title.textColor = new Color("#c4b5fd");
  hdr.addSpacer();
  const pill = hdr.addText(badgeText);
  pill.font = Font.boldSystemFont(9);
  pill.textColor = badgeColor;

  w.addSpacer(6);

  // Big Fuel %
  const hero = w.addStack();
  hero.bottomAlignContent();
  const fuelNum = hero.addText(`${fuelPct}%`);
  fuelNum.font = Font.heavySystemFont(34);
  fuelNum.textColor = fuelPct <= 20 ? new Color("#f87171") : Color.white();
  hero.addSpacer(6);
  const fuelMeta = hero.addStack();
  fuelMeta.layoutVertically();
  const lTxt = fuelMeta.addText(`~${estL} L`);
  lTxt.font = Font.boldSystemFont(11);
  lTxt.textColor = new Color("#94a3b8");
  const dteTxt = fuelMeta.addText(
    realDte != null ? `${realDte} km real` : midDte != null ? `${midDte} km` : "--"
  );
  dteTxt.font = Font.semiboldSystemFont(10);
  dteTxt.textColor = new Color("#34d399");

  w.addSpacer(4);

  // Progress bar
  const barBg = w.addStack();
  barBg.backgroundColor = new Color("#2e2654");
  barBg.cornerRadius = 3;
  barBg.size = new Size(0, 6);
  const fillPct = Math.max(0.05, Math.min(1, fuelPct / 100));
  const barFill = barBg.addStack();
  barFill.backgroundColor = fuelPct <= 20 ? new Color("#ef4444") : new Color("#8b5cf6");
  barFill.cornerRadius = 3;
  barFill.size = new Size(Math.round(130 * fillPct), 6);
  barBg.addSpacer();

  w.addSpacer(8);

  // Bottom 2-row compact stats
  const r1 = w.addStack();
  const sOdo = r1.addText(`ODO ${odo}`);
  sOdo.font = Font.boldSystemFont(10);
  sOdo.textColor = new Color("#e2e8f0");
  r1.addSpacer();
  const sBat = r1.addText(`12V ${bat}`);
  sBat.font = Font.boldSystemFont(10);
  sBat.textColor = latest.battery_pre_warning ? new Color("#fbbf24") : new Color("#34d399");

  w.addSpacer(3);

  const r2 = w.addStack();
  const sAvg = r2.addText(avgKml != null ? `${avgKml.toFixed(2)} km/L` : "MID --");
  sAvg.font = Font.semiboldSystemFont(10);
  sAvg.textColor = new Color("#c4b5fd");
  r2.addSpacer();
  const sLock = r2.addText(status);
  sLock.font = Font.boldSystemFont(9);
  sLock.textColor = status === "LOCKED" ? new Color("#94a3b8") : new Color("#fbbf24");

  return w;
}

const payload = await loadData();
const widget = makeWidget(payload);

if (config.runsInWidget) {
  Script.setWidget(widget);
} else {
  await widget.presentSmall();
}
Script.complete();
