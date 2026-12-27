"""Read-only local Oura store and a tightly scoped Bluetooth subprocess bridge."""

import asyncio
import json
import math
import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

from .paths import user_data_dir, bundle_dir

ROOT = user_data_dir() / "oura"
UPSTREAM_REV = "ef5d6c3ac1b22e320a096dcfe4480fc10907ef6f"
SCHEMA = """
CREATE TABLE IF NOT EXISTS store_meta (key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS device (
 serial TEXT PRIMARY KEY, hardware_id TEXT, firmware TEXT, api_version TEXT,
 mac TEXT, updated_unix INTEGER NOT NULL, product_code BLOB);
CREATE TABLE IF NOT EXISTS sync_state (
 serial TEXT PRIMARY KEY, next_cursor INTEGER NOT NULL, last_sync_unix INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS events (
 id INTEGER PRIMARY KEY AUTOINCREMENT, serial TEXT NOT NULL, tag INTEGER NOT NULL,
 name TEXT NOT NULL, ring_timestamp INTEGER NOT NULL, body BLOB NOT NULL,
 decoded_json TEXT, captured_unix INTEGER NOT NULL,
 UNIQUE(serial,tag,ring_timestamp,body));
CREATE INDEX IF NOT EXISTS idx_events_capture ON events(captured_unix,id);
CREATE TABLE IF NOT EXISTS readings (
 id INTEGER PRIMARY KEY AUTOINCREMENT, serial TEXT NOT NULL, kind TEXT NOT NULL,
 value REAL NOT NULL, unit TEXT, captured_unix INTEGER NOT NULL);
"""
_sync_lock = asyncio.Lock()


class OuraError(RuntimeError):
    pass


def key_available() -> bool:
    path = ROOT / "ring.key"
    return path.is_file() and not path.is_symlink()


def check_key() -> None:
    path = ROOT / "ring.key"
    if not key_available():
        raise OuraError("The local Bluetooth key is missing. Pair the ring before syncing.")
    if os.name != "nt" and path.stat().st_mode & 0o077:
        raise OuraError("The Bluetooth key must be readable only by its owner (mode 0600).")
    if not re.fullmatch(r"[0-9a-fA-F]{32}", path.read_text().strip()):
        raise OuraError("The local Bluetooth key must contain exactly 16 bytes as hex.")


def configuration() -> dict:
    path = ROOT / "config.json"
    try:
        config = json.loads(path.read_text())
        if not isinstance(config, dict) or not re.fullmatch(r"[0-9a-fA-F-]{36}", config.get("address", "")):
            raise ValueError()
        return config
    except (OSError, ValueError):
        raise OuraError("No verified ring configured. Complete local Bluetooth setup first.") from None


def _numbers(values: object, low: float, high: float) -> list[float]:
    if not isinstance(values, list):
        return []
    return [v for v in values if type(v) in (float, int) and math.isfinite(v) and low <= v <= high]


def _dated_events(rows: list, now: int) -> tuple[list, int]:
    """Require a ring-generated anchor in the same boot; never date by download."""
    epochs = {}
    for row in rows:
        groups = epochs.setdefault(row["serial"], [[]])
        if row["tag"] == 0x41 and groups[-1]:
            groups.append([])
        elif groups[-1] and row["ring_timestamp"] < groups[-1][-1]["ring_timestamp"] - 6 * 3600 * 10:
            groups.append([])
        groups[-1].append(row)
    out, undated = [], 0
    for groups in epochs.values():
        for group in groups:
            anchors = []
            for row in group:
                if row["tag"] in (0x42, 0x85):
                    value = row["decoded"].get("unix_time")
                    if type(value) in (int, float) and 1577836800 <= value <= now + 300:
                        anchors.append((row["ring_timestamp"], value))
            anchors.sort()
            for row in group:
                if row["tag"] not in (0x5D, 0x46, 0x69, 0x75, 0x76):
                    continue
                ds = row["ring_timestamp"]
                if not anchors:
                    undated += 1
                    continue
                anchor, unix = min(anchors, key=lambda p: abs(p[0] - ds))
                timestamp = unix + (ds - anchor) / 10
                # Don't interpolate across a stalled/erratic clock.
                bad = any(a[0] < ds < b[0] and
                          abs((b[1] - a[1]) - (b[0] - a[0]) / 10) > 1800
                          for a, b in zip(anchors, anchors[1:]))
                if bad or timestamp > min(now, row["captured_unix"]) + 300 or timestamp < now - 90 * 86400:
                    undated += 1
                    continue
                out.append((timestamp, row, anchor, unix))
    return out, undated


def read_dashboard(*, now: int | None = None) -> dict:
    now = int(time.time()) if now is None else now
    result = {
        "state": "not_synced", "source": "open_oura local Bluetooth",
        "upstream_revision": UPSTREAM_REV, "key_available": key_available(),
        "days": [], "event_counts": [], "undated_events": 0, "scores": None,
        "last_sync": None, "stale": True, "latest_readings": [], "truncated": False,
        "limitations": [
            "No official Oura readiness, sleep, activity or stress scores.",
            "Sleep windows are detected intervals, not time asleep or sleep stages.",
            "Raw IBI and SpO2 ratios are retained but not presented as validated measurements.",
            "Sample medians are not daily/resting values and are not interchangeable with Garmin metrics.",
            "Sensor temperature can reflect the charger or ambient conditions when the ring is not worn.",
            "Daily grouping uses each event's anchored UTC date; individual timestamps within sample batches are not reconstructed.",
            "The factory reset removed prior ring history and reset the ring's stored profile.",
        ],
    }
    path = ROOT / "oura.db"
    if not path.exists():
        return result
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            total = db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            if total > 250000:
                raise OuraError("Oura store is too large for this initial reader; no partial summary was shown.")
            raw = db.execute("SELECT serial,tag,ring_timestamp,decoded_json,captured_unix FROM events ORDER BY captured_unix,id").fetchall()
            sync = db.execute("SELECT MAX(last_sync_unix) FROM sync_state").fetchone()[0]
            has_meta = db.execute("SELECT 1 FROM sqlite_master WHERE name='store_meta'").fetchone()
            sync_mode = db.execute("SELECT value FROM store_meta WHERE key='ghc_sync_mode'").fetchone() if has_meta else None
            result["event_counts"] = [{"tag": f"0x{r[0]:02x}", "count": r[1]}
                                      for r in db.execute("SELECT tag,COUNT(*) FROM events GROUP BY tag ORDER BY tag")]
            latest = db.execute("SELECT kind,value,unit,captured_unix FROM readings WHERE captured_unix>=? ORDER BY captured_unix DESC,id DESC LIMIT 30",
                                (now - 86400,)).fetchall()
    except sqlite3.Error:
        raise OuraError("Could not read the local open_oura SQLite store; it was left unchanged.") from None
    rows = []
    for row in raw:
        try:
            decoded = json.loads(row["decoded_json"] or "{}")
        except (ValueError, TypeError):
            decoded = {}
        rows.append({**dict(row), "decoded": decoded if isinstance(decoded, dict) else {}})
    dated, result["undated_events"] = _dated_events(rows, now)
    days = {}
    for ts, row, anchor, unix in dated:
        day = datetime.fromtimestamp(ts, timezone.utc).date().isoformat()
        bucket = days.setdefault(day, {"hr": [], "hrv": [], "temp": [], "windows": set()})
        data = row["decoded"]
        if row["tag"] == 0x5D:
            bucket["hr"].extend(_numbers(data.get("hr_bpm"), 20, 240))
            bucket["hrv"].extend(_numbers(data.get("rmssd_ms"), 1, 254))
        elif row["tag"] in (0x46, 0x69, 0x75):
            bucket["temp"].extend(_numbers(data.get("temps_c"), 20, 45))
        elif row["tag"] == 0x76:
            start, end = data.get("bedtime_start_ds"), data.get("bedtime_end_ds")
            if type(start) is int and type(end) is int and 0 < end - start <= 24 * 36000:
                bucket["windows"].add((start, end))
    for day, bucket in sorted(days.items(), reverse=True):
        if not any(bucket.values()):
            continue
        result["days"].append({
            "date": day, "timezone": "UTC",
            "hr_median_bpm": median(bucket["hr"]) if bucket["hr"] else None,
            "hrv_median_ms": median(bucket["hrv"]) if bucket["hrv"] else None,
            "temperature_median_c": median(bucket["temp"]) if bucket["temp"] else None,
            "hr_samples": len(bucket["hr"]), "hrv_samples": len(bucket["hrv"]),
            "temperature_samples": len(bucket["temp"]),
            "sleep_window_minutes": max(((b - a) / 600 for a, b in bucket["windows"]), default=None),
        })
    result["state"] = "imported" if sync else "partial"
    result["sync_mode"] = sync_mode[0] if sync_mode else None
    if result["sync_mode"] == "live_tail":
        result["limitations"].append("Sync reached a small, still-growing live event tail; those newest events resume next time.")
    result["last_sync"] = datetime.fromtimestamp(sync, timezone.utc).isoformat() if sync else None
    result["stale"] = not sync or now - sync > 86400
    for row in latest:
        if row["kind"] in ("battery", "heart_rate", "spo2") and math.isfinite(row["value"]):
            if not any(r["kind"] == row["kind"] for r in result["latest_readings"]):
                result["latest_readings"].append({
                    "kind": row["kind"], "value": row["value"], "unit": row["unit"],
                    "read_at": datetime.fromtimestamp(row["captured_unix"], timezone.utc).isoformat(),
                })
    return result


def format_for_prompt(data: dict, *, enabled: bool) -> str:
    if not enabled or not data.get("days"):
        return ""
    return (
        "SEPARATE OURA LOCAL OBSERVATIONS (experimental decoding; not official Oura scores).\n"
        "These sample medians are not comparable to Garmin daily/resting metrics. Do not "
        "merge, average, double-count workouts, or substitute into training readiness.\n"
        f"Last Bluetooth sync: {data.get('last_sync')}; stale: {data.get('stale')}.\n"
        "Dates are UTC; sleep_window_minutes is an interval, not time asleep.\n"
        "Ring temperatures are sensor readings, not body temperature, and can reflect the charger or room.\n"
        + json.dumps(data["days"][:7], allow_nan=False)
    )


async def sync() -> dict:
    if _sync_lock.locked():
        raise OuraError("An Oura sync is already running.")
    async with _sync_lock:
        check_key()
        configuration()
        executable = ROOT / "python-env/bin/python"
        if not executable.is_file():
            raise OuraError("The isolated open_oura Python environment is not installed.")
        env = {k: v for k, v in os.environ.items() if k in ("HOME", "PATH", "TMPDIR", "LANG")}
        process = await asyncio.create_subprocess_exec(
            str(executable), str(bundle_dir() / "scripts/oura_bridge.py"), "--root", str(ROOT),
            cwd=str(bundle_dir()), env=env, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=240)
        except (TimeoutError, asyncio.CancelledError) as error:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await process.communicate()
            if isinstance(error, asyncio.CancelledError):
                raise
            raise OuraError("Bluetooth sync timed out. Completed batches remain local; retry nearby.") from None
        if process.returncode:
            try:
                failure = json.loads(stderr)
                safe_reasons = {
                    "Bluetooth permission is missing for the app's background process.",
                    "Bluetooth is turned off for this process.",
                    "Bluetooth operation timed out.",
                    "Configured ring not found.",
                    "Ring authentication failed.",
                    "Connected ring does not match the configured identity.",
                    "Another local Oura operation is already running.",
                }
                if failure.get("reason") in safe_reasons:
                    raise OuraError(failure["reason"] + " Existing data was retained.")
            except (ValueError, AttributeError):
                pass
            raise OuraError("Bluetooth sync failed. Check Bluetooth permission, ring proximity and pairing. Saved data was retained.")
        try:
            status = json.loads(stdout)
            if status.get("ok") is not True:
                raise ValueError()
        except (ValueError, AttributeError):
            raise OuraError("The Bluetooth helper did not confirm a complete sync.") from None
        dashboard = read_dashboard()
        from . import open_health_link
        dashboard["open_health"] = await asyncio.to_thread(open_health_link.transfer_oura)
        return dashboard
