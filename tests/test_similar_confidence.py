from copy import deepcopy
from datetime import date
from decimal import Decimal
from unittest import TestCase

from src.modeling import similar_confidence as confidence
from src.modeling.load_patterns import DAY


class ConfidenceTests(TestCase):
    def setUp(self):
        self.end = date(2026, 11, 3)
        self.days = [self.end-i*DAY for i in range(9)]
        self.audit = {"weights": {"city": 1.}, "candidates": [
            {"day": d, "score": i, "age": i+6} for i, d in reversed(list(enumerate(self.days)))]}
        self.obs = {"city": {d: [25.]*4 for d in self.days}}
        self.options = {(d,): [Decimal(100)]*24 for d in self.days}
        self.base = {"reference_dates": self.days[:2], "predictions": {"u": ["100"]*24}}
        self.trial = {"status": "trial",
                      "downside": {"cold": True, "low_dates": [self.days[2]],
                                   "blocks": [{"start": h, "target_c": 25., "minimum_c": 25.}
                                              for h in range(0, 24, 6)]},
                      "variants": {k: deepcopy(self.base) for k in ("keep_alert", "period_alert")}}

    def evaluate(self, gap=6):
        original = deepcopy(self.trial)
        result = confidence.assess(self.end+gap*DAY, self.end, self.audit, self.obs, self.options,
                                   self.base, self.trial)
        self.assertEqual(original, self.trial)
        return result

    def test_ranked_peers_and_non_cancelling_absolute_errors(self):
        for d in self.days[3:6]:
            self.options[d,][:6] = [Decimal(90), Decimal(110)]*3
        self.options[self.days[3], self.days[4]] = [Decimal(1)]*24
        result = self.evaluate()
        self.assertEqual(result["peers"], self.days[3:8])
        self.assertEqual(result["day"]["level"], "ordinary")
        self.assertEqual(result["review_starts"], [0])
        self.assertEqual(result["blocks"][0]["priority"], ["peer_gap"])
        self.assertEqual(result["blocks"][0]["peer_gap"], "0.1")
        self.trial["downside"]["cold"] = False
        self.assertEqual(self.evaluate()["peers"], self.days[2:7])

    def test_weather_in_both_directions_and_two_blocks_for_day(self):
        blocks = self.trial["downside"]["blocks"]
        blocks[0]["target_c"] = 23.
        blocks[3]["target_c"] = 26.
        result = self.evaluate()
        self.assertEqual(result["review_starts"], [0])
        self.assertEqual(result["day"]["watch"], ["outside_c"])
        blocks[3]["target_c"] = 27.
        self.assertEqual(self.evaluate()["day"]["priority"], ["outside_c"])

    def test_use_larger_model_difference_and_preserve_roster(self):
        self.trial["variants"]["period_alert"]["predictions"]["u"] = ["105"]*24
        self.assertEqual(self.evaluate()["day"]["watch"], ["model_gap"])
        self.base["predictions"]["u"] = ["90"]*24
        self.assertEqual(self.evaluate()["day"]["priority"], ["model_gap"])
        self.base["predictions"]["x"] = ["0"]*24
        with self.assertRaisesRegex(ValueError, "名单"):
            self.evaluate()

    def test_sparse_history_and_stale_load_are_not_low_risk(self):
        self.options = {k: v for k, v in self.options.items() if k[0] in self.days[:5]}
        row = self.evaluate(8)["day"]
        self.assertEqual(row["level"], "insufficient")
        self.assertTrue(row["review"])
        self.assertEqual(row["missing"], ["few_peers", "long_gap"])
        self.assertIsNone(row["peer_gap"])
        self.trial["status"] = "unavailable"
        self.assertTrue(self.evaluate()["day"]["review"])

    def test_zero_scale_and_short_curve(self):
        row = self.trial["variants"]["keep_alert"]["predictions"]["u"]
        row[:6] = ["0"]*6
        self.assertEqual(self.evaluate()["blocks"][0]["missing"], ["zero_load"])
        row.pop()
        with self.assertRaisesRegex(ValueError, "24"):
            self.evaluate()

    def test_reject_late_or_duplicate_date_even_beyond_top_five(self):
        for d in (self.end+DAY, self.days[1]):
            self.audit["candidates"][0]["day"] = d
            with self.assertRaisesRegex(ValueError, "不同日期"):
                self.evaluate()
