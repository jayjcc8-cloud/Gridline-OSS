from copy import deepcopy
from datetime import date
from decimal import Decimal
from unittest import TestCase

from src.modeling import similar_runner_support as support
from src.modeling import similar_stability as stability
from src.modeling.load_patterns import DAY


class RunnerSupportTests(TestCase):
    def setUp(self):
        self.end = date(2026, 12, 9)
        first, second, a, b, c = [self.end-7*i*DAY for i in range(5)]
        self.peers = [a, b, c]
        self.ranked = [first, second, first-DAY, second-DAY, a, a-DAY, b, c]
        self.audit = {"weather_used": True, "candidates": [
            {"day": d, "score": i, "age": (self.end-d).days} for i, d in enumerate(self.ranked)]}
        self.choice = {"reference_dates": [first], "predictions": {u: ["10"]*24 for u in "ab"},
                       "sample_fallbacks": {}}
        self.valid = {u: set(self.ranked) for u in "ab"}
        self.history = {u: {d: {"amounts": [Decimal(12)]*24} for d in self.ranked} for u in "ab"}
        for u in "ab":
            self.history[u][first]["amounts"] = [Decimal(10)]*24
            self.history[u][second]["amounts"] = [Decimal(18)]*24

    def run_check(self, leaders=("a",)):
        trial = stability.runner_up(self.audit, self.choice, self.history, self.valid, self.end, curves=True)
        return support.evaluate(self.audit, self.choice, trial, self.history, self.valid, self.end, leaders)

    def test_disjoint_weeks_and_signed_hourly_improvement(self):
        self.audit["candidates"].reverse()
        before = deepcopy(self.choice)
        # Full trial moves 20 -> 22. A peer total of 21 is a tie, not a vote.
        for d in self.peers:
            self.history["a"][d]["amounts"][0] = Decimal(9)
        report = self.run_check()
        self.assertEqual(report["dates"], self.peers)
        self.assertEqual(report["supported_hours"], list(range(1, 24)))
        self.assertEqual(report["robust_hours"], list(range(1, 24)))
        self.assertEqual(Decimal(report["absolute_change_mwh"]), 48)
        self.assertEqual(Decimal(report["unsupported_change_mwh"]), 2)
        self.assertEqual(before, self.choice)
        self.assertNotIn("predictions", report)
        self.audit["weather_used"] = False
        # With no weather the backup is the previous day in the first week.
        # Last Wednesday is now eligible as a peer, once only.
        self.assertEqual(self.run_check()["dates"], [self.ranked[1], *self.peers[:2]])

    def test_majorities_must_share_two_weeks_after_removing_leaders(self):
        a, b, c = self.peers
        self.history["a"][a]["amounts"][0] = Decimal(14)
        self.history["b"][a]["amounts"][0] = Decimal(9)
        self.history["a"][c]["amounts"][0] = Decimal(7)
        report = self.run_check()
        self.assertEqual(report["votes"][0], [a, b])
        self.assertEqual(report["votes_without_leaders"][0], [b, c])
        self.assertIn(0, report["supported_hours"])
        self.assertNotIn(0, report["robust_hours"])
        self.assertEqual(Decimal(report["without_robust_support_mwh"]), 2)
        self.assertFalse(self.run_check(leaders={"a", "b"})["robust_hours"])

    def test_opposite_or_cancelled_movements_are_not_support(self):
        second = self.ranked[1]
        self.history["a"][second]["amounts"][0] = Decimal(26)
        self.history["b"][second]["amounts"][:2] = [Decimal(2)]*2
        for d in self.peers:
            self.history["a"][d]["amounts"][0] = Decimal(14)
            self.history["b"][d]["amounts"][0] = Decimal(8)
        report = self.run_check()
        self.assertIn(0, report["supported_hours"])
        self.assertNotIn(0, report["robust_hours"])
        self.assertNotIn(1, report["changed_hours"])
        self.assertNotIn(1, report["supported_hours"])

    def test_skip_edited_samples_insufficient_weeks_and_future(self):
        self.history["b"][self.peers[0]]["sample_changes"] = ["edit"]
        report = self.run_check()
        self.assertEqual((report["status"], report["common"]), ("coverage", 1))
        self.assertEqual(report["supported_hours"], [])
        last = self.audit["candidates"].pop()
        self.assertEqual(self.run_check()["status"], "insufficient_weeks")
        self.audit["candidates"].append(dict(last, day=self.end+7*DAY))
        with self.assertRaisesRegex(ValueError, "截止"):
            self.run_check()

    def test_no_change_to_a_dual_selection(self):
        self.choice["reference_dates"] = self.ranked[:2]
        report = self.run_check()
        self.assertEqual(report["status"], "not_single")
        self.assertNotIn("votes", report)
