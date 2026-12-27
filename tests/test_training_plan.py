import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from coach import training_plan as tp


class RaceRolloverTests(unittest.TestCase):
    today = date(2026, 12, 27)

    def race(self, offset: int) -> dict:
        return {
            "type": "race",
            "label": "City 10K",
            "date": (self.today + timedelta(days=offset)).isoformat(),
        }

    def test_old_goals_do_not_block_the_next_race(self) -> None:
        goals = [self.race(-56), self.race(90), self.race(28)]
        self.assertEqual(tp.infer_race(goals, today=self.today)["date"], goals[2]["date"])
        self.assertIsNone(tp.infer_race(goals[:1], today=self.today))

    def test_race_day_stays_active_until_tomorrow(self) -> None:
        race = tp.infer_race([self.race(0), self.race(10)], today=self.today)
        self.assertEqual(race["date"], self.today.isoformat())
        plan = {"race": race, "weeks": [{}]}
        with patch.object(tp, "load_plan", return_value=plan):
            self.assertEqual(tp.plan_state(self.today)["plan"], plan)
            state = tp.plan_state(self.today + timedelta(days=1))
        self.assertIsNone(state["plan"])
        self.assertEqual(state["previous_plan"], plan)

    def test_expired_plan_is_not_coaching_context_or_a_new_target(self) -> None:
        race = tp.infer_race([self.race(-1)], today=self.today - timedelta(days=2))
        plan = {"race": race, "weeks": [{}]}
        self.assertEqual(tp.format_for_prompt(plan, None, today=self.today), "")
        with self.assertRaises(ValueError):
            tp.build_plan({}, race, {}, today=self.today)

    def test_unnamed_distance_uses_only_the_matching_race_selection(self) -> None:
        goal = {**self.race(30), "id": "new", "label": "Spring Classic"}
        profile = {"goal": "4:30 Marathon"}
        saved = {
            "race": {"goal_id": "new", "date": goal["date"]},
            "mode": "10k",
        }
        race = tp.infer_race([goal], profile, self.today, plan=saved)
        self.assertEqual(race["distance_key"], "10k")
        self.assertIsNone(race["target_time"])
        other = {**goal, "id": "other"}
        self.assertIsNone(tp.infer_race([other], profile, self.today, plan=saved)["spec"])
        named = {**goal, "label": "Spring Marathon"}
        self.assertEqual(
            tp.infer_race([named], profile, self.today, plan=saved)["distance_key"],
            "marathon",
        )

    def test_legacy_distance_override_does_not_rewrite_the_schedule(self) -> None:
        race = tp.infer_race(
            [{**self.race(70), "label": "City Marathon"}], today=self.today
        )
        original = tp.build_plan({}, race, {}, today=self.today, mode="10k")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "plan.json"
            with patch.object(tp, "PLAN_FILE", str(path)):
                path.write_text(json.dumps(original))
                self.assertTrue(tp.load_plan()["retargeted"])
                original["race"]["name"] = "City Classic"
                path.write_text(json.dumps(original))
                plan = tp.load_plan()
                self.assertEqual(json.loads(path.read_text()), original)
        self.assertFalse(plan["retargeted"])
        self.assertEqual(plan["race"]["distance_key"], "10k")
        self.assertNotIn("marathon", tp.format_for_prompt(plan, None, today=self.today).lower())
        self.assertEqual(plan["weeks"][-1]["sessions"][-1]["label"], "City Classic")
