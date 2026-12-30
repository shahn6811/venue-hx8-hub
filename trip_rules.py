"""Shared rules for cached journeys and external trip edits."""
from datetime import datetime, timedelta
from hashlib import sha256
import json
import re

from time_utils import IST


class TripConflict(Exception):
    pass


EDIT_FIELDS = (
    "vehicle_id", "source", "title", "label", "notes", "start_name", "end_name",
    "start_lat", "start_lon", "end_lat", "end_lon", "start_time", "end_time",
    "distance_km", "duration_min", "max_speed_kmh", "trip_cost", "category_id",
)


def revision(row):
    fields = EDIT_FIELDS if row.get("source") != "bluelink" and "source" in row else (
        "start_time", "end_time", "label", "notes", "hidden",
    )
    values = [int(bool(row.get(k))) if k == "hidden" else row.get(k) for k in ("id", *fields)]
    return sha256(json.dumps(values, ensure_ascii=True).encode()).hexdigest()


def check_revision(row, expected):
    if expected is not None and expected != revision(row):
        raise TripConflict


def timed(row):
    """True only for journeys with reliable moving duration (excludes recovered, sparse, and null)."""
    return (
        row.get("status") != "recovered"
        and row.get("source") != "recovered"
        and row.get("quality") not in ("sparse", "recovered")
        and row.get("duration_min") is not None
        and float(row.get("duration_min") or 0.0) > 0.0
    )


def expire_active(row, gap):
    if row.get("status") == "active" and row.get("end_time"):
        try:
            end = datetime.strptime(row["end_time"][:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST)
            if not 0 <= (datetime.now(IST) - end).total_seconds() <= gap * 60:
                row["status"] = "completed"
        except ValueError:
            pass


def trip_times(start, end, minutes, distance):
    def parse(value):
        s = str(value).strip().replace("T", " ")
        if len(s) == 16:
            s += ":00"
        if not re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", s):
            raise ValueError("Use a complete start and end date with time in IST.")
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S")

    begin = parse(start)
    if end:
        finish = parse(end)
        elapsed = (finish - begin).total_seconds() / 60
        if elapsed < 0 or (minutes is not None and minutes > elapsed + 0.051):
            raise ValueError("Check that the end time and duration agree.")
        eff_dur = minutes if minutes is not None else elapsed
    else:
        try:
            finish = begin + timedelta(seconds=round((minutes or 0) * 60))
        except OverflowError:
            raise ValueError("Duration out of range.") from None
        elapsed = (finish - begin).total_seconds() / 60
        eff_dur = elapsed
    if eff_dur and (distance or 0) * 60 / eff_dur > 250:
        raise ValueError("Check distance and duration. Average speed exceeds 250 km/h.")
    return str(begin), str(finish), round(eff_dur, 1)


def check_coordinates(a, b, c, d):
    if (a is None) != (b is None) or (c is None) != (d is None):
        raise ValueError("Provide latitude and longitude together for each endpoint.")
