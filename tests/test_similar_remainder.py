from copy import deepcopy
from datetime import date
from decimal import Decimal
from unittest import TestCase

from src.modeling import similar_extrapolate
from src.modeling import similar_remainder as rem
from src.modeling.load_patterns import DAY


class RemainderTests(TestCase):
    def setUp(self):
        self.end = date(2026, 7, 20)
        self.days = [self.end-i*DAY for i in range(6)]
        self.audit = {"weights": {"a": .75, "b": .25},
                      "candidates": [{"day": d, "age": i, "score": -i} for i, d in enumerate(self.days)]}
        self.obs = {"a": {d: [26]*4 for d in self.days}, "b": {d: [30]*4 for d in self.days}}
        self.options = {(d,): [Decimal(100)]*24 for d in self.days}
        self.options[(self.days[0], self.days[1])] = [Decimal(1)]*24
        self.trial = {
            "variants": {k: {"predictions": {"u": [load]*24}, "anchor": self.days[:1]}
                         for k, load in [("period_alert", "110"), ("cold_anchor", "100"), ("fixed_drop", "97")]},
            "downside": {"blocks": [{"target_c": 25}]*4},
            "extrapolation": {"blocks": [{"start": 6, "slope": .01, "passed": True, "earlier": {"passed": True},
                                          "reduction_mwh": {"fixed_drop": "18"},
                                          "limit": {"prior_mwh": "660", "proposal_mwh": "582"}}]}}

    def run_trial(self):
        trial = deepcopy(self.trial)
        rem.extend(trial, self.end, self.audit, self.obs, self.options)
        self.assertEqual(self.trial["variants"], {k: trial["variants"][k] for k in self.trial["variants"]})
        return trial, {k: list(map(Decimal, trial["variants"][k]["predictions"]["u"])) for k in rem.VARIANTS}

    def test_remaining_part_only_and_untouched_periods(self):
        trial, curves = self.run_trial()
        evidence, = trial["remainder"]["blocks"]
        self.assertEqual([s["day"] for s in evidence["samples"]], self.days[:5])
        self.assertEqual(Decimal(evidence["switch_mwh"]), 60)
        self.assertEqual(Decimal(evidence["raw_mwh"]), 600)
        self.assertAlmostEqual(float(evidence["target_mwh"]), 600*1.98/2.02)
        self.assertAlmostEqual(float(evidence["extra_mwh"]), 600-600*1.98/2.02)
        self.assertEqual(curves["unadjusted_drop"], [100]*24)
        for k in ("switch_trim", "local_trim", "remaining_drop"):
            self.assertAlmostEqual(float(curves[k][6]), 100*1.98/2.02)
            self.assertEqual(curves[k][12:], [110 if k == "local_trim" else 100]*12)

    def test_excess_switch_and_no_upward_extrapolation(self):
        self.options = {(d,): [Decimal(108)]*24 for d in self.days}
        trial, curves = self.run_trial()
        self.assertLess(Decimal(trial["remainder"]["blocks"][0]["remaining_mwh"]), 0)
        self.assertEqual(curves["remaining_drop"], [100]*24)
        self.assertTrue(100 < curves["switch_trim"][6] < 110)
        self.options = {(d,): [Decimal(120)]*24 for d in self.days}
        self.assertEqual(self.run_trial()[1]["local_trim"], [110]*24)

    def test_large_gap_capped_and_lower_bound_fixed(self):
        self.trial["downside"]["blocks"][1]["target_c"] = 16
        self.trial["extrapolation"]["blocks"][0]["slope"] = .8
        trial, curves = self.run_trial()
        self.assertEqual(Decimal(trial["remainder"]["blocks"][0]["target_mwh"]), 540)
        self.assertEqual(curves["remaining_drop"][6:12], [97]*6)
        self.assertEqual(curves["switch_trim"][6:12], [97]*6)

    def test_stable_trim_requires_both_checks_and_a_target(self):
        fit = self.trial["extrapolation"]["blocks"][0]
        for now, previous, available in [(True, True, True), (False, True, True), (True, False, True),
                                         (True, True, False)]:
            fit.update(passed=now, earlier={"passed": previous}, slope=.01 if available else None)
            trial, curves = self.run_trial()
            if now and previous and available:
                self.assertEqual(curves["stable_trim"][6:12], curves["switch_trim"][6:12])
                self.assertGreater(curves["stable_trim"][6], 97)
            else:
                self.assertEqual(curves["stable_trim"], [97]*24)
            self.assertEqual(curves["stable_trim"][:6], [97]*6)
            self.assertEqual(trial["remainder"]["blocks"][0]["stable"], now and previous and available)

    def test_previous_cut_recomputes_longer_settlement_gap(self):
        days = [self.end-i*DAY for i in range(40)]
        calendar = dict.fromkeys(days, "工")
        temp = {d: 25+4*(d.toordinal() % 2) for d in days}
        raw = {"u": {d: [temp[d]-20]*24 for d in days}}
        fit, _ = similar_extrapolate._responses(raw, calendar, temp, 0, 6*DAY, previous_end=self.end-DAY)
        temp.pop(self.end)
        shorter, _ = similar_extrapolate._responses(raw, calendar, temp, 0, 7*DAY)
        self.assertEqual(fit["earlier"], {"end": self.end-DAY, **shorter})
        self.assertEqual(shorter["pairs"], fit["pairs"]-1)
        self.assertTrue(shorter["passed"])
        self.assertNotIn("earlier", shorter)

    def test_sparse_history_missing_slope_future_and_roster(self):
        self.trial["extrapolation"]["blocks"][0]["slope"] = None
        self.assertIsNone(self.run_trial()[0]["remainder"]["blocks"][0]["target_mwh"])
        self.audit["candidates"] = self.audit["candidates"][:3]
        trial, curves = self.run_trial()
        self.assertIsNone(trial["remainder"]["blocks"][0]["raw_mwh"])
        self.assertEqual(curves["remaining_drop"], [100]*24)
        self.assertEqual(curves["local_trim"], [110]*24)
        self.audit["candidates"][0]["day"] = self.end+DAY
        with self.assertRaises(ValueError):
            self.run_trial()
        self.trial["extrapolation"]["blocks"] = []
        self.assertFalse(self.run_trial()[0]["remainder"]["blocks"])
        self.trial["variants"]["cold_anchor"]["predictions"].pop("u")
        with self.assertRaises(ValueError):
            self.run_trial()
