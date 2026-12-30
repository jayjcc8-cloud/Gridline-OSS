from datetime import date
from decimal import Decimal
from itertools import permutations
from unittest import TestCase

from src.modeling import similar_weather_grid as grid


class WeatherGridTests(TestCase):
    def setUp(self):
        self.a, self.b = date(2026, 11, 19), date(2026, 11, 20)
        self.rows = [{"day": day, "age": 8-i, "previous": None, "age_penalty": 0., "score": 0.}
                     for i, day in enumerate((self.a, self.b))]
        self.audit = {"weather_used": True, "candidates": self.rows, "weights": {"A": 1.}}
        self.history = {"A": {self.a: [20]*4, self.b: [21]*4}}
        self.target = {"A": [20]*4}
        self.base = {"reference_dates": [self.a], "predictions": {"x": ["1"]*24}}

    def test_grid_preserves_source_and_counts_equal_weight_order_as_one_choice(self):
        select = grid.selector(self.audit, self.history)
        self.assertEqual(select({"A": [20.5]*4}), (self.b, self.a))
        self.assertEqual(select({"A": [20.3]*4}), (self.b, self.a))
        report = grid.evaluate(self.target, select, lambda k: {"x": ["2"]*24}, self.base)
        self.assertEqual(sum(x["count"] for x in report["options"]), 81)
        for option in report["options"]:
            self.assertEqual(select({"A": [x+20 for x in option["example_c"]]}), option["dates"])
        self.assertNotIn("predictions", report)
        self.assertEqual(self.target, {"A": [20]*4})
        self.assertEqual(self.base["predictions"], {"x": ["1"]*24})
        with self.assertRaisesRegex(ValueError, "城市"):
            select({"B": [1]*4})
        with self.assertRaisesRegex(ValueError, "复现"):
            grid.evaluate(self.target, select, None, dict(self.base, reference_dates=[self.b]))

    def test_one_change_of_membership_even_at_equal_count_blocks_both_trials(self):
        def select(t):
            return (self.b,) if t["A"] != [20]*4 else (self.a,)
        report = grid.evaluate(self.target, select, lambda k: {"y": [1]*24}, self.base)
        self.assertEqual(report["coverage_changes"], 80)
        self.assertEqual((report["mode"], report["medoid"]), ((self.a,), (self.a,)))
        self.assertEqual(report["status"], "coverage")
        self.assertEqual(report["exposure"], {"status": "coverage"})
        self.assertNotIn("intervention", report)
        self.assertEqual(grid.preview(None, {"weather_used": False}, {}, {}, {}, None)["status"], "unavailable")

    def test_medoid_requires_both_improvements_and_unique_mode_respects_ties(self):
        base = dict(self.base, predictions={"x": [3]*24, "y": [1]*24})
        def select(t):
            return (self.b,) if t["A"][0] != 20 else (self.a,)
        same_total = grid.evaluate(self.target, select, lambda k: {"y": [3]*24, "x": [1]*24}, base)
        self.assertEqual(same_total["mode"], (self.b,))
        self.assertEqual(same_total["medoid"], (self.a,))
        self.assertEqual(same_total["exposure"]["status"], "offsetting")
        self.assertEqual(Decimal(same_total["exposure"]["gross_sum_mwh"]), 54*24*4)
        self.assertEqual(Decimal(same_total["exposure"]["max_mwh"]), 0)
        improved = grid.evaluate(self.target, select, lambda k: {"y": [3]*24, "x": [2]*24}, base)
        self.assertEqual(improved["medoid"], (self.b,))
        self.assertEqual(Decimal(improved["options"][0]["portfolio_sum_mwh"]), 27*24)
        self.assertEqual(Decimal(improved["options"][0]["gross_sum_mwh"]), 27*24*3)
        trial = improved["intervention"]
        self.assertTrue(trial["agreement"])
        self.assertFalse(trial["block_support"])
        self.assertFalse(trial["joint_support"])
        self.assertEqual([Decimal(x["portfolio_saved_mwh"]) for x in trial["held"]], [-648, 216, 216, 216])
        def three(t):
            return ((self.a,), (self.b,), (self.b, self.a))[t["A"][0]-20]
        tied = grid.evaluate(self.target, three, lambda k: base["predictions"], base)
        self.assertEqual(tied["mode"], (self.a,))
        self.assertEqual(tied["exposure"]["status"], "unchanged")

    def test_exposure_and_held_slices_use_frequencies_and_signed_peak(self):
        def select(t):
            return (self.a,) if t == self.target else (self.b,)
        def predict(k):
            return {"x": [1]*7+[-2, 3]+[1]*15}
        report = grid.evaluate(self.target, select, predict, self.base)
        self.assertEqual(report["exposure"], {"status": "portfolio", "base_abs_mwh": "24",
                         "portfolio_sum_mwh": "400", "gross_sum_mwh": "400", "max_mwh": "5"})
        alternative, = [o for o in report["options"] if o["dates"] == (self.b,)]
        self.assertEqual((alternative["peak_hour"], alternative["peak_change_mwh"]), (7, "-3"))
        self.assertEqual(alternative["from_original_mwh"], "5")
        self.assertTrue(report["intervention"]["joint_support"])
        self.assertEqual(report["intervention"]["held"], [
            {"start": h, "portfolio_saved_mwh": "125", "gross_saved_mwh": "125"} for h in range(0, 24, 6)])

    def test_zero_scale_and_invalid_curves_are_not_low_risk(self):
        def select(t):
            return (self.a,) if t == self.target else (self.b,)
        base = dict(self.base, predictions={"x": [0]*24})
        report = grid.evaluate(self.target, select, lambda k: {"x": [1]*24}, base)
        self.assertEqual(report["status"], "zero_base")
        self.assertEqual((report["mode"], report["medoid"]), ((self.a,), (self.a,)))
        self.assertNotIn("intervention", report)
        for curve in ([0]*23, ["NaN"]*24, ["Infinity"]*24):
            with self.assertRaisesRegex(ValueError, "有限"):
                grid.evaluate(self.target, select, lambda k, y=curve: {"x": y}, base)

    def test_paths_account_for_joint_effects_in_all_orders(self):
        def select(t):
            return tuple(i for i, x in enumerate(t["A"]) if x == 21)
        paths = grid.diagnostic_paths(self.target, {"A": [21]*4}, select)
        self.assertEqual(paths[0], ())
        self.assertEqual(paths[-1], (0, 1, 2, 3))
        loss = {k: 10+int(2 in k)-6*int(0 in k and 3 in k) for k in paths}
        sums = grid.contributions(paths, loss)
        self.assertEqual(sums, [72, 0, -24, 72])
        brute = [0]*4
        for order in permutations(range(4)):
            subset = 0
            for j in order:
                nxt = subset | (1 << j)
                brute[j] += loss[paths[subset]]-loss[paths[nxt]]
                subset = nxt
        self.assertEqual(brute, sums)
        with self.assertRaisesRegex(ValueError, "16"):
            grid.contributions(paths[:-1], loss)
        with self.assertRaisesRegex(ValueError, "城市"):
            grid.diagnostic_paths(self.target, {"B": [21]*4}, select)

    def test_shared_missing_actual_bounds_match_exhaustive_signed_and_zero_readings(self):
        paths = [i % 4 for i in range(16)]
        preds = {k: {"x": [k]+[0]*23, "y": [n]+[0]*23} for k, n in enumerate((-3, 3, 0, 2))}
        actual = {"x": [0]*24}
        bounded = grid.attribute(paths, preds, actual, {"y": "未到件"})
        self.assertEqual(bounded["status"], "bounded")
        trials = [grid.attribute(paths, preds, {**actual, "y": [n]+[0]*23}, {}) for n in range(-10, 11)]
        for i, block in enumerate(bounded["blocks"]):
            for key in ("portfolio_sum_mwh", "gross_sum_mwh"):
                values = [t["blocks"][i][key][0] for t in trials]
                self.assertEqual((min(values), max(values)), block[key])
        del preds[2]["x"]
        self.assertEqual(grid.attribute(paths, preds, actual, {"y": "未到件"}), {"status": "coverage", "lost_users": 1})
        with self.assertRaisesRegex(ValueError, "不重复"):
            grid.attribute(paths, preds, actual, {"x": "未到件"})
