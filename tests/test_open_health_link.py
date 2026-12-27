import json
import sqlite3
import tempfile
import unittest
import io
import urllib.error
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from coach import open_health_link as link
from coach.oura_local import SCHEMA


class LinkTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.dest = self.root / "destination"
        self.dest.mkdir()
        self.today = date.today().isoformat()

    def db(self, name, events):
        p = self.root / name
        with closing(sqlite3.connect(p)) as c:
            c.executescript(SCHEMA)
            with c:
                for ds in events:
                    c.execute("INSERT INTO events(serial,tag,name,ring_timestamp,body,decoded_json,captured_unix) VALUES('ring',93,'hrv',?,?,'{}',1000)", (ds, b"x"+str(ds).encode()))
                c.execute("INSERT INTO sync_state VALUES('ring',?,1000)", (max(events)+1,))
        return p

    def test_merge_is_idempotent_and_keeps_target_only_events(self):
        source, target = self.db("source.db", [10, 20]), self.db("target.db", [10, 30])
        with patch.object(link, "redecode_copy"):
            first = link.merge_oura(source, target, Path("unused"))
            second = link.merge_oura(source, target, Path("unused"))
        self.assertEqual(first["added_events"], 1)
        self.assertEqual(second["added_events"], 0)
        with closing(sqlite3.connect(target)) as c:
            self.assertEqual([r[0] for r in c.execute("SELECT ring_timestamp FROM events ORDER BY ring_timestamp")], [10, 20, 30])
        with closing(sqlite3.connect(source)) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM events").fetchone()[0], 2)

    def test_decoder_failure_leaves_target_untouched(self):
        source, target = self.db("source.db", [10, 20]), self.db("target.db", [10])
        before = target.read_bytes()
        with patch.object(link, "redecode_copy", side_effect=link.LinkError("decode failed")):
            with self.assertRaises(link.LinkError):
                link.merge_oura(source, target, Path("unused"))
        self.assertEqual(target.read_bytes(), before)

    def test_same_database_refused(self):
        source = self.db("source.db", [10])
        with self.assertRaises(link.LinkError):
            link.merge_oura(source, source, Path("unused"))

    def test_export_allowlist_units_zero_and_ninety_day_window(self):
        old = (date.today()-timedelta(days=90)).isoformat()
        health = {"daily_stats": [{"date": self.today, "steps": 0, "stress_avg": -1,
                                  "resting_hr": 55, "token": "SECRET"},
                                 {"date": old, "steps": 500}],
                  "sleep": [{"date": self.today, "total_seconds": 28800, "score": 0}],
                  "hrv": [{"date": self.today, "last_night_avg": 42}],
                  "body_composition": [{"date": self.today, "weight_kg": 80}],
                  "training_readiness": [{"date": self.today, "score": 50, "estimated": True}]}
        activities = [{"activity_id": "1", "date": "2020-01-01", "type": "running",
                       "name": "<script>alert(1)</script>", "distance_meters": 5000,
                       "duration_seconds": 1800, "note": "PRIVATE", "api_key": "SECRET"}]
        data = link.garmin_payload(health, activities, "capture", "history")
        self.assertEqual(len(data["days"]), 1)
        self.assertEqual(data["days"][0]["steps"], 0)
        self.assertIsNone(data["days"][0]["stress"])
        self.assertEqual(data["days"][0]["sleep_hours"], 8)
        self.assertEqual(data["days"][0]["sleep_score"], 0)
        self.assertTrue(data["days"][0]["readiness_estimated"])
        self.assertEqual(data["days"][0]["weight_kg"], 80)
        self.assertEqual(len(data["activities"]), 1)
        self.assertNotIn("SECRET", json.dumps(data))
        self.assertNotIn("PRIVATE", json.dumps(data))
        self.assertNotIn("oura", data)

    def test_failed_export_retains_last_good_file(self):
        target = self.dest / "garmin.json"
        target.write_text('{"old":true}')
        with self.assertRaises(ValueError):
            link.atomic_json(target, {"bad": float("nan")})
        self.assertEqual(json.loads(target.read_text()), {"old": True})

    def test_sleep_efficiency_uses_measured_sleep_and_awake_time_not_score(self):
        for asleep, awake, expected in [
            (21660, 720, 96.8), (21600, 0, 100), (0, 0, None),
            (21600, None, None), (21600, -1, None), (None, 300, None),
        ]:
            with self.subTest(asleep=asleep, awake=awake):
                health = {"sleep": [{"date": self.today, "score": 79,
                                    "total_seconds": asleep, "awake_seconds": awake}]}
                row = link.garmin_payload(health, [], "", "")["days"][0]
                self.assertEqual(row["sleep_efficiency_pct"], expected)
                self.assertNotIn("awake_seconds", row)

    def test_radar_uses_overnight_samples_only_and_preserves_zero_temperature(self):
        raw = {"dailySleepDTO": {"calendarDate": self.today, "sleepTimeSeconds": 3600,
                                 "sleepStartTimestampGMT": 1000, "sleepEndTimestampGMT": 3601000,
                                 "averageRespirationValue": 16},
               "sleepHeartRate": [{"startGMT": t, "value": v} for t, v in
                                  [(500, 40), (1000, 55), (2000, 0), (3000, 53), (3601000, 41)]],
               "skinTempDataExists": True, "avgSkinTempDeviationC": 0,
               "avgOvernightHrv": 51, "restingHeartRate": 45, "notes": "private"}
        self.assertEqual(link.overnight_markers(self.today, raw), {
            "lowest_hr": 53, "hrv_ms": 51, "breath_rate": 16, "temp_delta_c": 0})
        raw.update(skinTempDataExists=False, sleepHeartRate=[], avgOvernightHrv=-1)
        self.assertEqual(link.overnight_markers(self.today, raw), {"breath_rate": 16})
        self.assertFalse(link.overnight_markers("2020-01-01", raw))

    def test_radar_refresh_failure_does_not_erase_readings_or_copy_unapproved_fields(self):
        path = self.root / "garmin.json"
        path.write_text(json.dumps({"days": [{"date": self.today, "overnight": {
            "lowest_hr": 52, "temp_delta_c": -0.4, "private": "no"}}]}))
        client = Mock()
        client.get_sleep_data.side_effect = RuntimeError("offline")
        updates = link.fetch_radar(client.get_sleep_data, [date.today()])
        rows = [{"date": self.today, "sleep_hours": 7}]
        link.merge_radar(rows, path, updates)
        self.assertEqual(rows[0]["overnight"], {"lowest_hr": 52, "temp_delta_c": -0.4})

    def test_lock_refuses_overlap(self):
        with link.exclusive_lock(self.root / "lock"):
            with self.assertRaises(link.LinkBusy):
                with link.exclusive_lock(self.root / "lock"):
                    self.fail("lock was bypassed")


class HookTests(unittest.IsolatedAsyncioTestCase):
    async def test_successful_sync_attempts_handoff_and_exposes_failure_separately(self):
        from unittest.mock import AsyncMock, MagicMock
        from coach import oura_local as ol
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            (root/"python-env/bin").mkdir(parents=True)
            (root/"python-env/bin/python").touch()
            process=MagicMock(returncode=0)
            process.communicate=AsyncMock(return_value=(b'{"ok":true}',b""))
            with patch.object(ol,"ROOT",root), patch.object(ol,"check_key"), patch.object(ol,"configuration"), \
                 patch("asyncio.create_subprocess_exec",AsyncMock(return_value=process)), \
                 patch.object(ol,"read_dashboard",return_value={"state":"imported"}), \
                 patch.object(link,"transfer_oura",return_value={"state":"error","error":"test failure"}) as transfer:
                result=await ol.sync()
                transfer.assert_called_once()
                self.assertEqual(result["state"],"imported")
                self.assertEqual(result["open_health"]["state"],"error")

    async def test_failed_ble_sync_never_transfers(self):
        from unittest.mock import AsyncMock, MagicMock
        from coach import oura_local as ol
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);(root/"python-env/bin").mkdir(parents=True);(root/"python-env/bin/python").touch()
            process=MagicMock(returncode=1)
            process.communicate=AsyncMock(return_value=(b"",b'{"reason":"Configured ring not found."}'))
            with patch.object(ol,"ROOT",root), patch.object(ol,"check_key"), patch.object(ol,"configuration"), \
                 patch("asyncio.create_subprocess_exec",AsyncMock(return_value=process)), \
                 patch.object(link,"transfer_oura") as transfer:
                with self.assertRaises(ol.OuraError):
                    await ol.sync()
                transfer.assert_not_called()


class HourlyTests(unittest.TestCase):
    def test_paused_schedule_never_posts_sync(self):
        from scripts import oura_hourly as hourly
        with patch.object(hourly.urllib.request, "urlopen", return_value=io.BytesIO(b'{"hourly_enabled":false}')) as call:
            self.assertEqual(hourly.run(), "paused")
            self.assertEqual(call.call_count, 1)

    def test_success_is_not_reported_when_handoff_failed(self):
        from scripts import oura_hourly as hourly
        for state, expected in (("updated", "synced_and_transferred"), ("error", "synced_handoff_error")):
            with patch.object(hourly.urllib.request, "urlopen", side_effect=[
                io.BytesIO(b'{"hourly_enabled":true}'),
                io.BytesIO(json.dumps({"state": "imported", "open_health": {"state": state}}).encode()),
            ]):
                self.assertEqual(hourly.run(), expected)

    def test_absent_ring_and_overlap_are_distinguished_from_auth_failure(self):
        from scripts import oura_hourly as hourly
        for detail, expected in (
            ("Configured ring not found.", "ring_unavailable"),
            ("An Oura sync is already running.", "skipped_busy"),
            ("Ring authentication failed.", "failed"),
        ):
            error = urllib.error.HTTPError("http://127.0.0.1:8000/api/oura/sync",409,"Conflict",{},
                                           io.BytesIO(json.dumps({"detail":detail}).encode()))
            with patch.object(hourly.urllib.request, "urlopen", side_effect=[
                io.BytesIO(b'{"hourly_enabled":true}'), error,
            ]):
                self.assertEqual(hourly.run(), expected)

if __name__ == "__main__":
    unittest.main()
