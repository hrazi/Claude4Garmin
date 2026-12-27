"""Local-only, failure-safe handoff to the separate Open Health dashboard."""

try:
    import fcntl
except ImportError:
    fcntl = None
import json
import math
import os
import sqlite3
import subprocess
import tempfile
from collections.abc import Callable, Iterable
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import activities as av, settings_manager as sm, manual_activities as ma
from .paths import user_data_dir

STATUS = user_data_dir() / "open_health_link_status.json"
LOCK = user_data_dir() / "open_health_link.lock"


class LinkError(RuntimeError):
    pass


class LinkBusy(LinkError):
    pass


@contextmanager
def exclusive_lock(path: Path):
    if fcntl is None:
        raise LinkError("Local Open Health handoff currently requires macOS or Unix.")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LinkBusy("Open Health handoff already running; source data is retained.") from None
        yield
    finally:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def atomic_json(path: Path, data: dict) -> None:
    text = json.dumps(data, allow_nan=False, ensure_ascii=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def status() -> dict:
    try:
        data = json.loads(STATUS.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _destination() -> Path:
    configured = sm.load_settings().get("open_health_repository", "")
    root = Path(configured).expanduser() if configured else None
    if root is None or not root.is_absolute() or not (root / "Cargo.toml").is_file():
        raise LinkError("Configure the local Open Health checkout before enabling handoff.")
    if not (root / "local/oura.db").is_file():
        raise LinkError("Open Health's separate local database has not been initialized.")
    return root


def redecode_copy(path: Path, executable: Path) -> None:
    try:
        result = subprocess.run([str(executable), "--db", str(path), "redecode"],
                                capture_output=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise LinkError("Open Health decoder is unavailable; previous dashboard data was retained.") from None
    if result.returncode:
        raise LinkError("Open Health decoding failed; previous dashboard data was retained.")


def merge_oura(source: Path, target: Path, executable: Path) -> dict:
    if source.resolve() == target.resolve():
        raise LinkError("Source and destination Oura databases must be different.")
    if not source.is_file() or not target.is_file():
        raise LinkError("Both Oura databases must exist before handoff.")
    with tempfile.TemporaryDirectory(prefix=".oura-handoff-", dir=target.parent) as directory:
        snap = Path(directory) / "source.db"
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as src, \
                closing(sqlite3.connect(snap)) as copy:
            src.backup(copy)
        snap.chmod(0o600)
        redecode_copy(snap, executable)
        with closing(sqlite3.connect(target, timeout=10, uri=True)) as db:
            # Keep one consistent predecessor, not an ever-growing archive.
            backup = Path(directory) / "before.db"
            with closing(sqlite3.connect(backup)) as copy:
                db.backup(copy)
            backup.chmod(0o600)
            backup.replace(target.with_name("oura-before-handoff.db"))
            db.execute("ATTACH DATABASE ? AS incoming", (snap.resolve().as_uri() + "?mode=ro",))
            if db.execute("PRAGMA incoming.integrity_check").fetchone()[0] != "ok":
                raise LinkError("Source Oura snapshot failed integrity check.")
            before = db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            with db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("""INSERT OR IGNORE INTO events(serial,tag,name,ring_timestamp,body,decoded_json,captured_unix)
                    SELECT serial,tag,name,ring_timestamp,body,decoded_json,captured_unix
                    FROM incoming.events ORDER BY captured_unix,id""")
                db.execute("""INSERT INTO readings(serial,kind,value,unit,captured_unix)
                    SELECT s.serial,s.kind,s.value,s.unit,s.captured_unix FROM incoming.readings s
                    WHERE NOT EXISTS (SELECT 1 FROM main.readings d WHERE d.serial=s.serial
                    AND d.kind=s.kind AND d.value=s.value AND d.unit IS s.unit
                    AND d.captured_unix=s.captured_unix)""")
                db.execute("""INSERT INTO sync_state(serial,next_cursor,last_sync_unix)
                    SELECT serial,next_cursor,last_sync_unix FROM incoming.sync_state WHERE 1
                    ON CONFLICT(serial) DO UPDATE SET next_cursor=excluded.next_cursor,last_sync_unix=excluded.last_sync_unix
                    WHERE excluded.last_sync_unix>sync_state.last_sync_unix""")
                db.execute("""INSERT INTO device(serial,hardware_id,firmware,api_version,mac,updated_unix,product_code)
                    SELECT serial,hardware_id,firmware,api_version,mac,updated_unix,product_code FROM incoming.device WHERE 1
                    ON CONFLICT(serial) DO UPDATE SET firmware=COALESCE(excluded.firmware,device.firmware),
                    api_version=COALESCE(excluded.api_version,device.api_version),
                    updated_unix=MAX(device.updated_unix,excluded.updated_unix)""")
            after = db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            # A passive checkpoint doesn't interrupt readers. Open Health also
            # watches the WAL mtime so cached summaries invalidate either way.
            db.execute("PRAGMA main.wal_checkpoint(PASSIVE)")
        return {"added_events": after - before, "events": after}


def _number(value):
    return value if type(value) in (float, int) and math.isfinite(value) and value >= 0 else None


def _radar_values(values: dict) -> dict:
    limits = {"lowest_hr": (1, 255), "hrv_ms": (1, 1000),
              "breath_rate": (1, 100), "temp_delta_c": (-10, 10)}
    return {
        key: values[key] for key, (low, high) in limits.items()
        if type(values.get(key)) in (int, float) and low <= values[key] <= high
    }


def overnight_markers(day: str, raw: dict) -> dict:
    dto = raw.get("dailySleepDTO") or {}
    if dto.get("calendarDate") != day or not _number(dto.get("sleepTimeSeconds")):
        return {}
    start = _number(dto.get("sleepStartTimestampGMT"))
    end = _number(dto.get("sleepEndTimestampGMT"))
    pulse = []
    if start is not None and end is not None and 0 < end - start <= 86400000:
        for sample in raw.get("sleepHeartRate") or []:
            ts = _number(sample.get("startGMT"))
            bpm = _number(sample.get("value"))
            if ts is not None and start <= ts < end and bpm and bpm <= 255:
                pulse.append(bpm)
    return _radar_values({
        "lowest_hr": min(pulse, default=None),
        "hrv_ms": raw.get("avgOvernightHrv"),
        "breath_rate": dto.get("averageRespirationValue"),
        "temp_delta_c": raw.get("avgSkinTempDeviationC") if raw.get("skinTempDataExists") is True else None,
    })


def fetch_radar(read_sleep: Callable[[str], dict], dates: Iterable[date]) -> dict:
    updates = {}
    for day in dates:
        key = day.isoformat()
        try:
            markers = overnight_markers(key, read_sleep(key))
        except Exception:
            # Avoid retrying a failed service across a whole history window.
            break
        if markers:
            updates[key] = markers
    return updates


def merge_radar(days: list[dict], path: Path, updates: dict) -> None:
    try:
        previous = json.loads(path.read_text())
        cached = {r["date"]: r["overnight"] for r in previous["days"]
                  if isinstance(r.get("overnight"), dict)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        cached = {}
    for row in days:
        day = row["date"]
        values = _radar_values(updates.get(day, cached.get(day, {})))
        if values and row.get("sleep_hours"):
            row["overnight"] = values


def garmin_payload(health: dict, activities: list, captured: str, history_captured: str) -> dict:
    cutoff = (date.today() - timedelta(days=89)).isoformat()
    today = date.today().isoformat()
    days = {}
    mappings = {
        "daily_stats": {"steps": "steps", "resting_hr": "resting_hr_bpm", "stress_avg": "stress",
                        "body_battery": "body_battery", "calories_active": "active_calories",
                        "calories_total": "total_calories", "distance_m": "distance_m"},
        "sleep": {"score": "sleep_score"},
        "hrv": {"last_night_avg": "hrv_ms"},
        "training_readiness": {"score": "readiness"},
        "body_composition": {"weight_kg": "weight_kg"},
    }
    for key, fields in mappings.items():
        for row in health.get(key) or []:
            day = row.get("date")
            if not isinstance(day, str) or not cutoff <= day <= today or row.get("error"):
                continue
            try:
                date.fromisoformat(day)
            except ValueError:
                continue
            dest = days.setdefault(day, {"date": day})
            for src, target in fields.items():
                dest[target] = _number(row.get(src))
            if key == "sleep":
                seconds = _number(row.get("total_seconds"))
                dest["sleep_hours"] = seconds / 3600 if seconds is not None else None
                awake = _number(row.get("awake_seconds"))
                dest["sleep_efficiency_pct"] = (
                    round(100 * seconds / (seconds + awake), 1)
                    if seconds and awake is not None
                    else None
                )
            if key == "training_readiness":
                dest["readiness_estimated"] = bool(row.get("estimated"))
    if not days:
        raise LinkError("No Garmin daily data to export; previous file was retained.")
    activity_fields = ("activity_id", "name", "type_label", "group", "date", "start_time",
                       "distance_m", "duration_s", "avg_hr", "max_hr", "calories",
                       "pace_min_per_km", "speed_kph", "readout", "source", "suspect")
    rows = []
    for activity in activities:
        summary = av.summarize(activity)
        rows.append({k: summary.get(k) for k in activity_fields})
    return {
        "schema": 1, "source": "Garmin", "exported_at": datetime.now(timezone.utc).isoformat(),
        "captured_at": captured, "activities_captured_at": history_captured,
        "health_through": max(days), "days": [days[d] for d in sorted(days)],
        "activities": rows,
        "heart_rate_samples": sorted({tuple(p) for r in health.get("heart_rate_intraday", [])
                                      if cutoff <= r.get("date", "") <= today and not r.get("error")
                                      for p in r.get("samples", [])}),
        "activity_intervals": sorted({tuple(p) for r in health.get("activity_intraday", [])
                                      if cutoff <= r.get("date", "") <= today and not r.get("error")
                                      for p in r.get("intervals", [])}),
        "date_basis": "Garmin calendar/wake date as reported; no timezone conversion guessed.",
    }


def _handoff(kind: str, radar: dict | None = None) -> dict:
    if not sm.load_settings().get("open_health_link_enabled", False):
        return {"state": "disabled"}
    try:
        with exclusive_lock(LOCK):
            root = _destination()
            if kind == "oura":
                info = merge_oura(user_data_dir() / "oura/oura.db", root / "local/oura.db",
                                  root / "local/build-artifacts/oura")
            else:
                health = json.loads((user_data_dir() / "garmin_data.json").read_text())
                history = json.loads((user_data_dir() / "training_log.json").read_text())
                payload = garmin_payload(health["health_data"], ma.merge_into(history.get("activities") or []),
                                         health.get("last_saved"), history.get("fetched_at"))
                path = root / "local/garmin.json"
                if sm.load_settings().get("sleep_enabled", True):
                    merge_radar(payload["days"], path, radar or {})
                atomic_json(path, payload)
                info = {"activities": len(payload["activities"]), "days": len(payload["days"])}
            state = {"state": "updated", "last_success": datetime.now(timezone.utc).isoformat(), **info}
            all_status = {**status(), kind: state}
            atomic_json(STATUS, all_status)
            atomic_json(root / "local/handoff-status.json", all_status)
            return state
    except LinkBusy:
        return {"state": "busy", "error": "Another local handoff is running; retry after it finishes."}
    except Exception as error:
        message = str(error) if isinstance(error, LinkError) else "Local handoff failed; prior Open Health data is retained."
        state = {"state": "error", "error": message,
                 "last_success": status().get(kind, {}).get("last_success")}
        try:
            with exclusive_lock(LOCK):
                all_status = {**status(), kind: state}
                atomic_json(STATUS, all_status)
                root = _destination()
                atomic_json(root / "local/handoff-status.json", all_status)
        except (OSError, LinkError):
            pass
        return state


def export_garmin(radar: dict | None = None) -> dict:
    return _handoff("garmin", radar)


def transfer_oura() -> dict:
    return _handoff("oura")


def record_schedule(state: str) -> None:
    with exclusive_lock(LOCK):
        all_status = {**status(), "schedule": {
            "state": state, "updated_at": datetime.now(timezone.utc).isoformat(), "interval_seconds": 3600,
        }}
        atomic_json(STATUS, all_status)
        try:
            root = _destination()
            atomic_json(root / "local/handoff-status.json", all_status)
        except LinkError:
            pass
