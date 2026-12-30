from copy import deepcopy
from datetime import date
from decimal import Decimal
from unittest import TestCase

from src.modeling import similar_extrapolate as sx
from src.modeling.load_patterns import DAY


class CoolingTests(TestCase):
    def setUp(self):
        self.day = date(2026, 8, 1)
        self.end = self.day-6*DAY
        self.calendar = {self.end-i*DAY: "工" for i in range(51)}
        self.obs = {"city": {d: [25+4*(d.toordinal() % 2)]*4 for d in self.calendar}}
        self.hist = {"ac": {d: {"amounts": [Decimal(t[0]-20)]*24} for d, t in self.obs["city"].items()},
                     "flat": {d: {"amounts": [Decimal(5)]*24} for d in self.calendar}}
        self.trial = {"downside": {"cold": True, "blocks": [
            {"start": i*6, "below": i % 2 == 0, "minimum_c": 29, "target_c": 22} for i in range(4)]},
            "variants": {"period_alert": {"anchor": [], "predictions": {u: ["20"]*24 for u in self.hist}},
                         "low_day": {"anchor": [], "predictions": {u: ["-1"]+["10"]*23 for u in self.hist}}}}

    def run_trial(self):
        trial = deepcopy(self.trial)
        sx.extend(trial, self.day, self.end, {"weights": {"city": 1.}}, self.hist, self.hist, self.calendar, self.obs)
        self.assertEqual(self.trial["variants"], {k: trial["variants"][k] for k in self.trial["variants"]})
        return trial

    def test_only_cold_blocks_with_positive_load_and_capped_distance(self):
        trial = self.run_trial()
        curves = {k: v["predictions"] for k, v in trial["variants"].items()}
        self.assertEqual(curves["cold_anchor"], curves["low_day"])
        for k in ("cold_anchor", *sx.DROPS):
            self.assertEqual(curves[k]["ac"][0], "-1")
            self.assertEqual(curves[k]["ac"][6:12], ["10"]*6)
        self.assertEqual(curves["user_drop"]["flat"], curves["cold_anchor"]["flat"])
        self.assertEqual(Decimal(curves["user_drop"]["ac"][1]), 9)
        self.assertEqual(Decimal(curves["validated_drop"]["ac"][1]), Decimal("9.5"))
        first, second = trial["extrapolation"]["blocks"]
        self.assertEqual(first["distance_c"], 3)
        self.assertEqual(first["passed_users"], 1)
        self.assertEqual(Decimal(first["reduction_mwh"]["fixed_drop"]), 3)
        self.assertEqual(Decimal(second["reduction_mwh"]["validated_drop"]), 6)

    def test_limit_includes_switch_and_preserves_other_blocks(self):
        trial = self.run_trial()
        for k in sx.LOCAL:
            self.assertEqual(trial["variants"][k]["predictions"]["ac"][6:12], ["20"]*6)
        self.assertEqual(trial["variants"]["local_drop"]["predictions"]["ac"][0], "-1")
        for block in trial["extrapolation"]["blocks"]:
            limit = block["limit"]
            self.assertLess(Decimal(limit["proposal_mwh"]), 228)
            h = block["start"]
            energy = sum(Decimal(v) for row in trial["variants"]["bounded_drop"]["predictions"].values()
                         for v in row[h:h+6])
            self.assertGreaterEqual(energy, 228)
            self.assertLess(energy, Decimal("228.000001"))
        for u in self.hist:
            self.trial["variants"]["period_alert"]["predictions"][u] = ["1"]*24
        self.assertEqual(self.run_trial()["variants"]["bounded_drop"]["status"], "unchanged")
        del self.trial["variants"]["low_day"]["predictions"]["flat"]
        with self.assertRaises(ValueError):
            self.run_trial()

    def test_delayed_check_and_wrong_sign(self):
        pairs = [(self.end+i*DAY, 2, .1) for i in range(22)]
        self.assertTrue(sx.response(pairs, DAY)["passed"])
        self.assertIsNone(sx.response(pairs, 6*DAY)["gain"])
        self.assertEqual(sx.response([(d, -x, y) for d, x, y in pairs], DAY)["slope"], 0)
        self.assertIsNone(sx.response([(d, .1, y) for d, _, y in pairs], DAY)["slope"])

    def test_no_future_or_repaired_observations_and_no_missing_as_zero(self):
        original = self.run_trial()
        self.calendar[self.day] = "工"
        self.obs["city"][self.day] = [64]*4
        self.hist["ac"][self.day] = {"amounts": [Decimal(10000)]*24}
        self.assertEqual(self.run_trial(), original)
        for row in self.hist["ac"].values():
            row["sample_changes"] = ["repair"]
        trial = self.run_trial()
        self.assertEqual(trial["extrapolation"]["blocks"][0]["pairs"], 0)
        for k in ("fitted_drop", "validated_drop", "user_drop"):
            self.assertEqual(trial["variants"][k]["status"], "unchanged")

    def test_rain_only_keeps_period_anchor(self):
        self.trial["downside"].update(cold=False, wet=True)
        result = self.run_trial()
        self.assertFalse(result["extrapolation"]["blocks"])
        for k in sx.VARIANTS:
            self.assertEqual(result["variants"][k]["predictions"], self.trial["variants"]["period_alert"]["predictions"])
