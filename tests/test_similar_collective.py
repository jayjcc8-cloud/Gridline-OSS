from decimal import Decimal
from unittest import TestCase

from src.modeling import similar_marginal as model


def curve(v, w=0):
    return [str(v), str(w)]+["0"]*22


def scenario(moves, n=4, omit=None, split=False):
    base = {str(i): curve(10, 10) for i in range(len(moves))}
    full = {str(i): curve(10+x, 10-x) for i, x in enumerate(moves)}
    profiles = {u: {"reason": "thermal", "band": "high" if split and int(u) >= 3 else "medium",
                    "city": str(int(u) % 2)} for u in base}
    pool = {str(i): {u: curve(9, 9) for u in base if u != omit} for i in range(n)}
    result = model._assess(base, full, model._changes(base, full), pool, profiles)
    return base, full, result["collective"]


class CollectiveTests(TestCase):
    def test_city_splits_and_hourly_reversal_survive_daily_cancellation(self):
        base, full, risk = scenario([1]*5)
        up, down = risk["rows"]
        self.assertEqual((up["cities"], up["kind"], up["net"], up["status"]), (2, "broad", "5", "adverse"))
        self.assertEqual((down["net"], down["status"]), ("-5", "supported"))
        self.assertEqual(up["patterns"], {"aligned_loss": 4})
        self.assertTrue(up["trial_half"])
        guarded = model.guarded(base, full, risk)
        self.assertEqual(guarded["1"], curve("10.5", 9))
        self.assertEqual(full["1"], curve(11, 9))
        self.assertEqual(base["1"], curve(10, 10))

    def test_most_users_voting_together_does_not_prove_broad_exposure(self):
        for changes, kind in [([4, 1, 1, 1, 1], "concentrated"), ([1]*4+[-3], "divided"),
                              ([1]*4+[-4], "divided"), ([1]*4+[-8], "divided"), ([1]*4, "small")]:
            base, full, risk = scenario(changes)
            self.assertEqual(risk["counts"], {kind: 2})
            self.assertEqual(full, model.guarded(base, full, risk))
        _, _, risk = scenario([1]*4+[-2])
        self.assertEqual(risk["counts"], {"broad": 2})

    def test_groups_do_not_pool_bands_or_zero_moves(self):
        _, _, risk = scenario([1]*5+[0], split=True)
        self.assertEqual(risk["counts"], {"small": 4})
        self.assertTrue(all("5" not in x["members"] for x in risk["rows"]))
        self.assertEqual(scenario([0]*6)[2]["rows"], [])

    def test_missing_scenario_member_or_short_history_is_unknown(self):
        for base, full, risk in (scenario([1]*5, n=3), scenario([1]*20, omit="0")):
            self.assertEqual(risk["rows"][0]["status"], "unknown")
            self.assertEqual(full, model.guarded(base, full, risk))
        self.assertEqual(risk["rows"][0]["missing_core"], ["0"])

    def test_context_of_other_groups_can_reverse_marginal_effect(self):
        base, full, risk = scenario([1]*6, split=True)
        actual = {u: curve("10.5", 10) for u in base}
        rows = model.realized(base, full, actual, collective=risk)["groups"]
        for r in rows:
            if r["hour"] == 0:
                self.assertEqual((Decimal(r["alone_mwh"]), Decimal(r["last_mwh"])), (-3, 3))
