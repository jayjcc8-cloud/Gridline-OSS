from datetime import date
from decimal import Decimal
from unittest import TestCase

from src.modeling import similar_need as model
from src.modeling.load_patterns import DAY
from src.modeling.similar_days import temperature_index


def block(move):
    return {"start": 0, "sensitivity": {"status": "review"},
            "users": {"A": {"delta_mwh": [str(move)]*6}}}


class CorrectionNeed(TestCase):
    def setUp(self):
        self.day = date(2026, 12, 15)
        self.end = self.day-5*DAY
        self.days = [self.end-i*DAY for i in (0, 1, 7, 8, 14, 15, 21, 22, 28, 29, -1)]
        self.choice = {"predictions": {"A": ["10"]*24, "B": ["5"]*24}, "sample_fallbacks": {},
                       "reference_dates": [self.days[4]]}
        self.history = {u: {d: {"amounts": [Decimal(v)]*24} for d in self.days}
                        for u, v in [("A", 12), ("B", 5)]}
        self.audit = {"candidates": [{"day": d, "score": 1, "age": (self.day-d).days} for d in self.days],
                      "weights": {"C": 1.}, "lag": False}
        self.observed = {"C": {d: [22]*4 for d in self.days}}
        self.issued = {"C": {self.day: {"blocks": [22]*4}}}
        self.quarantine = set()
        self.result = {"status": "trial", "blocks": [block(1)]}
        self.seen = []

    def evaluate(self, move=1):
        def refit(d):
            self.seen.append(d)
            return [block(move)]
        result = model.evaluate(self.result, self.choice, self.history,
                                {u: set(y) for u, y in self.history.items()}, self.quarantine, self.audit,
                                self.observed, self.issued, temperature_index, self.day, self.end, refit)
        return result["blocks"][0]

    def test_omits_reference_level_evidence_edits_quarantine_and_future(self):
        self.result["blocks"][0]["users"]["A"]["days"] = [self.days[5]]
        self.quarantine.add(self.days[6])
        self.history["A"][self.days[7]]["sample_changes"] = [1]
        self.history["A"][self.days[8]]["source_record_status"] = "PARTIAL"
        r = self.evaluate()
        self.assertEqual(sorted(self.seen), sorted(self.days[:4]))
        self.assertEqual((r["reason"], r["action"], r["better"]), ("supported", "review", 4))
        self.assertEqual(Decimal(r["comparisons"][0]["fixed_mwh"]), -6)

    def test_forecast_error_can_be_offset_by_other_accounts(self):
        for row in self.history["B"].values():
            row["amounts"] = [Decimal(2)]*24
        r = self.evaluate()
        self.assertEqual((r["reason"], r["action"]), ("adverse", "keep_original"))
        self.assertEqual(Decimal(r["comparisons"][0]["fixed_user_mwh"]), -6)
        self.assertEqual(Decimal(r["comparisons"][0]["fixed_mwh"]), 6)

    def test_refit_must_support_fixed_proposal(self):
        r = self.evaluate(-1)
        self.assertEqual((r["reason"], r["better"], r["worse"]), ("mixed", 0, 0))
        self.assertEqual(r["action"], "keep_original")

    def test_leave_week_out_catches_one_week_dominating(self):
        series = [-20, -20, -1, -1, -1, -1, 8, 8]
        r = model._verdict(self.days[:8], series, series)
        self.assertEqual(r["better"], 6)
        self.assertEqual(r["reason"], "concentrated")

    def test_temperature_support_precedes_losses(self):
        for d in self.days[3:]:
            self.observed["C"][d][0] = 26
        r = self.evaluate()
        self.assertEqual(r["reason"], "insufficient_days")
        self.assertEqual(len(r["comparisons"]), 3)
        self.assertFalse(self.seen)

    def test_fallback_user_is_not_counted_as_common(self):
        self.choice["sample_fallbacks"]["B"] = [self.end]
        self.assertEqual(self.evaluate()["reason"], "insufficient_coverage")
        self.assertFalse(self.seen)

    def test_one_material_user_missing_stops_comparison(self):
        for i in range(18):
            u = str(i)
            self.choice["predictions"][u] = ["1"]*24
            self.history[u] = self.history["B"]
        self.history["A"][self.end]["sample_changes"] = [1]
        r = self.evaluate()
        self.assertEqual(r["reason"], "insufficient_coverage")
        self.assertLess(Decimal(r["forecast_share"]), Decimal(".95"))
        self.assertFalse(self.seen)

    def test_instability_and_no_movement_do_not_trigger_refits(self):
        for status, expected in [("hold", "unstable"), ("unchanged", "unchanged")]:
            self.result["blocks"][0]["sensitivity"]["status"] = status
            self.assertEqual(self.evaluate()["reason"], expected)
        self.assertFalse(self.seen)

    def test_portfolio_gain_can_hide_user_deterioration(self):
        for row in self.history["A"].values():
            row["amounts"] = [Decimal(9)]*24
        for row in self.history["B"].values():
            row["amounts"] = [Decimal(8)]*24
        r = self.evaluate()
        self.assertEqual(r["action"], "review")
        self.assertTrue(r["offset_risk"])
        self.assertLess(Decimal(r["totals"]["fixed_mwh"]), 0)
        self.assertGreater(Decimal(r["totals"]["fixed_user_mwh"]), 0)
        self.assertIn("抵消", r["message"])

    def test_same_week_agreement_is_not_independent_support(self):
        days = [date(2026, 11, i) for i in range(3, 7)]
        r = model._verdict(days, [-1]*4, [-1]*4)
        self.assertEqual((r["before_week_check"], r["reason"]), ("supported", "concentrated"))
