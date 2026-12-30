from datetime import date
from decimal import Decimal
from unittest import TestCase

from src.modeling import similar_grade as grade


def movement(value):
    return {"start": 0, "users": {"A": {"delta_mwh": [str(value)]*6}}}


class GradedCorrection(TestCase):
    def setUp(self):
        self.day = date(2026, 11, 7)
        self.choice = {"predictions": {"A": ["10"]*24, "B": ["5"]*24}, "sample_fallbacks": {}}
        self.block = movement(1)
        self.sensitivity = {"status": "review", "net_mwh": ["1"]*6,
                            "minus_one_mwh": [".8"]*6, "plus_one_mwh": ["1.4"]*6}
        self.block["sensitivity"] = self.sensitivity
        self.need = {"start": 0, "reason": "insufficient_days", "comparisons": [], "weather_days": 0,
                     "message": "不足"}
        self.history = {u: {self.day: {"amounts": [Decimal(v)]*24}} for u, v in [("A", 12), ("B", 5)]}
        self.seen = []

    def add_peer(self):
        self.need.update(weather_days=1, comparisons=[{"day": self.day, "thermal": 1.}])

    def run_trial(self, target="六", refit_move=1):
        def refit(day):
            self.seen.append(day)
            return [movement(refit_move)]
        trial = {"necessity": {"status": "trial", "blocks": [self.need]}, "blocks": [self.block]}
        valid = {u: set(y) for u, y in self.history.items()}
        result = grade.evaluate(trial, self.choice, target, self.history, valid, refit)
        self.assertEqual(result["action"], "manual_review")
        return result["blocks"][0]

    def test_no_peer_is_limited_to_sparse_types(self):
        for kind in ("一", "六", "日"):
            r = self.run_trial(kind)
            self.assertEqual(r["action"], "limited_trial")
            self.assertEqual(Decimal(r["scale"]), Decimal(".25"))
        for kind in ("工", "法1"):
            self.assertEqual(self.run_trial(kind)["action"], "keep_original")
        self.assertFalse(self.seen)

    def test_minimum_weather_support_limits_the_entire_block(self):
        self.sensitivity["minus_one_mwh"][3] = ".12689"
        self.assertEqual(self.run_trial()["trial_net_mwh"], ["0.1268"]*6)
        self.assertEqual(self.sensitivity["net_mwh"], ["1"]*6)
        self.sensitivity.update(net_mwh=["-2"]*6, minus_one_mwh=["-1"]*6, plus_one_mwh=["-.2"]*6)
        self.assertEqual(list(map(Decimal, self.run_trial()["trial_net_mwh"])), [Decimal("-.2")]*6)

    def test_agreeing_scarce_peer_requires_both_paths(self):
        self.add_peer()
        r = self.run_trial()
        self.assertEqual(Decimal(r["scale"]), Decimal(".5"))
        self.assertEqual(self.seen, [self.day])
        self.assertEqual(Decimal(self.run_trial(refit_move=-1)["scale"]), Decimal(".25"))
        self.history["A"][self.day]["amounts"] = [Decimal(9)]*24
        self.assertEqual(self.run_trial()["action"], "keep_original")

    def test_offset_risk_cannot_promote_to_half(self):
        self.add_peer()
        self.history["A"][self.day]["amounts"] = [Decimal(9)]*24
        self.history["B"][self.day]["amounts"] = [Decimal(8)]*24
        r = self.run_trial()
        self.assertTrue(r["sparse_check"]["offset_risk"])
        self.assertEqual(Decimal(r["scale"]), Decimal(".25"))

    def test_incomplete_direct_or_peer_coverage_does_not_count_as_no_peer(self):
        self.choice["sample_fallbacks"]["B"] = [self.day]
        self.assertEqual(self.run_trial()["action"], "keep_original")
        self.choice["sample_fallbacks"].clear()
        self.need["weather_days"] = 1
        self.assertEqual(self.run_trial()["action"], "keep_original")
        self.assertFalse(self.seen)

    def test_lost_peer_is_not_zero_evidence(self):
        self.add_peer()
        self.history["A"][self.day]["sample_changes"] = [1]
        self.assertEqual(self.run_trial()["action"], "keep_original")
        self.assertFalse(self.seen)

    def test_no_bypass_of_prior_checks(self):
        for reason in ("mixed", "adverse", "concentrated", "insufficient_coverage", "unchanged", "unstable"):
            self.need["reason"] = reason
            self.assertEqual(self.run_trial()["action"], "keep_original")
        self.need["reason"] = "supported"
        self.assertEqual(self.run_trial()["action"], "full_review")
        self.sensitivity["status"] = "hold"
        self.assertEqual(self.run_trial()["action"], "keep_original")
        self.need["start"] = 6
        with self.assertRaisesRegex(ValueError, "时段不一致"):
            self.run_trial()
