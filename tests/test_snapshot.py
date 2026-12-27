import json
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from unittest.mock import AsyncMock

from coach import snapshot
from coach import snapshot_publisher as publisher
from online import runtime


def synthetic_payload():
    """Usable demo without reading any real athlete stores."""
    from contextlib import ExitStack
    from datetime import date
    from coach import server, checkin, goals, training_plan, weekly_review
    data = fixture()
    today = date.today().isoformat()
    data["activities"][0]["date"] = today
    hd = {"activities": data["activities"], "daily_stats": [
        {"date": today, "steps": 5000, "stress_avg": 25, "resting_hr": 60},
    ], "sleep": [], "hrv": [], "training_readiness": [], "stress_intraday": []}
    settings = {"units": "mi", "athlete_profile": {}}
    with ExitStack() as stack:
        stack.enter_context(patch.object(checkin, "_load", return_value={"entries": {}, "habits": []}))
        stack.enter_context(patch.object(checkin, "load_habits", return_value=[]))
        stack.enter_context(patch.object(goals, "load_goals", return_value=[]))
        stack.enter_context(patch.object(training_plan, "load_plan", return_value=None))
        stack.enter_context(patch.object(weekly_review, "list_reviews", return_value=[]))
        stack.enter_context(patch.object(server, "health_data", hd))
        history = {"activities": data["activities"], "fetched_at": today}
        return snapshot.build_payload(hd, settings, history, {}, server._build_chart_series(),
                                      server._analytics_payload(history, hd, {}),
                                      {"date": today, "adaptation": None})


def fixture():
    return {
        "metadata": {"schema": 1, "captured_at": "2026-08-24T12:00:00+00:00",
                     "as_of_date": "2026-08-24", "garmin_fetched_at": "2026-08-24",
                     "activities_fetched_at": "2026-08-24T11:00:00"},
        "responses": {"/api/units": {"units": "mi"}, "/api/charts-data": {"dates": []},
                      "/api/goals": {"goals": []}, "/api/analytics": {},
                      "/api/plan": {"plan": None}, "/api/weekly-review": {"reviews": []}},
        "activities": [
            {"activity_id": "1", "type": "running", "name": "Morning run",
             "date": "2026-08-24", "distance_meters": 5000, "duration_seconds": 1800},
            {"activity_id": "2", "type": "cycling", "name": "Evening ride",
             "date": "2025-08-20", "distance_meters": 20000, "duration_seconds": 3600},
        ],
        "details": {},
        "journal": {},
    }


class SnapshotTests(unittest.TestCase):
    def test_export_only_copies_allowlisted_assets_and_never_raw_data(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "export"
            snapshot.write_bundle(fixture(), path)
            self.assertTrue((path / "api/index.py").exists())
            self.assertTrue((path / "private/snapshot.json").exists())
            self.assertFalse((path / "data").exists())
            self.assertFalse((path / "coach/server.py").exists())
            self.assertFalse((path / ".env").exists())
            self.assertNotIn("copilot", "\n".join(str(p) for p in path.rglob("*")))
            for page in ("index", "charts", "analytics", "activities", "goals", "plan", "daily", "review"):
                text = (path / f"private/pages/{page}.html").read_text()
                self.assertIn("snapshot.js", text)
                self.assertNotIn('href="/open-health"', text)
                self.assertNotIn("localhost:8090", text)
                self.assertIn('window.GARMIN_SNAPSHOT_DATE="2026-08-24"', text)
                self.assertNotIn("{{", text)

    def test_activity_export_strips_unknown_fields(self):
        raw = {**fixture()["activities"][0], "oauth_token": "SECRET", "ownerEmail": "SECRET",
               "beginLatitude": 1, "note": "PRIVATE JOURNAL", "device_name": "Watch"}
        cleaned = snapshot.activity_rows([raw])[0]
        self.assertNotIn("oauth_token", cleaned)
        self.assertNotIn("ownerEmail", cleaned)
        self.assertNotIn("beginLatitude", cleaned)
        self.assertNotIn("note", cleaned)
        self.assertEqual(cleaned["activity_id"], "1")

    def test_export_refuses_populated_directory(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)
            (path / ".env").write_text("secret")
            with self.assertRaises(ValueError):
                snapshot.write_bundle(fixture(), path)

    def test_journal_notes_are_not_included_in_either_today_copy(self):
        from coach import checkin
        with patch.object(checkin, "get_entry", return_value={
            "date": "2026-08-24", "note": "NEVER_EXPORT_THIS", "habits": {},
        }):
            data = synthetic_payload()
        self.assertNotIn("NEVER_EXPORT_THIS", json.dumps(data))


class RuntimeTests(unittest.TestCase):
    def test_read_only_rejects_every_mutating_verb_and_unknown_api(self):
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            self.assertEqual(runtime.api_response(fixture(), "/api/goals", {}, method)[0], 405)
        for path in ("/api/chat/history", "/api/memory", "/api/token-usage", "/api/credentials"):
            self.assertEqual(runtime.api_response(fixture(), path, {})[0], 404)

    def test_filters_pagination_and_streak_date_are_frozen(self):
        data = fixture()
        status, body = runtime.api_response(data, "/api/activities", {"group": ["run"]})
        self.assertEqual(status, 200)
        self.assertEqual(body["total"], 1)
        self.assertEqual(body["activities"][0]["name"], "Morning run")
        self.assertEqual(body["streaks"]["current"], 1)
        _, page = runtime.api_response(data, "/api/activities", {"offset": ["1"], "limit": ["1"]})
        self.assertEqual(page["activities"][0]["activity_id"], "2")
        _, search = runtime.api_response(data, "/api/activities", {"search": ["ride"], "year": ["2025"]})
        self.assertEqual(search["total"], 1)

    def test_uncached_detail_does_not_fetch_garmin(self):
        status, body = runtime.api_response(fixture(), "/api/activities/1", {})
        self.assertEqual(status, 200)
        self.assertEqual(body["summary"]["activity_id"], "1")
        self.assertFalse(body["cached"])
        self.assertFalse(body["fetched_now"])
        self.assertTrue(body["snapshot_detail_missing"])
        self.assertEqual(runtime.api_response(fixture(), "/api/activities/unknown", {})[0], 404)

    def test_grid_and_invalid_queries(self):
        _, body = runtime.api_response(fixture(), "/api/activities/weeks", {"group": ["run"]})
        self.assertEqual(body["total"], 1)
        self.assertEqual(len(body["weeks"]), 1)
        self.assertEqual(runtime.api_response(fixture(), "/api/activities", {"limit": ["bad"]})[0], 400)

    def test_filesystem_requests_are_allowlisted(self):
        for path in ("/private/snapshot.json", "/.env", "/../snapshot.json", "/api/index.py"):
            self.assertIsNone(runtime.asset_path(path))
        self.assertEqual(runtime.asset_path("/charts"), "pages/charts.html")
        self.assertEqual(runtime.asset_path("/static/style.css"), "static/style.css")


class PublisherTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.status_patch = patch.object(publisher, "STATUS_FILE", Path(temp.name) / "status.json")
        self.status_patch.start()
        self.addCleanup(self.status_patch.stop)
        self.settings = {"snapshot_project_id": "prj_test", "snapshot_team_id": "team_test"}
        self.project = {"id": "prj_test", "accountId": "team_test", "name": "snapshot-test",
                        "ssoProtection": {"deploymentType": "all"}}

    def test_preview_only_protection_blocks_upload(self):
        project = {**self.project, "ssoProtection": {"deploymentType": "prod_deployment_urls_and_all_previews"}}
        with patch.object(publisher, "run_cli", return_value=json.dumps(project)) as cli:
            with self.assertRaises(publisher.PublishError):
                publisher.publish(fixture(), self.settings)
        self.assertEqual(cli.call_count, 1)
        self.assertEqual(publisher.load_status()["state"], "error")

    def test_failed_deploy_preserves_last_success(self):
        publisher.save_status(state="published", last_success="old", url="https://old.vercel.app")
        with patch.object(publisher, "run_cli", side_effect=[
            json.dumps(self.project), json.dumps(self.project), publisher.PublishError("Deployment failed"),
        ]):
            with self.assertRaises(publisher.PublishError):
                publisher.publish(fixture(), self.settings)
        status = publisher.load_status()
        self.assertEqual(status["last_success"], "old")
        self.assertEqual(status["url"], "https://old.vercel.app")
        self.assertEqual(status["state"], "error")

    def test_success_uploads_only_isolated_bundle_after_two_protection_checks(self):
        def cli(args, cwd=None, timeout=60):
            if args[0] == "api":
                return json.dumps(self.project)
            self.assertEqual(args[0], "deploy")
            self.assertTrue((cwd / "private/snapshot.json").is_file())
            self.assertFalse((cwd / ".git").exists())
            self.assertFalse((cwd / "data/settings.json").exists())
            return "https://snapshot-test-abc.vercel.app"
        with patch.object(publisher, "run_cli", side_effect=cli) as mock:
            state = publisher.publish(fixture(), self.settings)
        self.assertEqual(state["state"], "published")
        self.assertEqual(state["last_success"], fixture()["metadata"]["captured_at"])
        self.assertEqual([c.args[0][0] for c in mock.call_args_list], ["api", "api", "deploy", "api"])


class AutoPublishTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_full_history_sync_never_publishes(self):
        from coach import server
        with patch.object(server.sm, "load_settings", return_value={"snapshot_auto_publish": True}), \
             patch.object(server, "garmin_connected", True), \
             patch.object(server, "health_data", {"daily_stats": []}), \
             patch.object(server, "_snapshot_requested", True), \
             patch.object(server, "_snapshot_enrichment", None), \
             patch.object(server, "_load_activity_history", AsyncMock(return_value={"error": "offline"})), \
             patch.object(server.sp, "save_status") as status, \
             patch.object(server.sp, "publish") as publish:
            await server._publish_snapshots()
            publish.assert_not_called()
            self.assertEqual(status.call_args.kwargs["state"], "error")

    async def test_disable_switch_stops_queued_publication(self):
        from coach import server
        with patch.object(server.sm, "load_settings", return_value={"snapshot_auto_publish": False}), \
             patch.object(server, "_snapshot_requested", True), \
             patch.object(server.sp, "publish") as publish:
            await server._publish_snapshots()
            publish.assert_not_called()

    async def test_repeated_refresh_requests_share_one_worker(self):
        from coach import server
        gate = asyncio.Event()
        calls = []
        async def worker():
            calls.append(1)
            await gate.wait()
        with patch.object(server, "_snapshot_task", None), \
             patch.object(server, "_snapshot_requested", False), \
             patch.object(server, "_snapshot_enrichment", None), \
             patch.object(server, "_publish_snapshots", worker):
            server._request_snapshot()
            first = server._snapshot_task
            server._request_snapshot()
            self.assertIs(server._snapshot_task, first)
            self.assertTrue(server._snapshot_requested)
            gate.set()
            await first
            self.assertEqual(calls, [1])


if __name__ == "__main__":
    unittest.main()
