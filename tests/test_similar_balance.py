from copy import deepcopy
from datetime import date
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

from src.modeling import similar_balance as balance
from src.modeling.load_patterns import DAY


class BalanceTests(TestCase):
    def test_cap_after_pairing_does_not_transfer_risk_to_small_accounts(self):
        unit = balance.SCALE
        pred = {"big": ["10"]*24, "small": ["20"]*24, "down": ["30"]*24}
        raw = {"big": [8*unit]*24, "small": [2*unit]*24, "down": [-3*unit]*24}
        bands = dict.fromkeys(pred, "high")
        original = balance.match(raw, bands)
        # Clipping raw limits first gives small 2 instead of its paired 0.6.
        self.assertEqual(balance.cap_protected(pred, raw, bands)["small"], [2*unit]*24)
        saved = deepcopy(original)
        protected = balance.protect(original, bands, {"big"})
        trial = balance.cap_protected(pred, protected, bands)
        self.assertEqual(trial, {"small": [600000000]*24, "down": [-600000000]*24})
        report = balance.cap_check(pred, original, protected, bands, {"big"})
        self.assertEqual(report["original"]["changed_leaders"], 1)
        self.assertEqual(report["capped"], {"changed_leaders": 0, "changed_users": 2,
                                          "gross_mwh": "28.8", "max_user_mwh": "14.4"})
        self.assertEqual(original, saved)

    def test_signed_net_limits_gross_movement_before_rebalancing(self):
        unit = balance.SCALE
        pred = {"a": ["4", "6", "-9"]+["0"]*21, "b": ["1"]*24,
                "c": ["1", "-1"]*12, "d": ["1", "-2"]*12}
        moves = {"a": [unit, -unit, 0]+[0]*21, "b": [-unit, unit, 0]+[0]*21,
                 "c": [unit, 0]*12, "d": [-unit, 0]*12}
        bands = {"a": "low", "b": "low", "c": "medium", "d": "medium"}
        capped = balance.cap_protected(pred, moves, bands)
        self.assertEqual(capped["a"], [40000000, -60000000]+[0]*22)
        self.assertEqual(capped["b"], [-v for v in capped["a"]])
        self.assertEqual(capped["c"], [0]*24)
        self.assertEqual(capped["d"], [0]*24)
        self.assertEqual(balance.cap_protected(pred, {}, bands), {})

    def test_freeze_uses_two_rankings_of_predicted_users_only(self):
        base = {str(i): [i]*24 for i in range(12)}
        base["1"] = [-20, 20]+[0]*22
        masses = {u: 12-int(u) for u in base}
        masses["uncovered"] = 100
        predicted, recent = balance.leaders(base, masses)
        self.assertEqual(predicted, list(map(str, range(11, 1, -1))))
        self.assertEqual(recent, list(map(str, range(10))))
        self.assertEqual(balance.leaders({"b": [-2], "a": [2], "z": [0]}, {"a": 1, "b": 1, "z": 0}),
                         (["a", "b"], ["a", "b"]))

    def test_freezing_large_user_cannot_amplify_the_remaining_moves(self):
        raw = {"large": [80]*24, "small": [20]*24, "other": [-30]*24}
        bands = dict.fromkeys(raw, "high")
        before = balance.match(raw, bands)
        self.assertEqual(before["small"], [6]*24)
        # Recomputing from raw limits after removal would enlarge 6 to 20.
        self.assertEqual(balance.match({u: raw[u] for u in ("small", "other")}, bands)["small"], [20]*24)
        saved = deepcopy(before)
        protected = balance.protect(before, bands, {"large"})
        self.assertEqual(before, saved)
        self.assertEqual(protected, {"small": [6]*24, "other": [-6]*24})
        self.assertEqual(balance.protect(before, bands, {"other"}), {"small": [0]*24, "large": [0]*24})

    def test_same_daily_factor_preserves_a_gain_that_hourly_capping_can_reverse(self):
        # The account loses 4 units in hour 1 but gains 5 in hour 2.
        # Removing the large account erases its helpful movement in hour 2.
        moves = {"large": [0, -5]*12, "client": [4, 5]*12, "other": [-4, 0]*12,
                 "stable": [7, -1]*12, "peer": [-7, 1]*12, "idle": [0]*24}
        bands = {u: "high" if u in ("large", "client", "other") else "low" for u in moves}
        leaders = {"large", "idle", "absent"}
        capped = balance.protect(moves, bands, leaders)
        affected, trial = balance.synchronous(moves, bands, leaders)
        self.assertEqual(affected, ["high"])
        self.assertEqual(trial["stable"], moves["stable"])
        self.assertEqual(trial["client"], [2, Decimal("2.5")]*12)
        self.assertEqual([sum(col) for col in zip(*trial.values(), strict=True)], [0]*24)

        def error(changes):
            return sum(abs(x-y) for x, y in zip(changes["client"], [0, 5]*12, strict=True))

        self.assertEqual(error(moves), 48)
        self.assertEqual(error(capped), 108)
        self.assertEqual(error(trial), 54)
        self.assertLess(error(trial), 60)

    def test_integer_remainders_never_cross_hours_groups_or_limits(self):
        moves = {"a": [3, 0]*12, "b": [3, 0]*12, "c": [-5, -6]*12, "d": [8, 9]*12}
        bands = {"a": "low", "b": "low", "c": "low", "d": "medium"}
        result = balance.match(moves, bands)
        self.assertEqual(result, balance.match(dict(reversed(moves.items())), bands))
        self.assertEqual(result["d"], [0]*24)
        self.assertEqual(result["c"], [-5, 0]*12)
        self.assertEqual([sum(col) for col in zip(*result.values(), strict=True)], [0]*24)
        for user, row in result.items():
            for amount, limit in zip(row, moves[user], strict=True):
                self.assertGreaterEqual(amount*limit, 0)
                self.assertLessEqual(abs(amount), abs(limit))
        with self.assertRaises(ValueError):
            balance.match({"x": [1]*24}, {"x": "insufficient"})
        with self.assertRaises(ValueError):
            balance.match({"x": [1]*23}, {"x": "high"})

    def test_limits_keep_gaps_zero_negative_and_unobserved_values_out(self):
        end = date(2026, 12, 5)
        day = end+6*DAY
        users = ["a", "b", "fallback", "few", "zero", "no_model"]
        base = {u: ["-1", "0", "2", "2", "2", "2"]*4 for u in users}
        choice = {"predictions": base, "sample_fallbacks": {"fallback": [end]}}
        history = {u: {end: {"amounts": [Decimal(3)]*24}} for u in users}
        valid = {u: {end, day} for u in users}
        bands = {**dict.fromkeys(users, "low"), "few": "insufficient", "zero": "zero"}
        cities = {**dict.fromkeys(users, "east"), "b": "west"}
        model = {"weather": True, "stages": {"direct": ["3", "3", "-4", "0", "2.000000003", "1.999999997"]*4}}
        original = deepcopy(choice)
        with patch.object(balance.direct_load, "predict", side_effect=[model, model, {"reason": "缺样"}]) as fit:
            limits, stats = balance.limits(choice, bands, history, valid, {end: "六"}, end, "工", day, cities, {}, {})
        self.assertEqual(choice, original)
        self.assertEqual(stats, {"fitted": 2, "with_weather": 2})
        self.assertEqual(limits, dict.fromkeys(("a", "b"), [0, 0, 0, 0, 1, -1]*4))
        self.assertEqual(fit.call_count, 3)
        self.assertEqual(set(fit.call_args_list[0].args[0]), {end})
        self.assertIsNot(fit.call_args_list[0].args[-1], fit.call_args_list[1].args[-1])

    def test_peer_median_keeps_hourly_group_totals_and_never_uses_edited_or_stale_users(self):
        end = date(2026, 12, 8)
        refs = [end-7*DAY, end-8*DAY]
        dates = [end-14*DAY, end-21*DAY, end-28*DAY]
        comp = {"status": "compared", "dates": dates}
        users = ["a", "b", "c", "fill", "edit", "gap", "few", "partial"]
        bands = {**dict.fromkeys(users, "low"), "c": "high", "few": "insufficient"}
        choice = {"reference_dates": refs, "sample_fallbacks": {"fill": [end]},
                  "predictions": {u: ["5"]*24 for u in users}}
        before = deepcopy(choice)
        history = {}
        for u in users:
            values = [7, 6, 14] if u != "b" else [4, 2, 1]
            history[u] = {d: {"amounts": [Decimal(n)]*24} for d, n in
                          zip([end, *refs, *dates], [1, 5, 5, *values], strict=True)}
        history["a"][refs[0]]["amounts"][0] = Decimal(-1)
        history["a"][refs[1]]["amounts"][0] = Decimal(11)
        history["b"][dates[2]]["amounts"][1] = Decimal(0)
        history["edit"][end]["sample_changes"] = [{"id": "changed"}]
        history["partial"][dates[0]]["source_record_status"] = "PARTIAL"
        del history["gap"][end]
        valid = {u: set(rows) for u, rows in history.items()}
        args = choice, comp, bands, history, valid, end
        preview = balance.peer_trial(*args)
        self.assertNotIn("predictions", preview)
        result = balance.peer_trial(*args, curves=True)
        self.assertEqual(result["eligible"], 3)
        self.assertEqual(result["changed_users"], 2)
        self.assertEqual(result["groups"]["low"]["gross_mwh"], "44")
        curves = result["predictions"]
        self.assertEqual(list(map(Decimal, curves["a"])), [5, 5]+[6]*22)
        self.assertEqual(list(map(Decimal, curves["b"])), [5, 5]+[4]*22)
        for u in users[2:]:
            self.assertEqual(curves[u], before["predictions"][u])
        self.assertEqual(choice, before)
        stress = balance.peer_trial(*args, direction=({}, {"a"}))
        self.assertNotIn("cap_check", result)
        self.assertEqual(stress["cap_check"]["original"]["changed_users"], 2)
        self.assertEqual(stress["cap_check"]["capped"]["changed_users"], 0)
        comp["status"] = "insufficient_coverage"
        stress = balance.peer_trial(*args, direction=({}, set()))
        self.assertEqual(stress["cap_check"]["original"]["changed_users"], 0)
        self.assertEqual(balance.peer_trial(*args, curves=True)["predictions"], before["predictions"])

    def test_invalid_peer_weeks_fail_before_curve_access(self):
        end = date(2026, 12, 8)
        ref = end-7*DAY
        for d in (end+DAY, ref+DAY, end-15*DAY):
            comp = {"status": "compared", "dates": [d, end-14*DAY, end-21*DAY]}
            with self.assertRaisesRegex(ValueError, "自然周"):
                balance.peer_limits({"reference_dates": [ref]}, comp, {}, {}, {}, end)

    def test_agreement_requires_all_four_signs_and_preserves_large_accounts(self):
        small = list("abcde")
        predictions = dict.fromkeys([*small, "large", "no_model"], ["1"]*24)
        peer = {u: [balance.SCALE]*24 for u in predictions}
        model = {u: row.copy() for u, row in peer.items() if u != "no_model"}
        model["large"][0] = -5*balance.SCALE  # zero including leaders
        for u in small:
            peer[u][1] = -1  # a single leader determines the apparent direction
            peer[u][2] = model[u][2] = -2
        peer["large"][2] = model["large"][2] = -1
        baseline = {u: [0]*24 for u in predictions if u != "large"}
        baseline["a"][3] = balance.SCALE
        baseline["no_model"][3] = -balance.SCALE
        before = deepcopy(baseline)
        trial, report = balance.agreement(predictions, peer, model, baseline, {"large"})
        self.assertEqual(before, baseline)
        self.assertEqual((report["common"], report["without_leaders"]), (6, 5))
        self.assertNotIn("large", trial)
        self.assertEqual(trial["no_model"], baseline["no_model"])
        hours = report["hours"]
        self.assertEqual([r["reason"] for r in hours[:5]],
                         ["disagree", "disagree", "trial", "concentrated", "trial"])
        self.assertEqual([sum(col) for col in zip(*trial.values(), strict=True)],
                         [0, 0, -10, 0]+[150_000_000]*20)
        self.assertEqual(hours[4]["net_mwh"], "0.15")
        self.assertEqual(hours[4]["participants"], 5)
        self.assertEqual(trial["a"][3], balance.SCALE)

    def test_agreement_rejects_concentrated_or_missing_evidence(self):
        users = list("abcde")
        peer = {u: [1]*24 for u in users}
        peer["a"][0] = 4  # half of the actual allocation
        model = {u: row.copy() for u, row in peer.items()}
        model["a"][1] = 0
        predicted = dict.fromkeys(users, ["1"]*24)
        baseline = {u: [0]*24 for u in users}
        _, report = balance.agreement(predicted, peer, model, baseline, set())
        self.assertEqual([row["reason"] for row in report["hours"][:3]],
                         ["concentrated", "concentrated", "trial"])
        trial, report = balance.agreement(predicted, peer, {}, baseline, set())
        self.assertEqual(trial, baseline)
        self.assertEqual({row["reason"] for row in report["hours"]}, {"insufficient"})
