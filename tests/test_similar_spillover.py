from copy import deepcopy
from datetime import date
from decimal import Decimal
from unittest import TestCase

from src.modeling import similar_spillover as spill
from src.modeling.load_patterns import DAY


class SpilloverTests(TestCase):
    def setUp(self):
        self.end = date(2026, 11, 3)
        self.days = [self.end-i*DAY for i in range(6)]
        self.options = {(d,): [Decimal(i+2)]*24 for i, d in enumerate(self.days)}
        self.options[self.days[1], self.days[2]] = [Decimal(99)]*24
        self.trial = {
            "downside": {"cold": True, "low_dates": [self.days[0]],
                         "blocks": [{"start": i*6, "below": i in (1, 2)} for i in range(4)]},
            "period_risk": {"blocks": [{"start": i*6, "alert": i in (0, 1)} for i in range(4)]},
            "variants": {k: {"predictions": {"u": row, "v": ["-1"]*24}, "anchor": [self.days[1]]}
                         for k, row in [("stable_trim", ["8"]*6+["7"]*12+["8"]*6),
                                        ("period_alert", ["10"]*24), ("cold_anchor", ["8"]*24)]}}

    def run_trial(self):
        t = deepcopy(self.trial)
        spill.extend(t, self.end, self.options)
        self.assertEqual(self.trial["variants"], {k: t["variants"][k] for k in self.trial["variants"]})
        for k in spill.VARIANTS:
            self.assertEqual(list(map(Decimal, t["variants"][k]["predictions"]["v"])), [-1]*24)
        return t["spillover"], {k: list(map(Decimal, t["variants"][k]["predictions"]["u"])) for k in spill.VARIANTS}

    def test_protect_existing_adjustment_only_outside_cooling_blocks(self):
        info, curves = self.run_trial()
        self.assertEqual(info["dates"], sorted(self.days[2:]))
        self.assertEqual(info["triggered"], [6, 12])
        self.assertEqual([b["carry"] for b in info["blocks"]], [False, True])
        for k, early, late in zip(spill.VARIANTS, [10, 10, 9, 10], [8, 10, 9, 8], strict=True):
            self.assertEqual(curves[k], [early]*6+[7]*12+[late]*6)

    def test_link_requires_both_downward_moves_and_history(self):
        self.trial["variants"]["cold_anchor"]["predictions"]["u"][6:18] = ["11"]*12
        self.assertFalse(self.run_trial()[0]["blocks"][1]["carry"])
        del self.options[self.days[4],]
        self.assertFalse(self.run_trial()[0]["blocks"][1]["robust"])
        # One influential observation must not provide all directional evidence.
        self.assertFalse(spill._linked([(0, 0), (1, 2), (2, 2), (3, 2)])["robust"])
        self.assertFalse(spill._linked([(0, 0), (1, 3), (2, 2), (3, 1)])["robust"])
        self.assertTrue(spill._linked([(0, 0), (1, 1), (2, 3), (3, 2)])["robust"])

    def test_no_cold_or_all_triggered_leaves_stable_intact(self):
        self.trial["downside"]["cold"] = False
        self.trial["downside"]["blocks"][1]["below"] = False
        for all_triggered in [False, True]:
            if all_triggered:
                self.trial["downside"]["cold"] = True
                for block in self.trial["downside"]["blocks"]:
                    block["below"] = True
            info, curves = self.run_trial()
            self.assertEqual(info["blocks"], [])
            for row in curves.values():
                self.assertEqual(row, [8]*6+[7]*12+[8]*6)

    def test_future_candidate_and_roster_mismatch_rejected(self):
        self.options[self.end+DAY,] = [Decimal(1)]*24
        with self.assertRaises(ValueError):
            self.run_trial()
        del self.options[self.end+DAY,]
        del self.trial["variants"]["period_alert"]["predictions"]["u"]
        with self.assertRaises(ValueError):
            self.run_trial()
