from datetime import date, datetime
from decimal import Decimal
from importlib.util import find_spec
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch

from src.markets import LOCAL
from tests.hainan_models import hainan_forward as study
from tests.hainan_models import hainan_hospitality as sector
from src.modeling.load_patterns import DAY


class Hospitality(TestCase):
    def test_profile_labels_use_city_and_all_names_with_resort_precedence(self):
        self.assertEqual(sector.segment(dict(city="海口", source_names=["酒店", "度假村"])), "coastal_resort")
        self.assertEqual(sector.segment(dict(city="海口", source_names=["商务酒店"])), "haikou_hotel")
        self.assertEqual(sector.segment(dict(city="三亚", source_names=["面馆"])), "other")
        self.assertEqual(sector.segment(dict(city="海口", source_names=["餐饮店"])), "other")

    @skipUnless(find_spec("numpy"), "requires offline load environment")
    def test_levels_use_one_panel_and_preserve_the_individual_curve(self):
        end = date(2026, 12, 5)
        dates = [end - i * DAY for i in range(28)]
        users = ["resort", "hotel", "gap", "zero"]
        history = {u: {d: {"amounts": [Decimal(1 + i // 7)] * 24} for i, d in enumerate(dates)}
                   for u in users}
        history["gap"][dates[-1]]["sample_changes"] = ["estimated"]
        history["hotel"][end + DAY] = {"amounts": [Decimal(1000)] * 24}
        w = SimpleNamespace(end=end, history=history, valid={u: set(h) for u, h in history.items()},
                            calendar={d: "工" for d in dates})
        profiles = {u: dict(industry=sector.INDUSTRY, city="海口", source_names=[u]) for u in users}
        profiles["resort"]["source_names"] = ["度假酒店"]
        profiles["hotel"]["source_names"] = ["商务酒店"]
        base = {"resort": [0, 4] * 12, "hotel": [2] * 24, "gap": [1] * 24, "zero": [0] * 24}
        plan = sector.plan(w, profiles, base)
        self.assertEqual(set(plan["levels"]), {"resort", "hotel"})
        self.assertEqual(plan["levels"]["hotel"], {7: -0.5, 14: -0.25, 28: 0.25})
        actual = {**base, "resort": [0, 2] * 12}
        score = sector.evaluate(plan, base, actual, [3, 7] * 12, [3, 5] * 12)
        levels = score["levels"]
        self.assertEqual(levels["coastal_resort"]["losses"]["mean_7"], [0] * 6)
        self.assertEqual(levels["coastal_resort"]["losses"]["blend_7"], [12] * 6)
        self.assertEqual(levels["all"]["losses"]["mean_7"], [24] * 6)
        self.assertEqual(levels["haikou_hotel"]["losses"]["mean_7"][-1], 24)
        self.assertEqual(levels["all"]["adjusted"]["mean_7"], 2)
        self.assertEqual(base["resort"], [0, 4] * 12)

    @skipUnless(find_spec("numpy"), "requires offline load environment")
    def test_trend_requires_ordered_means_and_a_gap_in_the_same_direction(self):
        rates = {"up": (0.4, 0.2, 0.1), "down": (-0.2, -0.1, 0),
                 "flat": (0.4, 0.4, 0), "already_high": (-0.1, -0.2, -0.3)}
        plan = sector.signals(list(rates), {})
        plan["levels"] = {u: dict(zip(sector.LEVEL_DAYS, v, strict=True)) for u, v in rates.items()}
        plan["segments"] = dict.fromkeys(rates, "other")
        base = {u: [10] * 24 for u in rates}
        score = sector.evaluate(plan, base, base, [40] * 24, [40] * 24)
        trial = score["levels"]["all"]
        self.assertEqual(trial["adjusted"]["trend_up"], 1)
        self.assertEqual(trial["adjusted"]["trend_both"], 2)
        summary = sector.summarize([dict(lead=1, hospitality=score)], "all")
        up = next(row for row in summary if row["method"] == "trend_up")
        self.assertAlmostEqual(up["bias_mwh"], 48)
        self.assertAlmostEqual(trial["bias"]["trend_both"], 24)

    @skipUnless(find_spec("numpy"), "requires offline load environment")
    def test_joint_trial_separates_sectors_and_preserves_hourly_cancellation(self):
        profiles = {"h": {"industry": sector.INDUSTRY}, "m": {"industry": "卫生"}}
        base = {"h": [10, 0] * 12, "m": [10, 0] * 12, "gap": [1] * 24}
        info = dict(mode="temperature", fitted=24, weekday=120)
        decisions = {"h": info, "m": info, "gap": {"mode": "state"}}
        hotels = dict(levels={"h": {7: 0.4, 14: 0.2, 28: 0.1}})
        plan = sector.industry_plan(hotels, profiles, base, decisions)
        self.assertEqual(plan["changes"]["joint"], {"h": 0.2, "m": -0.2})
        actual = {"h": [12, 0] * 12, "m": [8, 0] * 12}
        result = sector.evaluate_industries(plan, base, actual, [20, 0] * 12, [20, 0] * 12)
        self.assertEqual(result["covered"], 2)
        self.assertEqual(result["v4_hourly_bias"], {sector.INDUSTRY: [-2, 0] * 12, "卫生": [2, 0] * 12})
        self.assertEqual(result["losses"]["v4"], [48, 0, 0, 48, 0, 0])
        self.assertEqual(result["losses"]["hospitality_up"][-1], 24)
        self.assertEqual(result["losses"]["other_thermal"][-1], 24)
        self.assertEqual(result["losses"]["joint"], [0] * 6)
        rows = sector.summarize([dict(lead=1, industry_trial=result)], field="industry_trial")
        self.assertEqual(next(x for x in rows if x["method"] == "joint")["improved"], 2)

    def test_paired_raw_history_ignores_future_missing_zero_and_other_industries(self):
        end = date(2026, 12, 5)
        dates = [end - i * DAY for i in range(14)]
        users = ("up", "down", "partial", "edited", "zero", "other")
        history = {u: {d: {"amounts": [Decimal(10)] * 24} for d in dates} for u in users}
        for d in dates[:7]:
            history["up"][d]["amounts"] = [Decimal(16)] * 24
            history["down"][d]["amounts"] = [Decimal(9)] * 24
        history["down"][end + DAY] = {"amounts": [Decimal(1000)] * 24}
        history["edited"][end]["sample_changes"] = ["adjusted"]
        del history["partial"][dates[-1]]
        w = SimpleNamespace(end=end, history=history, valid={u: set(h) for u, h in history.items()},
                            calendar={d: "工" for d in dates})
        profiles = {u: {"industry": sector.INDUSTRY} for u in users if u != "other"}
        curves = {u: [int(u != "zero")] * 24 for u in users}
        trial = sector.plan(w, profiles, curves)
        self.assertEqual(trial["eligible"], ["down", "up"])
        self.assertNotIn("other", trial["users"])
        self.assertEqual(trial["windows"][3]["growth"], 0.25)
        self.assertEqual(trial["windows"][3]["up"], 0.5)
        self.assertEqual(trial["changes"]["volume_3"], 0.1)
        self.assertEqual(trial["changes"]["sync_3"], 0)
        w.calendar[end] = "法"
        self.assertFalse(any(sector.plan(w, profiles, curves)["changes"].values()))

    def test_synchrony_uses_users_not_mwh_and_requires_consistent_direction(self):
        totals = {u: [9] * 7 + [10] * 7 for u in "abc"}
        totals.update({u: [10] * 14 for u in "de"})
        trial = sector.signals(list(totals), totals)
        self.assertAlmostEqual(trial["changes"]["persistent"], -0.03)
        self.assertEqual(trial["windows"][7]["down"], 0.6)
        mixed = sector.signals(["u"], {"u": [11] * 3 + [8] * 4 + [10] * 7})
        self.assertGreater(mixed["changes"]["sync_3"], 0)
        self.assertLess(mixed["changes"]["sync_7"], 0)
        self.assertEqual(mixed["changes"]["persistent"], 0)

    @skipUnless(find_spec("numpy"), "requires offline load environment")
    def test_fixed_shares_missing_actual_and_cancelling_portfolio(self):
        plan = sector.signals(["a", "b", "c"], {"a": [12] * 7 + [10] * 7})
        base = {"a": [10, 20] * 12, "b": [1] * 24, "c": [5] * 24}
        actual = {"a": [11, 22] * 12, "b": [1] * 24, "other": [3, 2] * 12}
        result = sector.evaluate(plan, base, actual, [15, 25] * 12, [15, 25] * 12)
        self.assertEqual((result["covered"], result["paired"]), (2, 1))
        self.assertEqual(result["losses"]["v4"], [36, 36, 0, 36, 36, 0])
        self.assertEqual(result["losses"]["sync_3"], [0, 0, 36, 0, 0, 36])
        self.assertEqual(base["a"], [10, 20] * 12)
        summary = sector.summarize([{"lead": 1, "hospitality": result}] * 2)
        item = next(s for s in summary if s["method"] == "sync_3")
        self.assertEqual((item["users"], item["improved"], item["worsened"]), (2, 1, 0))
        self.assertEqual(item["portfolio_hourly"], 7.5)
        self.assertEqual(item["wins"]["sector_hourly"], 2)
        self.assertEqual(item["wins"]["portfolio_hourly"], 0)
        self.assertIsNone(sector.evaluate(plan, base, {}, [], []))

    def test_replay_follows_actual_clocks_and_respects_explicit_override(self):
        day = date(2026, 12, 10)
        now = datetime(2026, 12, 23, tzinfo=LOCAL)
        with patch.object(study, "trial_row", side_effect=study.NoReference("missing", "缺少资料")) as call:
            result = study.replay(None, day, day, [1, 2], now, study_hospitality=True)
            self.assertEqual([c.args[2].hour for c in call.call_args_list], [12, 21])
            self.assertFalse(result["hospitality"])
            study.replay(None, day, day, [1], now, study_hospitality=True, cutoff_time=study.CLOCK)
            self.assertEqual(call.call_args.args[2].hour, 21)
