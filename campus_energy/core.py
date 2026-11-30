"""Validation and aggregation shared by both runtimes."""

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import re

BUILDING = re.compile(r"[a-z][a-z0-9-]{0,39}")
MAX_READINGS = 96
LOCATIONS = {
    "main-library": "Library",
    "hostel-a": "Hostel-A",
    "hostel-b": "Hostel-B",
    "hostel-c": "Hostel-C",
    "hostel-d": "Hostel-D",
    "lecture-theater": "Lecture Theater",
    "mechanical": "Mechanical",
    "cs": "CS",
    "chemistry": "Chemistry",
    "electrical-department": "Electrical Department",
    "fete-area": "Fete Area",
}


def normalize_batch(payload):
    if not isinstance(payload, dict):
        raise ValueError("Expected a JSON object")
    building = payload.get("building")
    if not isinstance(building, str) or not BUILDING.fullmatch(building):
        raise ValueError("Use a lowercase building ID such as main-library")
    minutes = payload.get("interval_minutes", 15)
    if type(minutes) is not int or minutes not in {15, 60}:
        raise ValueError("Choose either 15-minute or hourly readings.")
    readings = payload.get("readings")
    if not isinstance(readings, list) or not 1 <= len(readings) <= MAX_READINGS:
        raise ValueError(f"Send between 1 and {MAX_READINGS} readings")
    normalized = {}
    for reading in readings:
        if not isinstance(reading, dict):
            raise ValueError("Each reading must be an object")
        timestamp = reading.get("timestamp")
        if not isinstance(timestamp, str):
            raise ValueError("Each timestamp must be an ISO 8601 string with a time zone")
        try:
            instant = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            if instant.utcoffset() is None:
                raise ValueError
            instant = instant.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            raise ValueError("Use valid ISO 8601 timestamps with a time zone") from None
        if instant.minute % minutes or instant.second or instant.microsecond:
            raise ValueError(f"Timestamps must mark the start of {minutes}-minute intervals.")
        wh = reading.get("wh")
        if type(wh) is not int or not 0 <= wh <= 10_000_000:
            raise ValueError("wh must be an integer between 0 and 10000000")
        if instant in normalized:
            raise ValueError("A batch cannot repeat a timestamp")
        normalized[instant] = wh
    if len({instant.date() for instant in normalized}) != 1:
        raise ValueError("All readings in a batch must fall on the same UTC date")
    batch = {
        "building": building,
        "date": min(normalized).date().isoformat(),
        "readings": [
            {"timestamp": instant.isoformat().replace("+00:00", "Z"), "wh": wh}
            for instant, wh in sorted(normalized.items())
        ],
    }
    if minutes != 15:
        batch["interval_minutes"] = minutes
    return batch


def reading_slots(batch):
    for reading in batch["readings"]:
        start = datetime.fromisoformat(reading["timestamp"].replace("Z", "+00:00"))
        for offset in range(0, batch.get("interval_minutes", 15), 15):
            slot = start + timedelta(minutes=offset)
            yield slot.strftime("slot_%H%M"), slot.isoformat().replace("+00:00", "Z")


def summarize(batch):
    hourly = defaultdict(int)
    for reading in batch["readings"]:
        hour = reading["timestamp"][:13] + ":00:00Z"
        hourly[hour] += reading["wh"]
    return {
        "building": batch["building"],
        "date": batch["date"],
        "reading_count": len(batch["readings"]),
        "interval_minutes": batch.get("interval_minutes", 15),
        "total_wh": sum(hourly.values()),
        "peak_interval": max(batch["readings"], key=lambda reading: reading["wh"]),
        "hourly": [
            {"hour": hour, "wh": wh}
            for hour, wh in sorted(hourly.items())
        ],
    }


def integer_default(value):
    if isinstance(value, Decimal) and value == value.to_integral_value():
        return int(value)
    raise TypeError(f"Cannot serialize {type(value).__name__}")
