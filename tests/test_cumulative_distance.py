import unittest
from datetime import date

from coach import analytics, server


class CumulativeDistanceTests(unittest.TestCase):
    def test_resets_each_year_and_sums_runs_before_rounding(self) -> None:
        rows = [
            {"date": "2025-01-02", "type": "running", "distance_meters": 1000.25},
            {"date": "2024-12-31", "type": "running", "distance_meters": 300},
            {"date": "2025-01-01", "type": "walking", "distance_meters": 700},
            {"start_time": "2025-01-02T17:00", "type": "trail_running",
             "distance_meters": 200.25, "activity_id": "manual_test"},
            {"date": "2025-01-01", "type": "treadmill_running", "distance_meters": 20},
            {"date": "2025-01-04", "type": "running", "distance_meters": 999},
        ]
        result = analytics.build_cumulative(rows, date(2025, 1, 3))
        self.assertEqual(result["run"]["years"]["2024"], {"12-31": 300})
        self.assertEqual(result["run"]["years"]["2025"], {"01-01": 20, "01-02": 1220.5})
        self.assertEqual(result["all"]["years"]["2025"]["01-02"], 1920.5)
        self.assertAlmostEqual(result["run"]["projection"], 1220.5 * 365 / 3)

    def test_leap_day_preserves_calendar_alignment_and_projection(self) -> None:
        rows = [{"date": day, "type": "running", "distance_meters": 100}
                for day in ("2023-03-01", "2024-02-29", "2024-03-01")]
        runs = analytics.build_cumulative(rows, date(2024, 3, 1))["run"]
        self.assertEqual(runs["years"]["2023"]["03-01"], 100)
        self.assertEqual(runs["years"]["2024"], {"02-29": 100, "03-01": 200})
        self.assertEqual(runs["projection"], 1200)
        self.assertIsNone(analytics.build_cumulative(rows, date(2024, 12, 31))["run"]["projection"])

    def test_missing_and_invalid_distances_do_not_invent_a_forecast(self) -> None:
        rows = [{"date": "2024-01-01", "distance_meters": m, "type": "running"}
                for m in (None, True, "1", -50, 0, float("nan"), float("inf"))]
        rows.extend([{"date": "2024-02-31", "distance_meters": 500},
                     {"date": "2023-05-01", "distance_meters": 1500, "type": "cycling"}])
        payload = server._analytics_payload({"activities": rows}, {}, {}, view="cumulative")
        self.assertEqual(payload["cumulative"]["run"], {"years": {}, "projection": None})
        self.assertEqual(payload["cumulative"]["all"]["years"], {"2023": {"05-01": 1500}})
