"""Phone-only trip stream. No vehicle client, polling, geocoding or journey rebuilds."""
import math
import re
import time

DAY = 86400000
TRIP = re.compile(r"[a-zA-Z0-9_-]{12,64}")


def _number(value, low, high):
    return type(value) in (int, float) and low <= value <= high and math.isfinite(value)


def save_points(db, points):
    now = int(time.time() * 1000)
    if not isinstance(points, list) or not 1 <= len(points) <= 60:
        raise ValueError("Expected 1 to 60 phone fixes.")
    args = []
    for p in points:
        if (not isinstance(p, dict) or not isinstance(p.get("trip"), str)
                or not TRIP.fullmatch(p["trip"]) or type(p.get("t")) is not int
                or not now - 7*DAY <= p["t"] <= now + 30000
                or not _number(p.get("lat"), -90, 90) or not _number(p.get("lon"), -180, 180)
                or (p["lat"] == 0 and p["lon"] == 0)
                or not _number(p.get("a"), 0, 50)
                or not _number(p.get("s"), 0, 250)
                or type(p.get("end", False)) is not bool):
            raise ValueError("Invalid, inaccurate or expired phone fix.")
        args.extend((p["trip"], p["t"], round(p["lat"], 6), round(p["lon"], 6),
                     round(p["a"], 1), round(p["s"], 1), int(p.get("end", False))))
    # Atomic, idempotent replay, even when a stop reaches the hub before its original sample.
    sql = ("INSERT INTO phone_fixes(trip,t,lat,lon,accuracy,speed,ended) VALUES "
           + ",".join(["(?,?,?,?,?,?,?)"] * len(points))
           + " ON CONFLICT(trip,t) DO UPDATE SET ended=max(phone_fixes.ended,excluded.ended)")
    with db._lock, db.connect() as conn:
        statements = [(sql, args), ("DELETE FROM phone_fixes WHERE t < ?", (now - 30*DAY,))]
        if hasattr(conn, "execute_batch"):
            conn.execute_batch(statements)
        else:
            for query, params in statements:
                conn.execute(query, params)
    return {"accepted": len(points)}


def prune_tracks(db):
    with db._lock, db.connect() as conn:
        conn.execute("DELETE FROM phone_fixes WHERE t < ?", (int(time.time()*1000) - 30*DAY,))


def read_track(db, selected=None, offset=0):
    if selected and not TRIP.fullmatch(selected):
        raise ValueError("Invalid trip id.")
    now = int(time.time()*1000)
    since = now - 30*DAY
    with db._lock, db.connect() as conn:
        vehicle = conn.execute("""
            SELECT lat, lon, location_time FROM telemetry_snapshots
            WHERE datetime(location_time) <= datetime('now','+335 minutes') AND lat IS NOT NULL AND lon IS NOT NULL
            ORDER BY location_time DESC LIMIT 1""").fetchone()
        summary = """SELECT trip, min(t) AS start, max(t) AS last, max(ended) AS ended, count(*) AS fixes
                     FROM phone_fixes WHERE t>=? """
        trips = [dict(row) for row in conn.execute(
            summary + "GROUP BY trip ORDER BY last DESC, trip LIMIT 21 OFFSET ?", (since, offset)).fetchall()]
        more = len(trips) > 20
        trips = trips[:20]
        current = next((r for r in trips if r["trip"] == selected), None) if selected else (trips[0] if trips else None)
        if selected and not current:
            row = conn.execute(summary + "AND trip=? GROUP BY trip", (since, selected)).fetchone()
            if row:
                current = dict(row)
                trips.append(current)
        route = []
        if current:
            # Downsample long routes for the viewer. Always include the final pin.
            step = max(1, math.ceil(current["fixes"] / 500))
            route = [dict(r) for r in conn.execute("""
                SELECT t, lat, lon, accuracy, speed FROM (
                   SELECT t, lat, lon, accuracy, speed, row_number() OVER (ORDER BY t) AS n
                   FROM phone_fixes WHERE trip=? AND t>=? AND t<=?
                ) WHERE (n-1) % ? = 0 OR t=? ORDER BY t""",
                (current["trip"], since, current["last"], step, current["last"])).fetchall()]
    for r in trips:
        age = now - r["last"]
        r["state"] = ("ended" if r.pop("ended") else
                      "stale" if age > 45000 else "live")
    return {"now": now, "more": more, "vehicle": dict(vehicle) if vehicle and not (selected or offset) else None, "trips": trips,
            "current": current, "route": route}


def read_live_phone_trip(db, max_age_ms=180000):
    """Return active unended phone GPS trip summary if latest fix is recent (<=3 min)."""
    now = int(time.time() * 1000)
    since = now - max_age_ms
    with db._lock, db.connect() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='phone_fixes'").fetchone():
            return None
        row = conn.execute(
            """SELECT trip, min(t) AS start_ms, max(t) AS last_ms, max(ended) AS ended, count(*) AS fixes
               FROM phone_fixes
               GROUP BY trip
               HAVING max(t) >= ? AND max(ended) = 0
               ORDER BY max(t) DESC LIMIT 1""",
            (since,),
        ).fetchone()
        if not row:
            return None
        last_fix = conn.execute(
            "SELECT lat, lon, speed, accuracy FROM phone_fixes WHERE trip = ? ORDER BY t DESC LIMIT 1",
            (row["trip"],),
        ).fetchone()
    age_ms = max(0, now - int(row["last_ms"]))
    return {
        "trip": row["trip"],
        "state": "live" if age_ms <= 45000 else "recent",
        "start_ms": int(row["start_ms"]),
        "last_ms": int(row["last_ms"]),
        "age_s": int(age_ms // 1000),
        "elapsed_min": round(max(0.0, (int(row["last_ms"]) - int(row["start_ms"])) / 60000.0), 1),
        "fixes": int(row["fixes"]),
        "last_speed_kmh": round(float(last_fix["speed"] or 0.0), 1) if last_fix else None,
        "last_lat": last_fix["lat"] if last_fix else None,
        "last_lon": last_fix["lon"] if last_fix else None,
    }
