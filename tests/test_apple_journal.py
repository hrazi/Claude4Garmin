import json
import subprocess
import unittest
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from anthropic import BadRequestError
from fastapi.testclient import TestClient

from coach import apple_journal as journal
from coach import server
from coach.copilot_fallback import CopilotError


class AppleJournalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.socket_path = Path(self.temp.name) / "reader.sock"
        path = patch.object(journal, "READER_SOCKET", self.socket_path)
        path.start()
        self.addCleanup(path.stop)

    def test_coaching_preview_only_reads_selected_recent_entries(self) -> None:
        today = date(2026, 12, 27)
        day = today.isoformat()
        first = (today - timedelta(days=29)).isoformat()
        old = (today - timedelta(days=30)).isoformat()
        tomorrow = (today + timedelta(days=1)).isoformat()
        entry = {"id": 1, "uuid": "chosen", "title": "Weekend", "time": "08:00"}
        days = [
            {"date": day, "entries": [entry, {**entry, "uuid": "other"}]},
            {"date": first, "entries": [{**entry, "uuid": "boundary"}]},
            {"date": old, "entries": [{**entry, "uuid": "old"}]},
            {"date": tomorrow, "entries": [{**entry, "uuid": "future"}]},
        ]
        charts = {
            "dates": [old, first, day, tomorrow], "sleep_hours": [9, 6, 7, 8],
            "stress": [23, None, 0, 14], "hrv": [11, 12, 13, 14],
            "mood": [5, None, 4, None], "weight": [1, 2, 3, 4],
        }
        activities = [{"date": day, "type": "running", "duration_seconds": 1200,
                       "name": "Private location", "note": "Private note"}]
        with patch.object(journal, "read_entry", return_value="Selected text") as read:
            for invalid in ([], ["old"], ["chosen", "future"], ["deleted"]):
                with self.assertRaises(journal.JournalError):
                    journal.coaching_preview(invalid, days, charts, activities, today)
            read.assert_not_called()
            text = journal.coaching_preview(["chosen"], days, charts, activities, today)
            read.assert_called_once_with(1, "chosen")
            self.assertIn("boundary", [e["uuid"] for e in journal.recent_entries(days, today)])
        for value in ("Selected text", first, "running", "stress=0", "mood=4", "hrv=13"):
            self.assertIn(value, text)
        for value in ("other", old, tomorrow, "Private", "weight", "None"):
            self.assertNotIn(value, text)

    @patch.object(server.sys, "platform", "darwin")
    def test_preview_is_local_only_and_cannot_trigger_an_ai_request(self) -> None:
        path = "/api/apple-journal/preview"
        local = TestClient(server.app, base_url="http://localhost", client=("127.0.0.1", 1))
        remote = TestClient(server.app, base_url="http://localhost", client=("192.0.2.1", 1))
        body = {"entries": ["selected"]}
        entry = {
            "id": 42, "uuid": "selected", "date": date.today().isoformat(),
            "title": "Local only", "draft": False, "text": "Synthetic entry",
        }
        with (
            patch.object(server, "garmin_connected", True),
            patch.object(server.sm, "load_settings", return_value={}),
            patch.object(server, "_build_chart_series", return_value={}),
            patch.object(server, "_journal_activities", return_value=[]),
            patch.object(server, "_make_coach") as make,
            patch.object(journal, "_read", side_effect=[[entry], entry]) as read,
        ):
            self.assertEqual(remote.post(path, json=body).status_code, 403)
            self.assertEqual(local.post(path, json={"entries": []}).status_code, 400)
            read.assert_not_called()
            response = local.post(path, json=body)
            self.assertIn("no-store", response.headers["cache-control"])
            self.assertIn("Synthetic entry", response.json()["context"])
            make.assert_not_called()

    @patch.object(server.sys, "platform", "darwin")
    def test_coaching_requires_local_explicit_consent_to_current_provider(self) -> None:
        local = TestClient(server.app, base_url="http://localhost", client=("127.0.0.1", 1))
        remote = TestClient(server.app, base_url="http://localhost", client=("192.0.2.1", 1))
        path = "/api/apple-journal/chat"
        body = {"message": "How did I recover?", "context": "Redacted preview",
                "consent": True, "provider": "claude"}
        settings = {"ai_provider": "claude", "copilot_fallback_enabled": True}
        with (
            patch.object(server, "garmin_connected", True),
            patch.object(server.sm, "load_settings", return_value=settings),
            patch.object(server, "ClaudeCoach") as make,
            patch.object(journal, "_read") as read,
        ):
            self.assertEqual(remote.post(path, json=body).status_code, 403)
            denied = local.post(path, json=body, headers={"origin": "https://other.test"})
            self.assertEqual(denied.status_code, 403)
            for consent in (False, "true", 1, None):
                self.assertEqual(local.post(path, json={**body, "consent": consent}).status_code, 403)
            self.assertEqual(local.post(path, json={**body, "provider": "gemini"}).status_code, 409)
            self.assertEqual(local.post(path, json={**body, "context": ""}).status_code, 400)
            make.assert_not_called()
            make.return_value.chat.return_value = "Synthetic reply"
            response = local.post(path, json=body)
            self.assertEqual(response.json(), {"reply": "Synthetic reply"})
            self.assertIn("no-store", response.headers["cache-control"])
            self.assertIsNone(make.call_args.kwargs["history_file"])
            self.assertFalse(make.call_args.kwargs["copilot_fallback_enabled"])
            self.assertIn("Redacted preview", make.return_value.chat.call_args.args[0])
            self.assertTrue(settings["copilot_fallback_enabled"])
            make.return_value.chat.side_effect = RuntimeError("Private provider error")
            failed = local.post(path, json=body)
            self.assertEqual(failed.status_code, 502)
            self.assertNotIn("Private", failed.text)
            read.assert_not_called()

    @patch.object(server.sys, "platform", "darwin")
    def test_credit_failure_only_sends_approved_preview_to_copilot(self) -> None:
        local = TestClient(server.app, base_url="http://localhost", client=("127.0.0.1", 1))
        path = "/api/apple-journal/chat"
        body = {"message": "Any patterns?", "context": "Edited preview",
                "consent": True, "provider": "claude"}
        settings = {"ai_provider": "claude", "copilot_fallback_enabled": True}
        with (
            patch.object(server, "garmin_connected", True),
            patch.object(server.sm, "load_settings", return_value=settings),
            patch("coach.claude_client.Anthropic") as primary,
            patch("coach.claude_client.AsyncAnthropic"),
            patch("coach.claude_client.CopilotFallback.reply", return_value="Backup") as fallback,
            patch.object(journal, "_read") as read,
        ):
            primary.return_value.messages.create.side_effect = BadRequestError(
                "Your credit balance is too low: private details",
                response=httpx.Response(400, request=httpx.Request("POST", "https://example.test")),
                body=None,
            )
            for consent in (False, "true", 1, None):
                denied = local.post(path, json={**body, "copilot_consent": consent})
                self.assertGreaterEqual(denied.status_code, 400)
            fallback.assert_not_called()
            failed = local.post(path, json=body)
            self.assertEqual(failed.status_code, 502)
            self.assertNotIn("private details", failed.text)
            fallback.assert_not_called()

            approved = {**body, "copilot_consent": True}
            result = local.post(path, json=approved)
            self.assertEqual(result.status_code, 200)
            self.assertIn("no-store", result.headers["cache-control"])
            self.assertIn("GitHub Copilot", result.json()["reply"])
            self.assertIn("Backup", result.json()["reply"])
            fallback.assert_called_once()
            messages = fallback.call_args.args[1]
            self.assertEqual(len(messages), 1)
            self.assertEqual(json.loads(messages[0]["content"]), {
                "question": body["message"], "reviewed_context": body["context"],
            })
            fallback.side_effect = CopilotError("private details")
            failed = local.post(path, json=approved)
            self.assertEqual(failed.status_code, 502)
            self.assertIn("GitHub Copilot", failed.text)
            self.assertNotIn("private details", failed.text)
            self.assertIn("credit", local.post(path, json=body).text)
            self.assertEqual(fallback.call_count, 2)
            read.assert_not_called()

    @patch.object(server.sys, "platform", "darwin")
    def test_stale_copilot_approval_stops_before_sending(self) -> None:
        local = TestClient(server.app, base_url="http://localhost", client=("127.0.0.1", 1))
        with (
            patch.object(server, "garmin_connected", True),
            patch.object(server.sm, "load_settings") as load,
            patch.object(server, "_make_coach") as make,
        ):
            make.return_value.chat.return_value = "Unexpected send"
            for provider, enabled in (("claude", False), ("gemini", True)):
                load.return_value = {"ai_provider": provider, "copilot_fallback_enabled": enabled}
                result = local.post("/api/apple-journal/chat", json={
                    "message": "Question", "context": "Preview", "provider": provider,
                    "consent": True, "copilot_consent": True,
                })
                self.assertEqual(result.status_code, 409)
            make.assert_not_called()

    def test_reader_returns_metadata_then_only_the_requested_body(self) -> None:
        self.socket_path.touch()
        row = {
            "id": 9, "uuid": "entry", "draft": False,
            "date": "2026-12-26 12:15:00", "hasText": True,
        }
        with (
            patch.object(journal, "_reader_request") as request,
            patch.object(journal.subprocess, "run") as direct,
        ):
            request.side_effect = [[row], {**row, "text": "private"}]
            days = journal.read_days({}, [])
            self.assertEqual(days[0]["entries"][0]["id"], 9)
            self.assertNotIn("text", days[0]["entries"][0])
            self.assertEqual(journal.read_entry(9, "entry"), "private")
            direct.assert_not_called()

    def test_reader_denial_never_falls_back_to_python(self) -> None:
        self.socket_path.touch()
        with patch.object(journal.subprocess, "run") as direct:
            with self.assertRaisesRegex(journal.JournalError, "Garmin Journal Reader"):
                journal.read_days({}, [])
            direct.assert_not_called()

    def test_local_days_group_entries_and_keep_missing_readings_distinct(self) -> None:
        row = {"date": "2026-12-01 23:45:00", "text": "Evening", "draft": False}
        entries = [
            {**row, "draft": True, "text": "Draft"},
            {**row, "date": "2026-12-02 00:15:00", "text": "Next day"},
            row,
            {**row, "date": "2026-12-01 08:00:00", "title": "Morning"},
        ]
        result = subprocess.CompletedProcess([], 0, json.dumps(entries))
        with patch.object(journal, "_executable", return_value="/bin/journal-cli"), \
             patch.object(journal.subprocess, "run", return_value=result) as run:
            days = journal.read_days(
                {"dates": ["2026-12-01"], "steps": [0], "sleep_hours": [None]},
                [{"date": "2026-12-01", "name": "Ride", "activity_id": 42}],
            )
        self.assertEqual(run.call_args.args[0], ["/bin/journal-cli", "list", "--json"])
        self.assertEqual([len(day["entries"]) for day in days], [1, 2])
        self.assertEqual(days[1]["steps"], 0)
        self.assertIsNone(days[0]["steps"])
        self.assertEqual(days[1]["activities"][0]["name"], "Ride")
        self.assertNotIn("Evening", str(days))
        self.assertEqual(days[1]["entries"][0]["time"], "23:45")

    @patch.object(journal, "_executable", return_value="/bin/journal-cli")
    def test_empty_and_invalid_output_are_distinct(self, _cli) -> None:
        with patch.object(journal.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "[]")
            self.assertEqual(journal.read_days({}, []), [])
            run.return_value = subprocess.CompletedProcess([], 0, "private malformed data")
            with self.assertRaises(journal.JournalError) as caught:
                journal.read_days({}, [])
            self.assertNotIn("private", str(caught.exception))

    @patch.object(journal, "_executable", return_value="/bin/journal-cli")
    def test_open_only_the_selected_non_draft_entry(self, _cli) -> None:
        row = {"id": 7, "uuid": "original", "draft": False, "text": "Body"}
        with patch.object(journal.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, json.dumps(row))
            self.assertEqual(journal.read_entry(7, "original"), "Body")
            self.assertEqual(run.call_args.args[0][1:], ["show", "7", "--json"])
            with self.assertRaises(journal.JournalError):
                journal.read_entry(7, "different")
            row["draft"] = True
            run.return_value = subprocess.CompletedProcess([], 0, json.dumps(row))
            with self.assertRaises(journal.JournalError):
                journal.read_entry(7, "original")

    def test_unavailable_cli_does_not_echo_private_diagnostics(self) -> None:
        with patch.object(journal, "_executable", return_value="/bin/journal-cli"), \
             patch.object(journal.subprocess, "run", return_value=subprocess.CompletedProcess(
                 [], 1, "", "private diagnostics"
             )):
            with self.assertRaises(journal.JournalError) as caught:
                journal.read_days({}, [])
        self.assertNotIn("private diagnostics", str(caught.exception))

    @patch.object(server.sys, "platform", "darwin")
    def test_journal_is_local_only_on_demand_and_escaped(self) -> None:
        local = TestClient(server.app, base_url="http://localhost", client=("127.0.0.1", 1))
        remote = TestClient(server.app, base_url="http://localhost", client=("192.0.2.1", 1))
        path = "/daily?tab=apple"
        with patch.object(server, "garmin_connected", True), \
             patch.object(server.sm, "load_settings", return_value={"lan_access": False}), \
             patch.object(server, "_build_chart_series", return_value={}), \
             patch.object(server.tl, "load_training_log", return_value=None), \
             patch.object(server.ma, "merge_into", return_value=[]), \
             patch.object(journal, "read_days", return_value=[]) as read:
            self.assertNotIn("Apple Journal", remote.get("/daily").text)
            self.assertIn("Apple Journal", local.get("/daily").text)
            self.assertEqual(remote.get(path).status_code, 403)
            self.assertEqual(local.get(path, headers={"host": "example.org"}).status_code, 403)
            self.assertEqual(local.get(path, headers={"sec-fetch-site": "cross-site"}).status_code, 403)
            read.assert_not_called()
            read.return_value = [{
                "date": "2026-12-01", "entries": [{"title": "<script>private</script>", "text": "Body"}],
                "activities": [], "steps": None, "sleep_hours": None, "hrv": None, "resting_hr": None,
            }]
            response = local.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["cache-control"])
        self.assertIn("&lt;script&gt;private&lt;/script&gt;", response.text)
        self.assertNotIn("Body", response.text)
        self.assertNotIn("cdn.jsdelivr.net", response.text)

    @patch.object(server.sys, "platform", "darwin")
    def test_journal_is_a_local_feed_type_not_a_workout(self) -> None:
        path = "/api/activities?journal=1"
        local = TestClient(server.app, base_url="http://localhost", client=("127.0.0.1", 1))
        remote = TestClient(server.app, base_url="http://localhost", client=("192.0.2.1", 1))
        workout = {
            "date": "2026-12-01", "activity_id": 42, "type": "running",
            "start_time": "2026-12-01 10:00:00", "distance_meters": 5000,
        }
        history = {"activities": [workout]}
        entry = {
            "date": "2026-12-01 08:00:00", "title": "Private", "draft": False,
            "id": 7, "uuid": "original", "text": "Body",
        }
        with (
            patch.object(server, "garmin_connected", True),
            patch.object(server.sm, "load_settings", return_value={}),
            patch.object(server, "_load_activity_history", return_value=history),
            patch.object(server.tl, "load_training_log", return_value=history),
            patch.object(server.ma, "merge_into", side_effect=lambda rows: rows),
            patch.object(server, "_build_chart_series", return_value={}),
            patch.object(journal, "_read") as read,
        ):
            self.assertEqual(remote.get(path).json()["total"], 1)
            self.assertEqual(local.get("/api/activities").json()["total"], 1)
            self.assertEqual(local.get(path, headers={"host": "other.test"}).json()["total"], 1)
            cross_site = local.get(path, headers={"sec-fetch-site": "cross-site"})
            self.assertEqual(cross_site.json()["total"], 1)
            read.assert_not_called()
            read.return_value = [
                entry, {**entry, "id": 8, "uuid": "second", "date": "2026-12-01 20:00:00"},
                {**entry, "draft": True},
                {**entry, "id": 9, "uuid": "rest", "date": "2026-12-08"},
            ]
            response = local.get(path)
            feed = response.json()
            self.assertEqual(
                [a["activity_id"] for a in feed["activities"]],
                ["journal-rest", "journal-second", "42", "journal-original"],
            )
            self.assertNotIn("Private", response.text)
            self.assertNotIn("Body", response.text)
            self.assertIn("no-store", response.headers["cache-control"])
            self.assertEqual(feed["streaks"]["active_weeks"], 1)
            page = local.get(path + "&group=journal&limit=1&offset=1").json()
            self.assertEqual(page["total"], 3)
            self.assertEqual(page["activities"][0]["activity_id"], "journal-second")
            self.assertIn('id="journal-second"', local.get("/daily?tab=apple").text)
            grid = local.get("/api/activities/weeks?journal=1").json()
            self.assertEqual(grid["total"], 4)
            self.assertEqual(grid["streaks"], feed["streaks"])
            self.assertEqual(grid["weeks"][0]["days"][1][0]["group"], "journal")
            self.assertEqual(sum(w["distance_m"] for w in grid["weeks"]), 5000)
            self.assertEqual(history["activities"], [workout])
            read.side_effect = journal.JournalError("unavailable")
            self.assertEqual(local.get(path).json()["total"], 1)

    @patch.object(server.sys, "platform", "darwin")
    def test_entry_text_requires_local_request_and_is_not_cached(self) -> None:
        path = "/api/apple-journal/entry"
        body = {"id": 7, "uuid": "original"}
        local = TestClient(server.app, base_url="http://localhost", client=("127.0.0.1", 1))
        remote = TestClient(server.app, base_url="http://localhost", client=("192.0.2.1", 1))
        with (
            patch.object(server, "garmin_connected", True),
            patch.object(server.sm, "load_settings", return_value={}),
            patch.object(journal, "read_entry", return_value="Body") as read,
        ):
            self.assertEqual(remote.post(path, json=body).status_code, 403)
            denied = local.post(path, json=body, headers={"origin": "http://other.test"})
            self.assertEqual(denied.status_code, 403)
            self.assertEqual(local.post(path, json={**body, "id": "--live"}).status_code, 400)
            read.assert_not_called()
            response = local.post(path, json=body)
        self.assertEqual(response.json(), {"text": "Body"})
        self.assertIn("no-store", response.headers["cache-control"])
