"""Timestamped observations for same-unit Garmin/Oura chart overlays."""
import math
from datetime import datetime, timezone


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def heart_rate_day(day: str, raw: dict) -> dict:
    samples = {}
    for row in raw.get("heartRateValues") or []:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            continue
        ts, bpm = row[:2]
        if _finite(ts) and ts > 946684800000 and _finite(bpm) and 0 < bpm <= 255:
            samples[int(ts / 1000)] = bpm
    return {"date": day, "samples": sorted(samples.items())}


def activity_day(day: str, raw: list) -> dict:
    intervals = {}
    for row in raw:
        steps = row.get("steps")
        if not _finite(steps) or steps < 0:
            continue
        try:
            start = datetime.fromisoformat(row["startGMT"].replace("Z", "+00:00"))
            end = datetime.fromisoformat(row["endGMT"].replace("Z", "+00:00"))
            start = start.replace(tzinfo=start.tzinfo or timezone.utc).timestamp()
            end = end.replace(tzinfo=end.tzinfo or timezone.utc).timestamp()
            if not 0 < end - start <= 3600:
                continue
        except (KeyError, TypeError, ValueError):
            continue
        intervals[(int(start), int(end))] = steps
    return {"date": day, "intervals": [[start, end, count] for (start, end), count in sorted(intervals.items())]}
