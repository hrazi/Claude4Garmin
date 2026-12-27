import json
import sqlite3
import struct
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from unittest.mock import AsyncMock

from coach import oura_local as oura
from coach.oura_protocol import decode_event, packets, validate_batch


class ProtocolTests(unittest.TestCase):
    def test_notification_framing_and_truncation(self):
        self.assertEqual(packets(b"\x11\x01\x00\x0d\x01\x64"), [(17, b"\x00"), (13, b"\x64")])
        with self.assertRaises(ValueError):
            packets(b"\x11\x04\x00")

    def test_only_confirmed_scalar_decoders_and_no_fake_spo2(self):
        self.assertEqual(decode_event(0x5d, b"\x3c\x28\x3e\x2a"),
                         {"hr_bpm": [60, 62], "rmssd_ms": [40, 42], "interval_min": 5})
        self.assertEqual(decode_event(0x75, struct.pack("<hh", 3310, 3320)), {"temps_c": [33.1, 33.2]})
        self.assertIsNone(decode_event(0x8b, b"\x00\x55\x99"))
        self.assertIsNone(decode_event(0x49, b"opaque sleep score"))

    def test_no_cursor_advance_without_terminator_or_on_corruption(self):
        event = (0x5d, struct.pack("<I", 100) + b"\x3c\x28")
        with self.assertRaises(ValueError):
            validate_batch([event], 0)
        summary = (0x11, b"\x01\x00" + struct.pack("<I", 0))
        rows, cursor, left = validate_batch([event, summary], 0)
        self.assertEqual((len(rows), cursor, left), (1, 101, 0))
        corrupt = (0x5d, struct.pack("<I", 4000000000) + b"\x3c\x28")
        with self.assertRaises(ValueError):
            validate_batch([corrupt, summary], 0)
        rows, cursor, _ = validate_batch([event, summary], 101)
        self.assertEqual((rows, cursor), ([], 101))


class OuraTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.patcher = patch.object(oura, "ROOT", self.root)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.now = int(datetime(2026, 12, 26, 12, tzinfo=timezone.utc).timestamp())

    def db(self):
        connection = sqlite3.connect(self.root / "oura.db")
        self.addCleanup(connection.close)
        connection.executescript(oura.SCHEMA)
        return connection

    def event(self, c, tag, ds, data, serial="ring-a"):
        c.execute("INSERT INTO events(serial,tag,name,ring_timestamp,body,decoded_json,captured_unix) VALUES(?,?,?,?,?,?,?)",
                  (serial, tag, "event", ds, b"body"+str(ds).encode()+str(tag).encode(),
                   json.dumps(data), self.now))

    def test_empty_setup_is_not_a_successful_sync(self):
        d = oura.read_dashboard(now=self.now)
        self.assertEqual(d["state"], "not_synced")
        self.assertEqual(d["days"], [])
        self.assertFalse(d["key_available"])

    def test_unanchored_events_never_use_download_time_as_measurement_time(self):
        with self.db() as c:
            self.event(c, 0x5d, 100, {"hr_bpm": [60], "rmssd_ms": [40]})
        d = oura.read_dashboard(now=self.now)
        self.assertEqual(d["days"], [])
        self.assertEqual(d["undated_events"], 1)
        self.assertEqual(d["scores"], None)

    def test_confirmed_anchor_dates_metrics_and_sleep_is_not_a_score(self):
        with self.db() as c:
            self.event(c, 0x42, 1000, {"unix_time": self.now})
            self.event(c, 0x5d, 900, {"hr_bpm": [60, 62], "rmssd_ms": [40, 42]})
            self.event(c, 0x75, 910, {"temps_c": [33, 34]})
            self.event(c, 0x76, 950, {"bedtime_start_ds": 100, "bedtime_end_ds": 900})
        d = oura.read_dashboard(now=self.now)
        self.assertEqual(len(d["days"]), 1)
        row = d["days"][0]
        self.assertEqual(row["hrv_median_ms"], 41)
        self.assertEqual(row["hr_median_bpm"], 61)
        self.assertEqual(row["temperature_median_c"], 33.5)
        self.assertEqual(row["sleep_window_minutes"], 80/60)
        self.assertIsNone(d["scores"])
        self.assertNotIn("ring-a", json.dumps(d))

    def test_reboot_and_multiple_devices_do_not_share_anchors(self):
        with self.db() as c:
            self.event(c, 0x42, 1000, {"unix_time": self.now})
            self.event(c, 0x5d, 1000, {"hr_bpm": [65]}, serial="ring-b")
            self.event(c, 0x41, 0, {})
            self.event(c, 0x5d, 10, {"hr_bpm": [70]})
        d = oura.read_dashboard(now=self.now)
        self.assertEqual(d["days"], [])
        self.assertEqual(d["undated_events"], 2)

    def test_import_does_not_modify_existing_sqlite(self):
        with self.db() as c:
            self.event(c, 0x5d, 100, {"hr_bpm": [60]})
        before = (self.root/"oura.db").read_bytes()
        oura.read_dashboard(now=self.now)
        self.assertEqual((self.root/"oura.db").read_bytes(), before)

    def test_no_cloud_context_without_explicit_opt_in(self):
        data = {"days": [{"date": "2026-12-26", "hrv_median_ms": 40}],
                "last_sync": "2026-12-26T12:00:00+00:00", "stale": False}
        self.assertEqual(oura.format_for_prompt(data, enabled=False), "")
        text = oura.format_for_prompt(data, enabled=True)
        self.assertIn("Oura", text)
        self.assertIn("not comparable", text)
        self.assertNotIn("readiness score: 40", text)

    def test_old_data_is_flagged_not_live(self):
        with self.db() as c:
            c.execute("INSERT INTO sync_state VALUES(?,?,?)", ("ring-a", 1, self.now-3*86400))
        self.assertTrue(oura.read_dashboard(now=self.now)["stale"])

    def test_invalid_database_has_clear_error(self):
        (self.root/"oura.db").write_bytes(b"not sqlite")
        with self.assertRaises(oura.OuraError):
            oura.read_dashboard(now=self.now)

    def test_corrupt_or_unvalidated_decodes_are_not_interpreted(self):
        with self.db() as c:
            self.event(c, 0x42, 1000, {"unix_time": self.now})
            self.event(c, 0x5d, 1001, {"hr_bpm": [0, -5, 900, True, "60"], "rmssd_ms": [0, 255]})
            self.event(c, 0x8b, 1002, {"spo2_ratio": 0.7})
        d = oura.read_dashboard(now=self.now)
        self.assertEqual(d["days"], [])
        self.assertEqual(d["latest_readings"], [])

    def test_clock_disagreement_withholds_instead_of_faking_a_day(self):
        with self.db() as c:
            self.event(c, 0x42, 1000, {"unix_time": self.now-7200})
            self.event(c, 0x5d, 1500, {"hr_bpm": [60]})
            self.event(c, 0x42, 2000, {"unix_time": self.now})
        d = oura.read_dashboard(now=self.now)
        self.assertEqual(d["days"], [])
        self.assertEqual(d["undated_events"], 1)

    def test_secret_file_permissions_and_strict_key_validation(self):
        (self.root/"ring.key").write_text("ab"*16)
        (self.root/"ring.key").chmod(0o644)
        with self.assertRaises(oura.OuraError):
            oura.check_key()
        (self.root/"ring.key").chmod(0o600)
        oura.check_key()
        (self.root/"ring.key").write_text("not a key")
        with self.assertRaises(oura.OuraError):
            oura.check_key()


class RouteTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from coach import server
        self.server = server
        self.client = TestClient(server.app, client=("127.0.0.1", 50000))
        self.settings = patch.object(server.sm, "load_settings", return_value={"lan_access": False})
        self.settings.start()
        self.addCleanup(self.settings.stop)

    def test_remote_requests_cannot_access_oura(self):
        from fastapi.testclient import TestClient
        client = TestClient(self.server.app, client=("192.0.2.1", 50000))
        for path in ("/oura", "/api/oura"):
            self.assertEqual(client.get(path).status_code, 403)
        self.assertEqual(client.post("/api/oura/sync").status_code, 403)

    def test_oura_shortcut_opens_settings_instead_of_a_top_level_tab(self):
        response = self.client.get("/oura", follow_redirects=False)
        self.assertTrue(response.is_redirect)
        self.assertEqual(response.headers["location"], "/settings#oura")
        header = self.client.get("/open-health").text
        self.assertNotIn('href="/oura"', header)
        self.assertIn('href="/settings"', header)

    def test_oura_settings_are_local_only(self):
        from fastapi.testclient import TestClient
        remote = TestClient(self.server.app, client=("192.0.2.1", 50000))
        with patch.object(self.server.cm, "load_all_credentials", return_value={}), \
             patch.object(self.server.cm, "load_credential", return_value=None), \
             patch.object(self.server.skm, "load_skills", return_value=[]), \
             patch.object(self.server.mm, "load_memory", return_value={}), \
             patch.object(self.server, "_nutrition_status", return_value={}), \
             patch.object(self.server, "_get_local_ip", return_value=""):
            local_page = self.client.get("/settings")
            remote_page = remote.get("/settings")
        self.assertEqual(local_page.status_code, 200)
        self.assertEqual(remote_page.status_code, 200)
        for marker in ('data-panel="oura"', 'id="panel-oura"', 'id="oura-sync"',
                       'id="oh-hourly"', 'id="oura-consent"', '/static/oura.js'):
            self.assertIn(marker, local_page.text)
            self.assertNotIn(marker, remote_page.text)

    def test_open_health_stays_inside_coach_navigation(self):
        with patch.object(self.server, "garmin_connected", True):
            charts = self.client.get("/charts")
        self.assertIn('href="/open-health"', charts.text)
        self.assertNotIn("localhost:8090", charts.text)
        page = self.client.get("/open-health")
        self.assertEqual(page.status_code, 200)
        self.assertIn('href="/"', page.text)
        self.assertIn('href="/charts"', page.text)
        self.assertRegex(page.text, r'<a href="/open-health"[^>]*aria-current="page"')
        self.assertRegex(page.text, r'<iframe\b[^>]*src="//localhost:8090/"')
        self.assertNotIn('target="_blank"', page.text)

    def test_open_health_is_hidden_and_blocked_off_mac(self):
        from fastapi.testclient import TestClient
        remote = TestClient(self.server.app, client=("192.0.2.1", 50000))
        with patch.object(self.server, "garmin_connected", True):
            charts = remote.get("/charts", follow_redirects=False)
        self.assertEqual(charts.status_code, 200)
        self.assertNotIn('href="/open-health"', charts.text)
        self.assertEqual(remote.get("/open-health").status_code, 403)

    def test_cross_origin_sync_blocked_before_bluetooth(self):
        with patch.object(oura, "sync", AsyncMock()) as sync:
            r = self.client.post("/api/oura/sync", headers={"origin": "https://unrelated.example"})
            self.assertEqual(r.status_code, 403)
            sync.assert_not_called()

    def test_refresh_syncs_paired_ring_even_when_garmin_fails(self):
        with tempfile.TemporaryDirectory() as td, patch.object(oura, "ROOT", Path(td)), \
             patch.object(self.server, "_connect", AsyncMock()) as connect, \
             patch.object(self.server, "garmin_connected", False), \
             patch.object(self.server.sp, "load_status", return_value={}), \
             patch.object(oura, "sync", AsyncMock(return_value={
                 "state": "imported", "days": [{"private": True}], "open_health": {"state": "updated"},
             })) as sync:
            (Path(td) / "ring.key").touch()
            result = self.client.post("/api/refresh").json()
            connect.assert_awaited_once_with(full_history=False)
            sync.assert_awaited_once_with()
            self.assertFalse(result["ok"])
            self.assertEqual(result["oura"], {"state": "imported", "open_health": "updated"})

    def test_refresh_preserves_garmin_success_when_ring_unavailable(self):
        with tempfile.TemporaryDirectory() as td, patch.object(oura, "ROOT", Path(td)), \
             patch.object(self.server, "_connect", AsyncMock()), \
             patch.object(self.server, "garmin_connected", True), \
             patch.object(self.server.sp, "load_status", return_value={}), \
             patch.object(oura, "sync", AsyncMock(side_effect=oura.OuraError("Configured ring not found."))):
            (Path(td) / "ring.key").touch()
            result = self.client.post("/api/refresh").json()
            self.assertTrue(result["ok"])
            self.assertEqual(result["oura"]["error"], "Configured ring not found.")

    def test_refresh_skips_bluetooth_for_unpaired_remote_or_full_import(self):
        from fastapi.testclient import TestClient
        remote = TestClient(self.server.app, client=("192.0.2.1", 50000))
        with tempfile.TemporaryDirectory() as td, patch.object(oura, "ROOT", Path(td)), \
             patch.object(self.server, "_connect", AsyncMock()), \
             patch.object(self.server.sp, "load_status", return_value={}), \
             patch.object(oura, "sync", AsyncMock()) as sync:
            self.assertNotIn("oura", self.client.post("/api/refresh").json())
            (Path(td) / "ring.key").touch()
            self.assertNotIn("oura", remote.post("/api/refresh").json())
            self.assertNotIn("oura", self.client.post("/api/refresh?full=true").json())
            response = self.client.post("/api/refresh", headers={"origin": "https://unrelated.example"})
            self.assertEqual(response.status_code, 403)
            sync.assert_not_awaited()

    def test_missing_consent_never_calls_ai(self):
        with patch.object(self.server, "_make_coach") as make:
            self.assertEqual(self.client.post("/api/oura/chat", json={"message": "test", "consent": False}).status_code, 403)
            make.assert_not_called()

    def test_separate_ai_history_and_no_garmin_mutation(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td, patch.object(oura, "ROOT", Path(td)), \
             patch.object(oura, "read_dashboard", return_value={
                 "days": [{"date": "2026-12-26", "hrv_median_ms": 40}],
                 "last_sync": "2026-12-26T12:00:00+00:00", "stale": False,
             }), patch.object(self.server, "_make_coach") as make:
            make.return_value.chat.return_value = "Synthetic Oura answer"
            before = self.server.health_summary
            r = self.client.post("/api/oura/chat", json={"message": "test", "consent": True})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(make.call_args.args[1].parent, Path(td))
            self.assertEqual(self.server.health_summary, before)

    def test_snapshot_has_no_oura_route_or_assets(self):
        from online.runtime import asset_path, api_response
        self.assertIsNone(asset_path("/oura"))
        self.assertIsNone(asset_path("/static/oura.js"))
        self.assertEqual(api_response({"responses": {}}, "/api/oura", {})[0], 404)


if __name__ == "__main__":
    unittest.main()
