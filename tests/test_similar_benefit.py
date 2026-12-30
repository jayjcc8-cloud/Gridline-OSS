from copy import deepcopy
from datetime import date
from decimal import Decimal
from unittest import TestCase

from src.modeling import similar_benefit as benefit
from src.modeling import similar_days, similar_local
from src.modeling.load_patterns import DAY


class LocalBenefitTests(TestCase):
    def setUp(self):
        self.end = date(2026, 12, 9)
        self.dates = [self.end-i*DAY for i in range(9)]
        self.refs = self.dates[-2:]
        self.history = {u: {d: {"record_status": "VALID", "amounts": [Decimal(value)]*24}
                            for d in self.dates} for u, value in (("A", 2), ("B", 120))}
        self.history["A"][self.refs[1]]["amounts"] = [Decimal(0)]*24
        self.audit = {"candidates": [{"day": d, "score": i, "age": i} for i, d in enumerate(self.dates)]}

    def assess(self, excluded=()):
        valid = {u: set(h) for u, h in self.history.items()}
        choice = similar_days.predict(self.history, valid, {}, self.refs, [])
        local = similar_local.evaluate(choice, [{"day": self.refs[0], "isolated_users": ["A"]}],
                                       self.history, valid, set(excluded), dict.fromkeys(self.dates, "工"),
                                       self.end+6*DAY, self.end, self.audit)
        before = deepcopy((choice, local))
        result = benefit.evaluate(choice, local, self.audit, self.history, valid, set(excluded), self.end)
        self.assertEqual(before, (choice, local))
        return result

    def test_single_day_requires_both_incremental_comparisons(self):
        result = self.assess()
        self.assertEqual(result["single_day"], str(self.refs[0]))
        self.assertEqual(result["preference"], "single")
        self.assertTrue(result["single_vs_tilt"]["supported"])
        self.assertEqual(result["single_vs_equal"]["better_days"], 4)
        self.assertEqual(set(result["dates"]), set(map(str, self.dates[3:7])))
        self.assertEqual(set(result["account_days"]), set(map(str, self.dates[:3])))

    def test_input_clock_and_no_extra_votes_from_reusing_account_days(self):
        result = self.assess([self.dates[4]])
        self.assertEqual(result["preference"], "equal")
        self.assertEqual(result["fallback"], "insufficient_days")
        self.assertNotIn("tilt_vs_equal", result)
        self.audit["candidates"].append({"day": self.end+DAY, "score": 0, "age": 0})
        with self.assertRaisesRegex(ValueError, "截止"):
            self.assess()

    def test_sufficient_support_for_tilt_but_single_day_exceeds_limit(self):
        for row in self.history["B"].values():
            row["amounts"] = [Decimal(50)]*24
        result = self.assess()
        self.assertEqual(result["preference"], "tilt")
        self.assertFalse(result["single_within_limit"])

    def test_account_improves_but_lost_offset_blocks_move(self):
        for d in self.dates[3:7]:
            self.history["B"][d]["amounts"] = [Decimal(118)]*24
        result = self.assess()
        self.assertEqual(result["preference"], "equal")
        row = result["tilt_vs_equal"]["scenarios"][0]
        self.assertEqual(Decimal(row["own_mwh"]), Decimal("-4.8"))
        self.assertEqual(Decimal(row["portfolio_mwh"]), Decimal("4.8"))
        self.assertEqual(Decimal(row["lost_offset_mwh"]), Decimal("9.6"))

    def test_most_favourable_day_cannot_drive_the_decision(self):
        values = list(map(Decimal, ("0", ".49", ".49", "1")))
        rest = {str(i): [v] for i, v in enumerate(values)}
        r = benefit._contrast([Decimal(0)], [Decimal(1)], {"x": [Decimal(1)]}, rest)
        self.assertEqual(r["better_days"], 3)
        self.assertFalse(r["stable_without_best"])
        self.assertFalse(r["supported"])

    def test_conditional_support_does_not_override_conflicting_historical_result(self):
        for d in self.dates[3:7]:
            self.history["A"][d]["amounts"] = [Decimal(0)]*24
        result = self.assess()
        self.assertTrue(result["tilt_vs_equal"]["supported"])
        self.assertEqual(result["preference"], "equal")
        self.assertIn("冲突", result["reason"])
