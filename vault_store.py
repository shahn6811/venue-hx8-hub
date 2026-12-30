"""
Car Super-App Companion Store (v3):
- Digital Glovebox / Document Vault (RC, Insurance, PUC, Warranty, Service Bills w/ expiry reminders)
- Tyre Pressure & Rotation/Tread Tracker
- OBD-II ELM327 Telemetry Ingestion (Torque Pro / Car Scanner hook)
- Cached Reverse Geocoding (Nominatim polite lookup)
- Unified Chronological Car Life Timeline (interleaves Drives, Parked Dwell w/ 12V drain, Refuels, Costs, Alerts, Expiries)
- Side-by-side Trip Comparison
- Global Search (Command Palette Ctrl+K)
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import sqlite3
import threading
from typing import Any, Dict, List, Optional

from db_manager import write_once, DatabaseManager
from external_apis import fetch_nominatim_reverse

from time_utils import FMT, IST, now_ist_str as _now_str, parse_dt as _parse_dt


class CarSuperAppStore:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db
        self._lock = db._lock

    # ------------------------------------------------------------------
    # Digital Glovebox / Document Vault
    # ------------------------------------------------------------------
    def list_documents(self, vehicle_id: Optional[int] = None) -> List[Dict[str, Any]]:
        today = datetime.now(IST).date()
        sql = "SELECT * FROM documents WHERE deleted_at IS NULL "
        params: tuple = ()
        if vehicle_id is not None:
            sql += "AND COALESCE(vehicle_id, 1) = ? "
            params = (vehicle_id,)
        sql += "ORDER BY CASE WHEN expiry_date IS NULL OR expiry_date='' THEN 1 ELSE 0 END, expiry_date ASC, id DESC"
        with self._lock, self.db.connect() as conn:
            rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
        for d in rows:
            d["days_until_expiry"] = None
            d["status"] = "ok"
            if d.get("expiry_date"):
                dt = _parse_dt(d["expiry_date"])
                if dt:
                    diff = (dt.date() - today).days
                    d["days_until_expiry"] = diff
                    d["status"] = "expired" if diff < 0 else ("expiring_soon" if diff <= 30 else "ok")
        return rows

    def validate_document_payload(self, payload: Dict[str, Any]) -> None:
        title = str(payload.get("title") or "").strip()
        if not title:
            raise ValueError("Document title is required.")
        parsed = {}
        for dk in ("issue_date", "expiry_date"):
            raw = (payload.get(dk) or "").strip()
            if raw:
                dt = _parse_dt(f"{raw[:10]} 00:00:00")
                if dt is None:
                    raise ValueError(f"{dk} must be a valid YYYY-MM-DD date.")
                parsed[dk] = dt.date()
        if "issue_date" in parsed and "expiry_date" in parsed and parsed["expiry_date"] < parsed["issue_date"]:
            raise ValueError("expiry_date cannot be earlier than issue_date.")

    def save_document(self, payload: Dict[str, Any], doc_id: Optional[int] = None, *, operation=None) -> Dict[str, Any]:
        with self._lock, self.db.connect() as conn:
            if doc_id is not None:
                existing = conn.execute(
                    "SELECT * FROM documents WHERE id=? AND deleted_at IS NULL",
                    (doc_id,),
                ).fetchone()
                if not existing:
                    raise LookupError("Document not found.")
                merged = {
                    "title": existing["title"] if "title" not in payload else payload.get("title"),
                    "doc_type": existing["doc_type"] if "doc_type" not in payload else (payload.get("doc_type") or "Other"),
                    "doc_number": existing["doc_number"] if "doc_number" not in payload else payload.get("doc_number"),
                    "issue_date": existing["issue_date"] if "issue_date" not in payload else payload.get("issue_date"),
                    "expiry_date": existing["expiry_date"] if "expiry_date" not in payload else payload.get("expiry_date"),
                    "notes": existing["notes"] if "notes" not in payload else payload.get("notes"),
                }
                self.validate_document_payload(merged)
                title = str(merged["title"] or "").strip()
                issue_date = (str(merged["issue_date"] or "").strip()[:10]) or None
                expiry_date = (str(merged["expiry_date"] or "").strip()[:10]) or None
                conn.execute(
                    """
                    UPDATE documents SET title=?, doc_type=?, doc_number=?, issue_date=?, expiry_date=?, notes=?
                    WHERE id=? AND deleted_at IS NULL
                    """,
                    (
                        title, merged["doc_type"] or "Other",
                        (str(merged["doc_number"] or "").strip()) or None,
                        issue_date, expiry_date,
                        (str(merged["notes"] or "").strip()) or None,
                        doc_id,
                    ),
                )
                did = doc_id
            else:
                self.validate_document_payload(payload)
                title = str(payload.get("title") or "").strip()
                issue_date = (payload.get("issue_date") or "").strip()[:10] or None
                expiry_date = (payload.get("expiry_date") or "").strip()[:10] or None
                cur = write_once(conn, operation,
                    """
                    INSERT INTO documents (vehicle_id, title, doc_type, doc_number, issue_date, expiry_date, filename, original_name, mime_type, notes, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(payload.get("vehicle_id") or 1), title,
                        payload.get("doc_type") or "Other",
                        (payload.get("doc_number") or "").strip() or None,
                        issue_date, expiry_date,
                        payload.get("filename"), payload.get("original_name"), payload.get("mime_type"),
                        (payload.get("notes") or "").strip() or None, _now_str(),
                    ),
                )
                did = cur.lastrowid
            return dict(conn.execute("SELECT * FROM documents WHERE id=?", (did,)).fetchone())

    def soft_delete_document(self, doc_id: int) -> bool:
        with self._lock, self.db.connect() as conn:
            return conn.execute("UPDATE documents SET deleted_at=? WHERE id=? AND deleted_at IS NULL", (_now_str(), doc_id)).rowcount > 0

    # ------------------------------------------------------------------
    # Tyre Pressure, Tread & Rotation Tracker
    # ------------------------------------------------------------------
    def list_tyre_logs(self, vehicle_id: Optional[int] = None) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM tyre_logs WHERE deleted_at IS NULL "
        params: tuple = ()
        if vehicle_id is not None:
            sql += "AND COALESCE(vehicle_id, 1) = ? "
            params = (vehicle_id,)
        sql += "ORDER BY event_time DESC, id DESC"
        with self._lock, self.db.connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def save_tyre_log(self, payload: Dict[str, Any], *, operation=None) -> Dict[str, Any]:
        def _f(k: str, hi: Optional[float] = None) -> Optional[float]:
            v = payload.get(k)
            if v in (None, ""):
                return None
            f = float(v)
            if not math.isfinite(f) or f < 0:
                raise ValueError(f"{k} must be a non-negative finite number.")
            if hi is not None and f > hi:
                raise ValueError(f"{k} must be <= {hi}.")
            return f
        ev_type = str(payload.get("event_type") or "inspection").strip().lower()
        if ev_type not in ("inspection", "air_check", "rotation", "alignment", "balancing", "puncture", "replacement"):
            raise ValueError("Invalid tyre event_type.")
        ev_time = str(payload.get("event_time") or _now_str()).strip()
        if len(ev_time) == 16:
            ev_time += ":00"
        if _parse_dt(ev_time) is None:
            raise ValueError("event_time must be a valid YYYY-MM-DD HH:MM:SS timestamp.")
        with self._lock, self.db.connect() as conn:
            cur = write_once(conn, operation,
                """
                INSERT INTO tyre_logs (
                    vehicle_id, event_time, odometer_km, event_type,
                    fl_psi, fr_psi, rl_psi, rr_psi, spare_psi,
                    fl_tread_mm, fr_tread_mm, rl_tread_mm, rr_tread_mm, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(payload.get("vehicle_id") or 1), ev_time, _f("odometer_km"),
                    ev_type,
                    _f("fl_psi", 80.0), _f("fr_psi", 80.0), _f("rl_psi", 80.0), _f("rr_psi", 80.0), _f("spare_psi", 80.0),
                    _f("fl_tread_mm", 20.0), _f("fr_tread_mm", 20.0), _f("rl_tread_mm", 20.0), _f("rr_tread_mm", 20.0),
                    (payload.get("notes") or "").strip() or None,
                ),
            )
            return dict(conn.execute("SELECT * FROM tyre_logs WHERE id=?", (cur.lastrowid,)).fetchone())

    def update_tyre_log(self, log_id: int, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        def _f(k: str, current: Any, hi: Optional[float] = None) -> Optional[float]:
            if k not in payload:
                return current
            v = payload.get(k)
            if v in (None, ""):
                return None
            f = float(v)
            if not math.isfinite(f) or f < 0:
                raise ValueError(f"{k} must be a non-negative finite number.")
            if hi is not None and f > hi:
                raise ValueError(f"{k} must be <= {hi}.")
            return f
        with self._lock, self.db.connect() as conn:
            row = conn.execute("SELECT * FROM tyre_logs WHERE id=? AND deleted_at IS NULL", (log_id,)).fetchone()
            if not row:
                return None
            ex = dict(row)
            ev_type = str(payload.get("event_type") if "event_type" in payload else ex["event_type"] or "inspection").strip().lower()
            if ev_type not in ("inspection", "air_check", "rotation", "alignment", "balancing", "puncture", "replacement"):
                raise ValueError("Invalid tyre event_type.")
            ev_time = str(payload.get("event_time") if payload.get("event_time") else ex["event_time"]).strip()
            if len(ev_time) == 16:
                ev_time += ":00"
            if _parse_dt(ev_time) is None:
                raise ValueError("event_time must be a valid YYYY-MM-DD HH:MM:SS timestamp.")
            notes = (payload.get("notes") or "").strip() or None if "notes" in payload else ex["notes"]
            conn.execute(
                """
                UPDATE tyre_logs SET
                    event_time=?, odometer_km=?, event_type=?,
                    fl_psi=?, fr_psi=?, rl_psi=?, rr_psi=?, spare_psi=?,
                    fl_tread_mm=?, fr_tread_mm=?, rl_tread_mm=?, rr_tread_mm=?, notes=?
                WHERE id=? AND deleted_at IS NULL
                """,
                (
                    ev_time, _f("odometer_km", ex["odometer_km"]), ev_type,
                    _f("fl_psi", ex["fl_psi"], 80.0), _f("fr_psi", ex["fr_psi"], 80.0),
                    _f("rl_psi", ex["rl_psi"], 80.0), _f("rr_psi", ex["rr_psi"], 80.0),
                    _f("spare_psi", ex["spare_psi"], 80.0),
                    _f("fl_tread_mm", ex["fl_tread_mm"], 20.0), _f("fr_tread_mm", ex["fr_tread_mm"], 20.0),
                    _f("rl_tread_mm", ex["rl_tread_mm"], 20.0), _f("rr_tread_mm", ex["rr_tread_mm"], 20.0),
                    notes, log_id,
                ),
            )
            return dict(conn.execute("SELECT * FROM tyre_logs WHERE id=?", (log_id,)).fetchone())

    def soft_delete_tyre_log(self, log_id: int) -> bool:
        with self._lock, self.db.connect() as conn:
            return conn.execute("UPDATE tyre_logs SET deleted_at=? WHERE id=? AND deleted_at IS NULL", (_now_str(), log_id)).rowcount > 0

    # ------------------------------------------------------------------
    # OBD-II Companion Samples (ELM327 / Torque Pro / Car Scanner)
    # ------------------------------------------------------------------
    def record_obd_sample(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        def _f(k: str, lo: Optional[float] = None, hi: Optional[float] = None) -> Optional[float]:
            v = payload.get(k)
            if v in (None, ""):
                return None
            f = float(v)
            if not math.isfinite(f):
                raise ValueError(f"{k} must be a finite number.")
            if lo is not None and f < lo:
                raise ValueError(f"{k} must be >= {lo}.")
            if hi is not None and f > hi:
                raise ValueError(f"{k} must be <= {hi}.")
            return f
        ts = str(payload.get("recorded_at") or _now_str()).strip()[:19].replace("T", " ")
        if _parse_dt(ts) is None:
            raise ValueError("recorded_at must be a valid YYYY-MM-DD HH:MM:SS timestamp.")
        secret_keys = {"password", "token", "vin", "passcode", "api_key", "authorization"}
        sanitized_raw = json.dumps({k: v for k, v in payload.items() if str(k).lower() not in secret_keys})
        if len(sanitized_raw.encode("utf-8")) > 16384:
            raise ValueError("OBD sample payload too large (max 16 KB).")
        with self._lock, self.db.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO obd_samples (
                    vehicle_id, recorded_at, rpm, speed_kmh, coolant_c, throttle_pct,
                    engine_load_pct, intake_c, voltage_v, fuel_trim_pct, maf_gs, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(payload.get("vehicle_id") or 1), ts,
                    _f("rpm", 0.0, 12000.0), _f("speed_kmh", 0.0, 350.0),
                    _f("coolant_c", -40.0, 200.0), _f("throttle_pct", 0.0, 100.0),
                    _f("engine_load_pct", 0.0, 100.0), _f("intake_c", -40.0, 150.0),
                    _f("voltage_v", 0.0, 30.0), _f("fuel_trim_pct", -100.0, 100.0),
                    _f("maf_gs", 0.0, 1000.0),
                    sanitized_raw,
                ),
            )
            return {"ok": True, "id": cur.lastrowid, "recorded_at": ts}

    def get_obd_summary(self, limit: int = 60) -> Dict[str, Any]:
        with self._lock, self.db.connect() as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM obd_samples").fetchone()[0]
            rows = [dict(r) for r in conn.execute("SELECT * FROM obd_samples ORDER BY recorded_at DESC LIMIT ?", (limit,)).fetchall()]
        rows.reverse()
        return {"count": cnt, "latest": rows[-1] if rows else None, "samples": rows}

    # ------------------------------------------------------------------
    # Cached Reverse Geocoding (Nominatim polite cache)
    # ------------------------------------------------------------------
    def reverse_geocode(self, lat: float, lon: float) -> Dict[str, Any]:
        lk, lok = f"v2:{lat:.4f}", f"v2:{lon:.4f}"
        with self._lock, self.db.connect() as conn:
            row = conn.execute("SELECT place_name FROM geocode_cache WHERE lat_key=? AND lon_key=?", (lk, lok)).fetchone()
            if row:
                return {"place_name": row["place_name"], "cached": True}
        name = fetch_nominatim_reverse(lat, lon)
        if name:
            with self._lock, self.db.connect() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO geocode_cache (lat_key, lon_key, place_name, updated_at) VALUES (?, ?, ?, ?)",
                    (lk, lok, name, _now_str()),
                )
            return {"place_name": name, "cached": False}
        return {"place_name": f"{lat:.4f}, {lon:.4f}", "cached": False}

    # ------------------------------------------------------------------
    # Unified Chronological Car Life Timeline (Drives + Dwell + Refuels + Costs + Alerts)
    # ------------------------------------------------------------------
    def build_timeline(
        self,
        trips: List[Dict[str, Any]],
        refuels: List[Dict[str, Any]],
        costs: List[Dict[str, Any]],
        events: List[Dict[str, Any]],
        documents: List[Dict[str, Any]],
        tyre_logs: List[Dict[str, Any]],
        group_by: str = "day",
        kind_filter: str = "all",
        query: str = "",
        offset: int = 0,
        limit: int = 60,
    ) -> Dict[str, Any]:
        items: List[Dict[str, Any]] = []

        # 1. Driving sessions (sorted chronologically to compute Parked/Dwell intervals between drives!)
        trips_asc = sorted([t for t in trips if t.get("start_time")], key=lambda t: str(t["start_time"]))
        for i, t in enumerate(trips_asc):
            if kind_filter in ("all", "trip"):
                s_nm, e_nm = t.get("start_name"), t.get("end_name")
                source_labels = {
                    "bluelink": "Bluelink drive",
                    "phone_fused": "Phone GPS drive",
                    "phone_only": "Phone GPS only",
                    "manual": "Manual trip",
                }
                if s_nm and e_nm:
                    subtitle = f"{s_nm} → {e_nm}"
                elif s_nm or e_nm:
                    subtitle = str(s_nm or e_nm)
                else:
                    src = str(t.get("source") or "drive")
                    subtitle = source_labels.get(src, src.replace("_", " ").title())
                items.append({
                    "kind": "trip",
                    "timestamp": t["start_time"],
                    "end_time": t.get("end_time"),
                    "title": t.get("title") or "Drive",
                    "subtitle": subtitle,
                    "distance_km": t.get("distance_km"),
                    "duration_min": t.get("duration_min"),
                    "cost_inr": t.get("trip_cost"),
                    "avg_kml": t.get("trip_avg_kml"),
                    "max_speed_kmh": t.get("max_speed_kmh"),
                    "badge": t.get("status") if t.get("status") in ("active", "recovered") else t.get("source"),
                    "ref": {"id": t["id"], "source": t["source"]},
                })

            # Compute Dwell / Parked interval between consecutive drives (when gap >= 10m and <= 14d)
            if kind_filter in ("all", "dwell") and i + 1 < len(trips_asc):
                nxt = trips_asc[i + 1]
                if t.get("status") != "active" and t.get("end_time"):
                    t_end = _parse_dt(t["end_time"])
                    t_nxt = _parse_dt(nxt["start_time"])
                    if t_end and t_nxt and t.get("status") != "recovered" and nxt.get("status") != "recovered":
                        dwell_min = (t_nxt - t_end).total_seconds() / 60.0
                        if 10.0 <= dwell_min <= 14 * 1440:
                            b0, b1 = t.get("end_battery_pct"), nxt.get("start_battery_pct")
                            drain = (b0 - b1) if (b0 is not None and b1 is not None and 0 <= (b0 - b1) <= 35) else None
                            drain_day = round((drain / (dwell_min / 1440.0)), 1) if (drain is not None and dwell_min >= 60) else None
                            items.append({
                                "kind": "dwell",
                                "timestamp": t["end_time"],
                                "end_time": nxt["start_time"],
                                "title": "Parked",
                                "subtitle": f"At {t.get('end_name')}" if t.get("end_name") else "Between drives",
                                "duration_min": round(dwell_min, 1),
                                "battery_drain_pct": drain,
                                "battery_drain_per_day": drain_day,
                                "badge": "parked",
                            })

        # 2. Refuels
        if kind_filter in ("all", "fuel"):
            for r in refuels:
                if not r.get("event_time"):
                    continue
                fuel_type = r.get("fuel_type") or "Petrol"
                liters = r.get("liters_actual")
                items.append({
                    "kind": "fuel",
                    "timestamp": r["event_time"],
                    "title": f"Refuel — {liters} L {fuel_type}" if liters is not None else f"Refuel — {fuel_type}",
                    "subtitle": r.get("station") or r.get("city") or "Fuel fill-up",
                    "liters_actual": liters,
                    "fuel_type": fuel_type,
                    "cost_inr": r["effective_cost_inr"] if r.get("effective_cost_inr") is not None else r.get("cost_inr"),
                    "avg_kml": r.get("computed_kml"),
                    "odometer_km": r.get("odometer_km"),
                    "badge": r.get("status_badge"),
                    "ref": {"id": r["id"]},
                })

        # 3. Costs / Income
        if kind_filter in ("all", "cost"):
            for c in costs:
                if not c.get("event_time"):
                    continue
                items.append({
                    "kind": "cost",
                    "timestamp": c["event_time"],
                    "title": c["title"],
                    "subtitle": c.get("category_name") or "Expense",
                    "cost_inr": c["amount"],
                    "is_income": c.get("is_income", False),
                    "odometer_km": c.get("odometer_km"),
                    "badge": "income" if c.get("is_income") else c.get("category_name"),
                    "ref": {"id": c["id"]},
                })

        # 4. Tyre logs
        if kind_filter in ("all", "tyre"):
            tyre_labels = {
                "inspection": "PSI Check",
                "air_check": "Air Top-Up",
                "rotation": "Rotation",
                "alignment": "Alignment & Balance",
                "balancing": "Wheel Balancing",
                "puncture": "Puncture Repair",
                "replacement": "Replacement",
            }
            def _psi(val: Any) -> str:
                return str(val) if val is not None else "—"
            for tl in tyre_logs:
                if not tl.get("event_time"):
                    continue
                ev_type = str(tl.get("event_type") or "inspection")
                items.append({
                    "kind": "tyre",
                    "timestamp": tl["event_time"],
                    "title": f"Tyres: {tyre_labels.get(ev_type, ev_type.replace('_', ' ').title())}",
                    "subtitle": f"FL {_psi(tl.get('fl_psi'))} / FR {_psi(tl.get('fr_psi'))} / RL {_psi(tl.get('rl_psi'))} / RR {_psi(tl.get('rr_psi'))} PSI",
                    "odometer_km": tl.get("odometer_km"),
                    "badge": tyre_labels.get(ev_type, ev_type.replace("_", " ")),
                })

        # 5. Documents expiry alerts
        if kind_filter in ("all", "document"):
            for doc in documents:
                if doc.get("expiry_date") and doc.get("status") in ("expired", "expiring_soon"):
                    items.append({
                        "kind": "document",
                        "timestamp": doc["expiry_date"] + " 09:00:00",
                        "title": f"Doc {doc['status'].replace('_', ' ').title()}: {doc['title']}",
                        "subtitle": doc.get("doc_type") or "Glovebox",
                        "badge": doc["status"],
                    })

        # 6. Smart Alerts (exclude noisy journey_started/ended duplicates)
        if kind_filter in ("all", "alert"):
            for ev in events:
                if not ev.get("event_time"):
                    continue
                if ev.get("event_type") in ("journey_started", "journey_ended", "refuel_detected"):
                    continue
                raw_ev = str(ev.get("event_type") or "alert").replace("_", " ").title()
                ev_title = (
                    raw_ev.replace("12v", "12V")
                    .replace("Csv", "CSV")
                    .replace("Gps", "GPS")
                    .replace("Puc", "PUC")
                )
                items.append({
                    "kind": "alert",
                    "timestamp": ev["event_time"],
                    "title": ev_title,
                    "subtitle": ev.get("message") or "",
                    "severity": ev.get("severity", "info"),
                    "badge": ev.get("severity", "info"),
                })

        # Filter by search query
        q = query.strip().lower()
        if q:
            items = [it for it in items if q in f"{it.get('title','')} {it.get('subtitle','')} {it.get('badge','')} {it.get('timestamp','')}".lower()]

        items.sort(key=lambda x: str(x.get("timestamp") or ""), reverse=True)
        total = len(items)
        page = items[offset : offset + limit]

        # Group by Day / Week / Month / Year
        if group_by not in ("day", "week", "month", "year"):
            group_by = "day"
        grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for it in page:
            ts = str(it.get("timestamp") or "")
            if group_by == "year":
                key = ts[:4]
            elif group_by == "month":
                key = ts[:7]
            elif group_by == "week":
                dt = _parse_dt(ts)
                if dt:
                    y, w, _ = dt.isocalendar()
                    key = f"{y}-W{w:02d}"
                else:
                    key = ts[:10]
            else:
                key = ts[:10]
            grouped[key].append(it)

        groups = [{"group": k, "items": v} for k, v in grouped.items()]
        return {"total": total, "offset": offset, "limit": limit, "groups": groups}

    # ------------------------------------------------------------------
    # Global Search (Command Palette Ctrl+K)
    # ------------------------------------------------------------------
    def global_search(self, query: str) -> List[Dict[str, Any]]:
        q = f"%{query.strip().lower()}%"
        results: List[Dict[str, Any]] = []
        with self._lock, self.db.connect() as conn:
            for r in conn.execute("SELECT id, title, start_time, distance_km FROM external_trips WHERE deleted_at IS NULL AND (LOWER(COALESCE(title,'')) LIKE ? OR LOWER(COALESCE(start_name,'')) LIKE ? OR LOWER(COALESCE(end_name,'')) LIKE ? OR LOWER(COALESCE(notes,'')) LIKE ?) LIMIT 8", (q, q, q, q)).fetchall():
                results.append({"type": "trip", "tab": "journeys", "id": r["id"], "source": "import", "title": r["title"], "meta": f"{(r['start_time'] or '')[:10]} • {r['distance_km']} km"})
            for r in conn.execute("SELECT id, label, start_time, distance_km FROM journeys WHERE LOWER(COALESCE(label,'')) LIKE ? OR LOWER(start_time) LIKE ? LIMIT 6", (q, q)).fetchall():
                results.append({"type": "trip", "tab": "journeys", "id": r["id"], "source": "bluelink", "title": r["label"] or f"Live Drive #{r['id']}", "meta": f"{(r['start_time'] or '')[:10]} • {r['distance_km']} km"})
            for r in conn.execute("SELECT id, event_time, station, notes, cost_inr FROM refuel_events WHERE deleted_at IS NULL AND (LOWER(COALESCE(station,'')) LIKE ? OR LOWER(COALESCE(notes,'')) LIKE ? OR LOWER(event_time) LIKE ?) LIMIT 8", (q, q, q)).fetchall():
                results.append({"type": "fuel", "tab": "fuel", "id": r["id"], "title": r["station"] or f"Fill-up {(r['event_time'] or '')[:10]}", "meta": f"₹{r['cost_inr'] or 0}"})
            for r in conn.execute("SELECT id, title, event_time, amount FROM costs WHERE deleted_at IS NULL AND (LOWER(title) LIKE ? OR LOWER(COALESCE(notes,'')) LIKE ?) LIMIT 6", (q, q)).fetchall():
                results.append({"type": "cost", "tab": "costs", "id": r["id"], "title": r["title"], "meta": f"{(r['event_time'] or '')[:10]} • ₹{r['amount']}"})
            for r in conn.execute("SELECT id, title, doc_type, expiry_date FROM documents WHERE deleted_at IS NULL AND (LOWER(title) LIKE ? OR LOWER(COALESCE(doc_type,'')) LIKE ?) LIMIT 6", (q, q)).fetchall():
                results.append({"type": "document", "tab": "vault", "id": r["id"], "title": r["title"], "meta": f"{r['doc_type']} {r['expiry_date'] or ''}"})
        return results[:25]
