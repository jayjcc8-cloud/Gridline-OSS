import json
from copy import deepcopy
from datetime import date
from decimal import Decimal, localcontext
from unittest import TestCase

from src.modeling import similar_period, similar_profile
from src.modeling.load_patterns import DAY


class PeriodRiskTests(TestCase):
    def setUp(self):
        self.end = date(2026, 10, 31)
        self.dates = [self.end-i*DAY for i in range(9)]
        self.users = ["customer1", "customer2", "customer3"]
        self.audit = {"candidates": [{"day": d, "score": i, "age": i+6}
                                     for i, d in enumerate(reversed(self.dates))]}
        self.base = {"reference_dates": [self.dates[8]], "sample_fallbacks": {self.users[0]: [self.dates[7]]},
                     "predictions": {u: ["98"]*24 for u in self.users}}
        self.trial = {"status": "trial", "users": {},
                      "variants": {"guarded": {"status": "changed", "anchor": self.base["reference_dates"],
                                               "changes": {"thermal": {"dates": [self.dates[6]]}},
                                               "predictions": {u: ["100"]*24 for u in self.users}}}}
        self.history = {u: {d: {"amounts": ["95"]*6+["105"]*6+["96"]*6+["100"]*6}
                            for d in self.dates} for u in self.users}

    def run_trial(self):
        trial = deepcopy(self.trial)
        valid = {u: set(rows) for u, rows in self.history.items()}
        similar_period.extend(trial, self.end, self.audit, self.history, valid, self.base)
        self.assertNotIn("customer", json.dumps(similar_profile.summary(trial), default=str))
        return trial["period_risk"], {k: trial["variants"][k]["predictions"] for k in similar_period.VARIANTS}

    def test_boundary_signs_and_baseline_immutability(self):
        saved = deepcopy((self.history, self.base, self.trial))
        info, forecasts = self.run_trial()
        self.assertEqual(saved, (self.history, self.base, self.trial))
        self.assertEqual(info["ranked"], self.dates[5:2:-1])
        self.assertEqual(info["recent"], self.dates[:3])
        self.assertEqual([r["alert"] for r in info["blocks"]], [True, True, False, False])
        self.assertEqual([r["revert"] for r in info["blocks"]], [True, False, True, False])
        for u in self.users:
            self.assertEqual(list(map(Decimal, forecasts["period_alert"][u])),
                             [Decimal("97.5")]*6+[Decimal("102.5")]*6+[Decimal(100)]*12)
            self.assertEqual(forecasts["period_revert"][u], (["98"]*6+["100"]*6)*2)
        with localcontext() as ctx:
            ctx.prec = 5
            self.assertEqual(self.run_trial(), (info, forecasts))

    def test_disagreement_and_large_user_do_not_move_portfolio(self):
        for u in self.users:
            for d in self.dates[:3]:
                self.history[u][d]["amounts"][:6] = ["110"]*6
            for d in self.dates:
                self.history[u][d]["amounts"][6:12] = ["120" if u == self.users[0] else "100"]*6
        info, forecasts = self.run_trial()
        self.assertFalse(info["blocks"][0]["large_gap"])
        self.assertTrue(info["blocks"][1]["single_user_veto"])
        self.assertEqual(forecasts["period_alert"], self.trial["variants"]["guarded"]["predictions"])

    def test_short_panel_and_non_raw_history_do_not_change_g(self):
        self.history[self.users[0]][self.dates[1]]["sample_changes"] = True
        info, forecasts = self.run_trial()
        self.assertEqual(info["status"], "insufficient_coverage")
        self.assertTrue(all(p == self.trial["variants"]["guarded"]["predictions"] for p in forecasts.values()))
        self.audit["candidates"] = self.audit["candidates"][:5]
        self.assertEqual(self.run_trial()[0]["status"], "insufficient_dates")

    def test_no_class_change_and_no_lookahead(self):
        self.base["predictions"] = deepcopy(self.trial["variants"]["guarded"]["predictions"])
        expected = self.run_trial()
        self.assertTrue(expected[0]["blocks"][0]["alert"])
        self.assertFalse(any(r["revert"] for r in expected[0]["blocks"]))
        for u in self.users:
            self.history[u][self.end+DAY] = None
        self.assertEqual(self.run_trial(), expected)
        self.audit["candidates"][3]["day"] = self.end+DAY
        with self.assertRaises(ValueError):
            self.run_trial()

    def test_no_division_on_zero_block_and_noncore_unchanged(self):
        for values in self.trial["variants"]["guarded"]["predictions"].values():
            values[:6] = ["0"]*6
        info, forecasts = self.run_trial()
        self.assertFalse(info["blocks"][0]["revert"])
        self.assertFalse(info["blocks"][0]["blend"])
        self.assertFalse(info["blocks"][0]["alert"])
        self.assertEqual(forecasts["period_blend"][self.users[0]][:6], ["0"]*6)

    def test_coverage_boundary_and_excluded_accounts(self):
        for i in range(17):
            user = f"extra{i}"
            self.history[user] = deepcopy(self.history[self.users[1]])
            self.trial["variants"]["guarded"]["predictions"][user] = ["100"]*24
            self.base["predictions"][user] = ["98"]*24
        self.history[self.users[0]].pop(self.dates[0])
        info, forecasts = self.run_trial()
        self.assertEqual(info["core_users"], 19)
        self.assertEqual(info["status"], "checked")
        self.assertTrue(info["blocks"][0]["alert"])
        self.assertEqual(forecasts["period_alert"][self.users[0]], ["100"]*24)
        self.trial["variants"]["guarded"]["predictions"][self.users[0]] = ["101"]*24
        self.assertEqual(self.run_trial()[0]["status"], "insufficient_coverage")

    def test_lagged_checks_ignore_future_missing_and_expired_outcomes(self):
        day = self.end+6*DAY
        gains = dict(zip(self.dates[:4], [7, 2, 1, -2], strict=True))
        expected = similar_period.history_check(day, self.end, gains)
        self.assertTrue(expected["supported"])
        gains.update({day: None, self.end+DAY: None, self.end-56*DAY: None})
        self.assertEqual(similar_period.history_check(day, self.end, gains), expected)
        gains[self.dates[3]] = -3
        self.assertFalse(similar_period.history_check(day, self.end, gains)["supported"])
        gains[self.dates[3]] = 2
        gains.pop(self.dates[0])
        self.assertFalse(similar_period.history_check(day, self.end, gains)["supported"])
        with self.assertRaises(ValueError):
            similar_period.history_check(day, day, gains)
