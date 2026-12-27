"""Read Apple Journal on demand. Never merge personal text into coach storage."""

import json
import shutil
import socket
import subprocess
from datetime import date, datetime, timedelta
from pathlib import Path

READER_SOCKET = (
    Path.home() / "Library/Application Support/GarminJournalReader/reader.sock"
)


class JournalError(Exception):
    """A safe message for the local Journal view."""


def _executable() -> str:
    # LaunchAgents do not normally inherit Homebrew's PATH.
    cli = shutil.which("journal-cli", path="/opt/homebrew/bin:/usr/local/bin")
    if not cli:
        cli = shutil.which("journal-cli")
    if not cli:
        raise JournalError(
            "Install journal-cli with brew install omarshahine/tap/journal-cli."
        )
    return cli


def _reader_request(*args: str) -> dict | list:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(20)
        client.connect(str(READER_SOCKET))
        client.sendall(json.dumps(args).encode())
        client.shutdown(socket.SHUT_WR)
        with client.makefile("rb") as reply:
            return json.load(reply)


def _read(*args: str) -> dict | list:
    if READER_SOCKET.exists():
        try:
            result = _reader_request(*args)
        except (OSError, ValueError):
            raise JournalError(
                "Garmin Journal Reader is unavailable. Check the local reader service."
            ) from None
        if isinstance(result, dict) and "error" in result:
            raise JournalError(
                "Garmin Journal Reader could not read Journal. Check its Full Disk "
                "Access in System Settings, then refresh."
            )
        return result
    try:
        result = subprocess.run(
            [_executable(), *args, "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
        )
        if result.returncode:
            raise JournalError(
                "Apple Journal is unavailable. For background access, set up "
                "Garmin Journal Reader. Do not grant Full Disk Access to pip or Python."
            )
        return json.loads(result.stdout)
    except (OSError, subprocess.TimeoutExpired):
        raise JournalError("Could not read Apple Journal. Try again.") from None
    except ValueError:
        raise JournalError("Could not decode journal-cli output.") from None


def read_entry(entry_id: int, uuid: str) -> str:
    row = _read("show", str(entry_id))
    if (
        not isinstance(row, dict)
        or row.get("draft") is not False
        or row.get("uuid") != uuid
        or row.get("id") != entry_id
    ):
        raise JournalError("This entry is no longer available. Refresh Apple Journal.")
    return row.get("text") or ""


def _entries_by_day() -> dict[str, list[dict]]:
    rows = _read("list")
    if not isinstance(rows, list):
        raise JournalError("Unexpected journal-cli format. Check its version.")

    # journal-cli supplies local wall time. A UTC conversion could shift the day.
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("draft") is not False:
            continue
        try:
            stamp = datetime.fromisoformat(row["date"])
        except (KeyError, TypeError, ValueError):
            continue
        title, text = row.get("title") or "", row.get("text") or ""
        if not (title or text or row.get("hasText")):
            continue
        grouped.setdefault(stamp.date().isoformat(), []).append(
            {
                "time": stamp.strftime("%H:%M"),
                "start_time": stamp.strftime("%Y-%m-%d %H:%M:%S"),
                "title": title,
                "id": row.get("id"),
                "uuid": row.get("uuid"),
                "bookmarked": bool(row.get("bookmarked")),
            }
        )
    return grouped


def activity_rows() -> list[dict]:
    """Local feed only. Don't expose titles or bodies to the activity page."""
    return [
        {
            "activity_id": f"journal-{entry['uuid']}",
            "type": "journal",
            "source": "apple_journal",
            "name": "Apple Journal",
            "date": day,
            "start_time": entry["start_time"],
        }
        for day, entries in _entries_by_day().items()
        for entry in entries
        if entry["uuid"]
    ]


def read_days(charts: dict, activities: list[dict]) -> list[dict]:
    grouped = _entries_by_day()

    workouts: dict[str, list[dict]] = {}
    for activity in activities:
        day = (activity.get("date") or "")[:10]
        if day in grouped:
            workouts.setdefault(day, []).append(activity)

    fields = ("steps", "sleep_hours", "hrv", "resting_hr")
    dates = charts.get("dates", [])
    metrics = {key: dict(zip(dates, charts.get(key, []))) for key in fields}
    return [
        {
            "date": day,
            "entries": sorted(grouped[day], key=lambda e: e["time"], reverse=True),
            "activities": workouts.get(day, []),
            **{key: values.get(day) for key, values in metrics.items()},
        }
        for day in sorted(grouped, reverse=True)
    ]


def recent_entries(days: list[dict], today: date) -> list[dict]:
    start = (today - timedelta(days=29)).isoformat()
    return [
        {**entry, "date": day["date"]}
        for day in days
        if start <= day["date"] <= today.isoformat()
        for entry in day["entries"]
        if entry.get("uuid") and entry.get("id")
    ]


def coaching_preview(
    selected: list[str], days: list[dict], charts: dict, activities: list[dict], today: date
) -> str:
    recent = recent_entries(days, today)
    chosen = [entry for entry in recent if entry["uuid"] in selected]
    if not chosen or len(chosen) != len(selected):
        raise JournalError("Choose available entries from the last 30 days and retry.")

    lines = ["Selected Apple Journal entries (local time)"]
    for entry in chosen:
        text = read_entry(entry["id"], entry["uuid"])
        lines.append(f"\n{entry['date']} {entry['time']} {entry['title']}\n{text}")

    # Send only the readings and workout measurements shown in the preview.
    start = (today - timedelta(days=29)).isoformat()
    signals: dict[str, list[str]] = {}
    for key in ("sleep_hours", "hrv", "resting_hr", "stress", "steps", "mood",
                "energy", "motivation", "soreness"):
        for day, value in zip(charts.get("dates", []), charts.get(key, [])):
            if start <= day <= today.isoformat() and isinstance(value, (int, float)):
                signals.setdefault(day, []).append(f"{key}={value}")
    for activity in activities:
        day = (activity.get("date") or "")[:10]
        if start <= day <= today.isoformat():
            parts = [activity.get("type") or "workout"]
            for key in ("duration_seconds", "distance_meters"):
                if isinstance(activity.get(key), (int, float)):
                    parts.append(f"{key}={activity[key]}")
            signals.setdefault(day, []).append(" ".join(parts))
    if signals:
        lines.append(
            "\nLast 30 days: Garmin, workouts and check-ins "
            "(HRV in ms, resting HR in bpm, check-ins 1-5)"
        )
        lines.extend(f"{day}: {', '.join(signals[day])}" for day in sorted(signals))
    return "\n".join(lines)
