from datetime import datetime, timedelta
from importlib.util import find_spec
from types import SimpleNamespace
from unittest import TestCase, skipUnless

from src.markets import LOCAL
from tests.hainan_models import hainan_diagnostics as diagnostics
from tests.hainan_models import hainan_layered as model
from src.modeling.forward_scores import compare


class DailyMetrics(TestCase):
    def test_hourly_and_daily_errors_cancel_at_different_levels(self):
        curves = {"workbench": {"a": [2, 2] + [1] * 22, "b": [2, 0, 0, 0] + [1] * 20}}
        actual = {u: [1] * 24 for u in "ab"}
        row = compare(curves, actual, {}, baseline="workbench")["workbench"]
        self.assertEqual([int(row[k]) for k in ("daily_absolute", "daily_gross", "absolute", "gross")],
                         [0, 4, 4, 6])


@skipUnless(find_spec("numpy"), "使用负荷实验环境运行")
class Layered(TestCase):
    def setUp(self):
        import numpy as np

        self.np = np
        cutoff = datetime(2026, 12, 23, 9, tzinfo=LOCAL)
        end = cutoff.date() - 4 * timedelta(days=1)
        target = cutoff.date() + timedelta(days=2)
        self.days = [end - timedelta(days=i) for i in reversed(range(42))]
        temp = np.random.default_rng(9).uniform(20, 30, 42)
        self.fc = {"issued_at": cutoff.isoformat(), "available_at": cutoff.isoformat(), "blocks": [31] * 4}
        self.w = SimpleNamespace(
            day=target, cutoff=cutoff, end=end, cities={"a": "c"}, valid={"a": set(self.days)},
            history={"a": {d: {"amounts": [float(t)] * 24} for d, t in zip(self.days, temp)}},
            calendar={d: "工" if d.weekday() < 5 else "日" for d in self.days},
            issued={"c": {target: self.fc}},
            observed={"c": {d: [float(t)] * 4 for d, t in zip(self.days, temp)}},
        )

    def trial(self, profile=None, level=20, *, extrapolate_cold=True):
        curves, decisions = model.predict(self.w, {"a": profile or {}}, {"a": [level] * 24}, None,
                                          extrapolate_cold=extrapolate_cold)
        return self.np.array(curves["a"], float), decisions["a"]

    def test_block_windows_are_paired_and_never_borrow_from_the_delivery_day(self):
        named = diagnostics.SITE_A
        users = [named, diagnostics.SITE_B, "hospital", "hotel", "small", "gap"]
        profiles = {u: {"industry": "批发和零售业"} for u in users}
        profiles["hospital"]["industry"] = "卫生"
        profiles["hotel"]["industry"] = "住宿和餐饮业"
        history = {u: {} for u in users}
        for u in users:
            for i, d in enumerate(self.days):
                values = [0.] * 24
                values[i // 14] = 1. if u in ("hospital", "small") else 10.
                history[u][d] = {"amounts": values}
        history["gap"][self.days[0]]["sample_changes"] = ["adjusted"]
        history[named][self.w.day] = {"amounts": [999.] * 24}
        self.w.history = history
        self.w.valid = {u: set(h) for u, h in history.items()}
        base = {u: [1.] * 24 for u in users}
        plan = diagnostics.block_plan(self.w, profiles, base)
        self.assertEqual({u: v[0] for u, v in plan.items()},
                         {named: "site_a", diagnostics.SITE_B: "site_b",
                          "hospital": "hospital", "hotel": "hospitality"})
        self.np.testing.assert_allclose(plan[named][1]["weekday_28"][:3] + 1, [0, 3, 3])
        for days, expected in [(14, [0, 0, 6]), (28, [0, 3, 3]), (42, [2, 2, 2])]:
            shift = plan[named][1][days]
            self.np.testing.assert_allclose(shift[:3] + 1, expected)
            self.np.testing.assert_allclose(shift.reshape(4, 6).sum(1), 0)
            self.np.testing.assert_allclose(shift[6:], 0)

        for d in self.days:
            hour = 4 if (d.weekday() >= 5) == (self.w.day.weekday() >= 5) else 5
            history[named][d] = {"amounts": [int(h == hour) for h in range(24)]}
        plan = diagnostics.block_plan(self.w, profiles, base)
        self.np.testing.assert_allclose(plan[named][1]["weekday_28"][4:6] + 1, [6, 0])

    def test_block_scores_keep_other_users_and_add_signed_changes_before_scoring(self):
        np = self.np
        delta = np.array([1., -1.] + [0.] * 22)
        plan = {u: (u, {n: delta * factor for n in (*diagnostics.SHARE_WINDOWS, "weekday_28")})
                for u, factor in (("a", 1), ("b", -1), ("missing", 1))}
        curves = dict.fromkeys(plan, [1.] * 24)
        actual = {"a": 1 + delta, "b": 1 - delta}
        hours = [dict(predicted_mwh=3, actual_mwh=3) for _ in range(24)]
        blocks = diagnostics.block_scores(plan, curves, actual, hours)
        self.assertNotIn("missing", blocks)
        plan["a"] = "site_a", plan["a"][1]
        targeted = diagnostics.block_scores(plan, curves, actual, hours)["all"]["methods"]["targeted"]
        self.assertEqual(targeted["losses"], {"a": 0, "b": 2})
        self.assertEqual(targeted["portfolio"], 2)
        row = dict(lead=2, blocks=blocks, scores={model.METHOD: dict(energy=72.)})
        summary = diagnostics.block_summary([row, row])
        trial = {x["group"]: x for x in summary if x["method"] == "42"}
        self.assertEqual(trial["all"]["improved"], 2)
        self.assertEqual(trial["all"]["user_wape"], 0)
        self.assertEqual(trial["all"]["portfolio_wape"], 0)
        self.assertAlmostEqual(trial["a"]["portfolio_wape"], 200 / 72)

    def test_cold_extrapolation_only_changes_the_temperature_component(self):
        low = min(row[0] for row in self.w.observed["c"].values())
        for temp in (low, 25, 31):
            self.fc["blocks"] = [temp] * 4
            self.np.testing.assert_array_equal(self.trial()[0], self.trial(extrapolate_cold=False)[0])
        self.fc["blocks"] = [low - 5] * 4
        old, capped = self.trial(extrapolate_cold=False)
        new, info = self.trial()
        self.assertTrue(info["outside"])
        self.assertGreater(info["slope"], 0)
        self.assertAlmostEqual(info["fitted"], capped["fitted"] - 5 * info["slope"])
        self.assertAlmostEqual(old.sum() - new.sum(), 0.25 * 5 * info["slope"])
        self.np.testing.assert_allclose(old / old.sum(), new / new.sum())
        self.fc["blocks"] = [-50] * 4
        floor, info = self.trial()
        self.assertEqual(info["fitted"], 0)
        self.assertAlmostEqual(floor.sum(), 240 + info["weekday"] / 4)

    def test_clip_high_temperatures_and_reject_late_forecasts(self):
        first, decision = self.trial()
        self.assertEqual(decision["mode"], "temperature")
        self.assertTrue(decision["outside"])
        self.assertAlmostEqual(first.sum(), 240 + (decision["weekday"] + decision["fitted"]) / 4)
        self.fc["blocks"] = [99] * 4
        self.np.testing.assert_array_equal(self.trial()[0], first)
        self.fc["available_at"] = (self.w.cutoff + timedelta(seconds=1)).isoformat()
        with self.assertRaisesRegex(ValueError, "晚于"):
            self.trial()

    def test_zero_missing_history_and_multiple_cities(self):
        self.assertEqual(self.trial(level=0)[0].sum(), 0)
        y, info = self.trial({"account_cities": {"1": "a", "2": "b"}})
        self.assertEqual(info["mode"], "multi_city")
        self.assertAlmostEqual(y.sum(), 480)
        self.w.valid["a"].remove(self.days[-2])
        y, info = self.trial()
        self.assertEqual(info["shape"], "keep")
        self.assertAlmostEqual(y.sum(), 480)

    def test_split_requires_stability_in_both_halves_and_preserves_total(self):
        for d in self.days:
            v = [0.] * 24
            v[int(d.weekday() < 5)] = 480.
            self.w.history["a"][d]["amounts"] = v
        y, info = self.trial()
        self.assertEqual(info["shape"], "weekday")
        self.assertEqual(y[1], 135)
        self.assertAlmostEqual(y.sum(), 480)
        for d in self.days[-14:]:
            self.w.history["a"][d]["amounts"] = [20.] * 24
        self.assertEqual(self.trial()[1]["shape"], "pool")

    def test_industrial_episode_excludes_temperature(self):
        for d in self.days[-3:]:
            self.w.history["a"][d]["amounts"] = [3.] * 24
        y, info = self.trial({"industry": "制造业"})
        self.assertEqual((info["mode"], info["age"]), ("state", 3))
        self.assertAlmostEqual(y.sum(), 480)

    def test_recovery_is_scored_after_prediction_and_does_not_adjust_site_g(self):
        decisions = {
            u: {"mode": "state", "recent": 12, "age": 7, "threshold": 18}
            for u in ("low", "restart", model.SITE_G)
        }
        decisions["hotel"] = {"mode": "temperature", "industry": "住宿和餐饮业",
                              "fitted": 32, "weekday": 24}
        original = {u: ["1"] * 24 for u in decisions}
        batch = {"curves": {model.METHOD: original}, "layered": {"decisions": decisions}}
        actual = {u: [1.] * 24 for u in decisions}
        actual["low"] = [.5] * 24
        effects = diagnostics.effects(batch, actual)
        row, = diagnostics.summarize([{"lead": 1, "effects": effects}])
        self.assertEqual(row["still_low"]["absolute_delta_mwh"], -6)
        self.assertEqual(row["recovered"]["count"], 1)
        self.assertEqual(row["recovered"]["double_under_delta"], 12)
        self.assertAlmostEqual(effects["weekday_only"][0] - effects["v4"][0], 2)
        self.assertAlmostEqual(effects["half_temperature"][0] - effects["v4"][0], 1)
        self.assertTrue(all(v == ["1"] * 24 for v in original.values()))

    def test_simplified_reopens_only_general_state_with_unchanged_hourly_shares(self):
        from copy import deepcopy

        # The last three cold days trigger both guards for an industrial customer.
        for d in self.days[-3:]:
            self.w.observed["c"][d] = [10.] * 4
            self.w.history["a"][d]["amounts"] = [10.] * 24
        base = {u: [12., 28.] * 12 for u in ("a", "factory", model.SITE_G, "multi", "zero")}
        base["zero"] = [0.] * 24
        profiles = {"factory": {"industry": "制造业"}, "multi": {"account_cities": {"x": "c", "y": "d"}}}
        for u in base:
            self.w.cities[u] = "c"
            self.w.valid[u] = self.w.valid["a"]
            self.w.history[u] = self.w.history["a"]
        frozen = deepcopy(model.PARAMETERS)
        v4, decisions = model.predict(self.w, profiles, base, [1.] * 24)
        original = deepcopy(v4)
        simple, changed = model.without_state(self.w, profiles, base, v4, decisions)
        self.assertEqual(set(changed), {"a"})
        self.assertEqual(changed["a"]["mode"], "temperature")
        self.assertEqual(decisions["a"]["mode"], "state")
        self.assertEqual(decisions["factory"]["age"], 3)
        self.assertEqual(v4, original)
        self.assertEqual(model.PARAMETERS, frozen)
        self.assertEqual({u for u in v4 if simple[u] != v4[u]}, {"a"})
        before, after = (self.np.array(x["a"], float) for x in (v4, simple))
        self.np.testing.assert_allclose(before / before.sum(), after / after.sum())
