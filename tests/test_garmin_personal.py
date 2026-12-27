import unittest
from datetime import date
from unittest.mock import MagicMock, AsyncMock, patch

import httpx

from coach.personal_garmin import PersonalGarmin, HybridGarmin, PersonalAPIError
from coach.garmin_client import _normalize_activity, fetch_activity_history
from coach import data_cache
from coach.activities import detail_payload
from coach.analytics import build_hr_zones


class PersonalTests(unittest.TestCase):
    def client(self, handler):
        return PersonalGarmin("synthetic-key", transport=httpx.MockTransport(handler))

    def test_token_stays_in_memory_and_daily_fields_keep_zero(self):
        calls = []
        def handler(request):
            calls.append(request)
            if request.method == "POST":
                self.assertEqual(request.headers["Authorization"], "ApiKey synthetic-key")
                return httpx.Response(200, text="synthetic-bearer")
            self.assertEqual(request.headers["Authorization"], "Bearer synthetic-bearer")
            return httpx.Response(200, json={"data": [{
                "calendarDate": "2026-12-01", "movement": {"steps": {"value": 0, "distanceInMeters": 0}},
                "calories": {"burnedTotal": 100, "burnedActive": 0},
                "stress": {"avgLevel": 0, "maxLevel": 20},
                "heartRate": {"restingValue": 50}, "bodyBattery": {"latestValue": 0},
            }]})
        c = self.client(handler)
        c.prefetch_daily(["2026-12-01"])
        self.assertEqual(c.get_stats("2026-12-01")["totalSteps"], 0)
        self.assertEqual(c.get_stats("2026-12-01")["bodyBatteryMostRecentValue"], 0)
        self.assertEqual(len(calls), 2)

    def test_sleep_wraps_dto_and_accepts_epoch_or_iso_timestamps(self):
        def handler(request):
            if request.method == "POST":
                return httpx.Response(200, text="token")
            return httpx.Response(200, json={"calendarDate": "2026-12-01",
                "sleepTimeSeconds": 0, "sleepStartTimestampLocal": "2026-12-01T01:00:00",
                "sleepEndTimestampLocal": 1796097600000})
        dto = self.client(handler).get_sleep_data("2026-12-01")["dailySleepDTO"]
        self.assertEqual(dto["sleepTimeSeconds"], 0)
        self.assertIsInstance(dto["sleepStartTimestampLocal"], int)
        self.assertEqual(dto["sleepEndTimestampLocal"], 1796097600000)

    def test_http_failure_does_not_expose_key_or_response(self):
        c = self.client(lambda r: httpx.Response(403, text="private response synthetic-key"))
        with self.assertRaises(PersonalAPIError) as caught:
            c.get_stats("2026-12-01")
        self.assertNotIn("synthetic-key", str(caught.exception))
        self.assertNotIn("private response", str(caught.exception))

    def test_failed_or_missing_official_day_uses_legacy(self):
        personal = MagicMock()
        personal.get_stats.side_effect = PersonalAPIError("Missing daily row")
        legacy = MagicMock()
        legacy.get_stats.return_value = {"totalSteps": 123}
        hybrid = HybridGarmin(legacy, personal)
        self.assertEqual(hybrid.get_stats("2026-12-01"), {"totalSteps": 123})
        self.assertEqual(hybrid.source_counts["legacy_fallback"], 1)
        hybrid.get_training_readiness("2026-12-01")
        legacy.get_training_readiness.assert_called_once()

    def test_expired_bearer_is_replaced_once(self):
        tokens, reads = [], []
        def handler(request):
            if request.method == "POST":
                tokens.append(1)
                return httpx.Response(200, text=f"token{len(tokens)}")
            reads.append(1)
            if len(reads) == 1:
                return httpx.Response(401)
            return httpx.Response(200, json=[])
        c = self.client(handler)
        self.assertEqual(c.get_activities(0, 20), [])
        self.assertEqual(len(tokens), 2)
        self.assertEqual(len(reads), 2)

    def test_activity_additional_fields_preserve_zero(self):
        row = _normalize_activity({"activityId": 1, "averageRunningCadenceInStepsPerMinute": 170,
                                  "aerobicTrainingEffect": 0, "activityTrainingLoad": 0,
                                  "hrTimeInZone_1": 10.4})
        self.assertEqual(row["avg_cadence"], 170)
        self.assertEqual(row["aerobic_training_effect"], 0)
        self.assertEqual(row["training_load"], 0)
        self.assertEqual(row["hr_zone_seconds"]["1"], 10.4)
        detail = detail_payload(row, None)
        self.assertEqual(detail["hr_zones"][0]["seconds"], 10)
        self.assertEqual(detail["summary"]["cadence_unit"], "spm")

    def test_summary_hr_zones_feed_analytics_without_duplicate_enrichment(self):
        activity = {"activity_id": "1", "date": date.today().isoformat(),
                    "hr_zone_seconds": {"1": 60, "2": 120}}
        data = build_hr_zones([activity], {})
        self.assertEqual(data["covered"], 1)
        self.assertEqual(data["easy_min"], 3)
        data = build_hr_zones([activity], {"1": {"hr_zones": [
            {"zoneNumber": 1, "secsInZone": 240},
        ]}})
        self.assertEqual(data["easy_min"], 4)

    def test_missing_one_day_does_not_disable_official_for_other_days(self):
        personal = MagicMock()
        personal.get_hrv_data.side_effect = [PersonalAPIError("Missing HRV"), {"hrvSummary": {}}]
        hybrid = HybridGarmin(MagicMock(), personal)
        hybrid.get_hrv_data("2026-12-01")
        self.assertEqual(hybrid.get_hrv_data("2026-12-02"), {"hrvSummary": {}})
        self.assertEqual(hybrid.source_counts, {"personal": 1, "legacy_fallback": 1})

    def test_rate_limit_disables_official_until_next_refresh(self):
        personal = MagicMock()
        personal.get_stats.side_effect = PersonalAPIError("Rate limit", unavailable=True)
        hybrid = HybridGarmin(MagicMock(), personal)
        hybrid.get_stats("2026-12-01")
        hybrid.get_stats("2026-12-02")
        personal.get_stats.assert_called_once()
        personal.get_stats.side_effect = None
        personal.get_stats.return_value = {"totalSteps": 1}
        hybrid.prefetch_daily(["2026-12-03"])
        self.assertEqual(hybrid.get_stats("2026-12-03")["totalSteps"], 1)

    def test_activity_pagination_continues_short_pages_until_empty(self):
        client = MagicMock()
        client.get_activities.side_effect = [[{"activityId": 1}], [{"activityId": 2}], []]
        self.assertEqual(len(fetch_activity_history(client, page_size=100)), 2)
        self.assertEqual([c.args[0] for c in client.get_activities.call_args_list], [0, 1, 2])

    def test_repeated_page_cannot_loop_forever(self):
        client = MagicMock()
        client.get_activities.return_value = [{"activityId": 1}]
        with self.assertRaisesRegex(RuntimeError, "pagination"):
            fetch_activity_history(client)

    def test_failed_refetch_keeps_good_daily_record(self):
        today = date.today().isoformat()
        result = data_cache.merge({"daily_stats": [{"date": today, "steps": 500}]},
                                  {"daily_stats": [{"date": today, "error": "offline"}]}, 90)
        self.assertEqual(result["daily_stats"][0]["steps"], 500)


class RefreshTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_refresh_passes_explicit_import_flag(self):
        from coach import server
        with patch.object(server, "_connect", AsyncMock()) as connect, \
             patch.object(server, "garmin_connected", True), \
             patch.object(server, "connection_error", None), \
             patch.object(server.sp, "load_status", return_value={}):
            response = await server.api_refresh(server.Request({"type": "http"}), full=True)
            connect.assert_awaited_once_with(full_history=True)
            self.assertEqual(response.status_code, 200)

    async def test_status_reports_hybrid_mode_and_fallbacks(self):
        import json
        from coach import server
        hybrid = HybridGarmin(MagicMock(), MagicMock())
        with patch.object(server, "garmin_client", hybrid), \
             patch.object(server, "health_data", {
                 "data_sources": {"personal": 10, "legacy_fallback": 2},
                 "personal_api_fallbacks": {"Personal API HTTP 429": 1},
             }):
            response = await server.api_status()
            body = json.loads(response.body)
            self.assertEqual(body["garmin_data_mode"], "hybrid")
            self.assertEqual(body["data_sources"]["personal"], 10)
            self.assertEqual(body["personal_api_fallbacks"]["Personal API HTTP 429"], 1)


if __name__ == "__main__":
    unittest.main()
