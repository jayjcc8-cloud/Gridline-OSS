import json
from copy import deepcopy
from decimal import Decimal, localcontext
from unittest import TestCase

from src.modeling import portfolio_guard
from src.modeling import similar_amplitude as sa
from src.modeling import similar_offsets as so


def block(values):
    return [[Decimal(v)]*6 for v in values]


def propose(base, guarded, labels, pool):
    with localcontext() as ctx:
        ctx.prec = 90
        guard = portfolio_guard.coverage(pool, base)
        guard["core_users"] = len(guard["core"])
    return so.proposals(base, guarded, labels, pool, guard, amplitude=True)


class AmplitudeTests(TestCase):
    def test_exact_weights_and_frozen_replay(self):
        base, guarded = {"acct": ["10"]*24}, {"acct": ["14"]*24}
        labels = {"acct": "thermal"}
        pool = {str(i): {"acct": [str(11+h//6) for h in range(24)]} for i in range(4)}
        original = deepcopy((base, guarded, labels, pool))
        forecasts, audit = propose(base, guarded, labels, pool)
        self.assertEqual(original, (base, guarded, labels, pool))
        self.assertNotIn("acct", json.dumps(audit))
        info = audit["amplitude"]
        self.assertEqual(info["status"], "changed")
        for method in sa.VARIANTS:
            self.assertEqual([v[method]["weights"]["thermal"] for v in info["blocks"]], [.25, .5, .75, 1])
            self.assertEqual(list(map(Decimal, forecasts[method]["acct"])), list(map(Decimal, pool["0"]["acct"])))
        with localcontext() as ctx:
            ctx.prec = 6
            self.assertEqual(propose(base, guarded, labels, pool), (forecasts, audit))

    def test_group_optimum_destroys_offset_but_joint_preserves_it(self):
        own = {"regular": block([0]*4), "thermal": block([4]*4)}
        moves = {"regular": [Decimal(4)]*6, "thermal": [Decimal(-4)]*6}
        # A third, unchanged class offsets the other classes' original errors.
        results = sa._block(own, block([0]*4), moves)
        self.assertEqual(results["group_scale"]["weights"], {"regular": 0, "thermal": 1})
        self.assertLess(Decimal(results["group_scale"]["gain_mwh"]), 0)
        for method in ("portfolio_scale", "robust_scale"):
            self.assertEqual(results[method]["weights"], {"regular": 1, "thermal": 1})

    def test_portfolio_may_not_sacrifice_class_and_ties_prefer_g(self):
        for own, delta in (([-4]*4, 4), ([0]*4, 0)):
            result = sa._block({"regular": block(own)}, block([0]*4), {"regular": [Decimal(delta)]*6})
            for method in sa.VARIANTS:
                self.assertEqual(result[method]["weights"]["regular"], 1)
        self.assertFalse(sa._robust([10, 1, 1, -2]))
        self.assertFalse(sa._robust([10, 1, 0, 0]))
        self.assertTrue(sa._robust([10, 1, 1, -1]))

    def test_daily_recheck_restores_g_only_for_robust_variant(self):
        # G improves on 3/4 days, including the day supporting the original first block.
        # Suppressing that block improves 3/4 scenarios but breaks G's daily quorum.
        base, guarded = {"a": ["10"]*24}, {"a": ["14"]*12+["10"]*12}
        pool = {str(i): {"a": [str(a)]*6+[str(b)]*6+["10"]*12}
                for i, (a, b) in enumerate(((10, 15), (10, 15), (10, 10), (14, 11)))}
        # Two middle-period gains must outweigh the first-period penalty on those two days.
        for i in ("0", "1"):
            pool[i]["a"][:6] = ["10.5"]*6
        forecasts, audit = propose(base, guarded, {"a": "regular"}, pool)
        self.assertEqual(audit["amplitude"]["status"], "daily_fallback")
        self.assertEqual(forecasts["robust_scale"], guarded)
        self.assertNotEqual(forecasts["portfolio_scale"], guarded)

    def test_unmodified_and_missing_scenarios(self):
        base = {"a": ["0"]*24}
        results, audit = propose(base, base, {"a": "high"}, {})
        self.assertEqual(audit["amplitude"]["status"], "no_adjustments")
        self.assertTrue(all(p == base for p in results.values()))
        with self.assertRaises(ValueError):
            propose(base, {"a": ["1"]*24}, {"a": "regular"}, {})
