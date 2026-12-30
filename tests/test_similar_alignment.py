from copy import deepcopy
from datetime import date
from decimal import Decimal
from unittest import TestCase

from src.modeling import similar_alignment as alignment
from src.modeling.load_patterns import DAY


class AlignmentTests(TestCase):
    def setUp(self):
        self.end = date(2026, 12, 8)
        self.dates = [self.end-i*7*DAY for i in (1, 2, 3)]
        self.bands = {g+str(i): g for g in ("low", "medium", "high") for i in range(6)}
        self.choice = {"predictions": {u: ["20"]*24 for u in self.bands},
                       "reference_dates": [self.end], "sample_fallbacks": {}}
        self.valid = {u: {self.end, *self.dates} for u in self.bands}
        self.history = {u: {d: {"amounts": [Decimal(19)]*24} for d in self.valid[u]} for u in self.bands}
        self.comparison = {"dates": self.dates, "users": len(self.bands), "status": "compared"}

    def evaluate(self, *frozen):
        return alignment.evaluate(self.choice, self.comparison, self.bands, self.history, self.valid,
                                  self.end, set(frozen))

    def test_equal_five_percent_and_sixteen_hours_count_after_freezing(self):
        for u in self.bands:
            for d in self.dates:
                self.history[u][d]["amounts"] = [Decimal("18.5")]*16+[Decimal(20)]*8
        saved = deepcopy(self.choice)
        report = self.evaluate("low0", "medium0", "high0", "high1")
        self.assertEqual(report["direction"], 1)
        self.assertIsNone(report["groups"]["high"]["direction"])
        low = report["groups"]["low"]["without_leaders"]
        self.assertEqual((low["users"], low["same_hours"], Decimal(low["gap_mwh"])), (5, 16, 120))
        self.assertEqual(self.choice, saved)
        self.assertNotIn("predictions", report)
        for u in self.bands:
            for d in self.dates:
                self.history[u][d]["amounts"] = [Decimal(18)]*15+[Decimal(20)]*9
        self.assertEqual(self.evaluate()["direction"], 0)

    def test_aggregate_before_median_and_recheck_leader_dominance(self):
        for u in self.bands:
            if self.bands[u] == "low":
                for i, d in enumerate(self.dates):
                    self.history[u][d]["amounts"] = [Decimal(24 if int(u[-1]) % 3 == i else 18)]*24
            if self.bands[u] == "medium":
                for d in self.dates:
                    self.history[u][d]["amounts"] = [Decimal(8 if u == "medium0" else 20)]*24
        report = self.evaluate("medium0")
        self.assertEqual(report["groups"]["low"]["direction"], 0)
        self.assertEqual(report["groups"]["medium"]["all"]["direction"], 1)
        self.assertEqual(report["groups"]["medium"]["direction"], 0)
        self.assertEqual(report["before_direction"], 1)
        self.assertEqual(report["after_direction"], 0)
        self.assertEqual(report["direction"], 0)
        self.assertEqual(self.evaluate()["direction"], 1)

    def test_same_consensus_with_different_groups_is_not_confirmed(self):
        for d in self.dates:
            self.history["low0"][d]["amounts"] = [Decimal(25)]*24
            for i in range(6):
                self.history["high"+str(i)][d]["amounts"] = [Decimal(8 if i == 0 else 20)]*24
        report = self.evaluate("low0", "high0")
        self.assertEqual(report["before_direction"], 1)
        self.assertEqual(report["after_direction"], 1)
        self.assertEqual(report["direction"], 0)

    def test_edited_fallback_or_unclassified_users_cannot_vote(self):
        self.history["low0"][self.end]["sample_changes"] = [1]
        self.history["low1"][self.dates[0]]["source_record_status"] = "PARTIAL"
        self.choice["sample_fallbacks"]["medium0"] = [self.end]
        self.bands["medium1"] = "insufficient"
        self.comparison["users"] -= 3
        report = self.evaluate()
        self.assertEqual(report["status"], "insufficient_groups")
        self.assertEqual(report["portfolio"]["all"]["users"], 15)
        self.assertIsNone(report["direction"])
        self.comparison["users"] += 1
        with self.assertRaisesRegex(ValueError, "覆盖"):
            self.evaluate()

    def test_unavailable_or_invalid_week_is_never_a_safe_vote(self):
        self.comparison["status"] = "insufficient_weeks"
        self.assertIsNone(self.evaluate()["direction"])
        self.comparison["status"] = "compared"
        self.history["low0"][self.dates[0]]["amounts"].pop()
        with self.assertRaisesRegex(ValueError, "24"):
            self.evaluate()
        self.dates[0] = self.end+7*DAY
        with self.assertRaisesRegex(ValueError, "自然周"):
            self.evaluate()

    def test_low_and_high_signals_do_not_cancel_into_a_safe_aggregate(self):
        for u in self.bands:
            for d in self.dates:
                self.history[u][d]["amounts"] = [Decimal(18 if self.bands[u] == "low" else 21)]*24
        report = self.evaluate()
        self.assertEqual(report["portfolio"]["direction"], 0)
        self.assertEqual(report["direction"], -1)
