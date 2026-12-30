import json
from copy import deepcopy
from decimal import Decimal, localcontext
from unittest import TestCase

from src.modeling import portfolio_guard
from src.modeling import similar_offsets as so


def curve(value):
    return [str(value)]*24


def support(pool, base):
    result = portfolio_guard.coverage(pool, base)
    return {**result, "core_users": len(result["core"])}


class OffsetTests(TestCase):
    def test_two_levels_of_cancellation_and_zero_portfolio(self):
        labels = {"a": "regular", "b": "regular", "c": "thermal"}
        base = {"a": curve(14), "b": curve(9), "c": curve(7)}
        actual = {u: curve(10) for u in labels}
        result = so.decomposition(base, labels, actual)
        self.assertEqual((result["gross"], result["within"], result["between"], result["loss"]),
                         (8*24, 2*24, 6*24, 0))
        self.assertEqual(Decimal(result["by_class"]["regular"]["within"]), 2*24)
        adjusted = {**base, "a": curve(12)}
        after = so.decomposition(adjusted, labels, actual)
        self.assertEqual(after["loss"], 2*24)
        cell = so.realized(base, adjusted, labels, actual, result, after)[0]
        self.assertEqual(cell["direction"], "right")
        self.assertEqual((cell["group_mwh"], cell["last_mwh"], cell["lost"]), ("-2", "2", True))
        self.assertFalse(cell["overshoot"])

    def test_group_direction_is_distinct_from_a_majority_of_customers(self):
        base = {str(i): curve(10) for i in range(5)}
        adjusted = {u: curve(11) for u in base}
        actual = {u: curve(9) if u != "0" else curve(25) for u in base}
        trial = {"users": {u: {"class": "thermal"} for u in base},
                 "variants": {k: {"predictions": adjusted} for k in ("classified", "guarded", *so.VARIANTS)}}
        report = so.review(base, trial, actual)
        row = report["cells"]["guarded"][0]
        self.assertEqual((row["aligned"], row["wrong"], row["worse"]), (5, 4, 4))
        self.assertEqual(row["direction"], "right")
        self.assertEqual(row["kind"], "broad")
        self.assertLess(Decimal(row["group_mwh"]), 0)

    def test_wrong_sign_and_overshoot_are_different(self):
        labels = {"a": "thermal"}
        actual = {"a": curve(10)}
        base = {"a": curve(11)}
        before = so.decomposition(base, labels, actual)
        for value, direction, overshoot in ((12, "wrong", False), (8, "right", True), (9, "right", False)):
            proposal = {"a": curve(value)}
            after = so.decomposition(proposal, labels, actual)
            row = so.realized(base, proposal, labels, actual, before, after)[0]
            self.assertEqual((row["direction"], row["overshoot"]), (direction, overshoot))

    def test_lost_offset_requires_both_orders_and_two_scenarios(self):
        for errors, total, count, risk in (([-1, -1, 1, 1], 1, 2, True),
                                           ([-1, -1, -1, 1], 1, 1, False),
                                           ([1]*4, -2, 0, False)):
            sig = so._signal("broad", 1, total, [-1]*4, errors)
            self.assertEqual((sig["lost"], sig["offset_risk"]), (count, risk))
            self.assertTrue(sig["supported"])
            self.assertFalse(sig["direction_risk"])
        # A single dominant observation cannot create reliable support.
        self.assertTrue(so._signal("broad", 1, 1, [-50, -1, -1, 3], [-1]*4)["direction_risk"])
        self.assertFalse(so._signal("concentrated", 1, 1, [1]*4, [-1]*4)["direction_risk"])

    def test_one_mask_preserves_other_groups_and_never_halves_twice(self):
        labels = {f"meter{i}": "thermal" for i in range(5)}
        labels["other"] = "regular"
        base = {u: curve(10) for u in labels}
        adjusted = {u: curve(11) for u in labels}
        adjusted["other"] = curve(8)
        # The other class makes the original portfolio high in both scenarios where thermal improves.
        pool = {str(i): {u: curve(0 if u == "other" else 12 if i < 2 else 9) for u in labels}
                for i in range(4)}
        for u in labels:
            adjusted[u][1] = base[u][1]
        saved = deepcopy((base, adjusted, pool))
        forecasts, audit = so.proposals(base, adjusted, labels, pool, support(pool, base))
        self.assertEqual(saved, (base, adjusted, pool))
        self.assertNotIn("meter0", json.dumps(audit))
        self.assertEqual(set(audit["half_hours"]["joint"]), set(range(24))-{1})
        for method in so.VARIANTS:
            self.assertEqual(forecasts[method]["other"][0], "9")
            self.assertEqual(forecasts[method]["meter0"][0], "10.5")
            self.assertEqual(forecasts[method]["meter0"][1], "10")
        with self.assertRaises(ValueError):
            so.proposals(base, adjusted, labels, pool, dict(support(pool, base), dates=[]))

    def test_labels_do_not_change_vote_and_identity_fallback(self):
        base = {str(i): curve(10) for i in range(5)}
        labels = dict.fromkeys(base, "regular")
        adjusted = {u: curve(11) for u in base}
        actual = {u: curve(12) for u in list(base)[:4]}
        before = so.decomposition(base, labels, actual)
        after = so.decomposition(adjusted, labels, actual)
        row = so.realized(base, adjusted, labels, actual, before, after)[0]
        self.assertEqual((row["kind"], row["members"], row["excluded"]), ("broad", 5, 1))
        with localcontext() as ctx:
            ctx.prec = 8
            forecasts, audit = so.proposals(base, base, labels, {}, {"dates": []})
        self.assertTrue(all(v == base for v in forecasts.values()))
        self.assertEqual(audit["cells"], [])
        with self.assertRaises(ValueError):
            so.decomposition(base, labels, {"outside": [Decimal(1)]*24})
