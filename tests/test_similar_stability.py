from copy import deepcopy
from datetime import date
from decimal import Decimal
from unittest import TestCase

from src.modeling import similar_days as sd
from src.modeling import similar_stability as stress
from src.modeling.load_patterns import DAY


class StabilityTests(TestCase):
    def setUp(self):
        self.day = date(2026, 12, 15)
        self.end = self.day-7*DAY
        self.old = self.end-7*DAY
        self.dates = [self.end, self.old]
        self.issued = {"C": {self.day: {"blocks": [22]*4}, self.day-DAY: {"blocks": [19]*4}}}
        self.observed = {"C": {self.end: [22]*4, self.old: [23.5]*4,
                               self.end-DAY: [19]*4, self.old-DAY: [19]*4}}
        self.masses = {"a": 1, "b": 1}
        self.valid = {u: set(self.dates) for u in self.masses}
        self.history = {u: {d: {"record_status": "VALID", "amounts": [Decimal(v)]*24}
                            for d, v in zip(self.dates, values, strict=True)}
                        for u, values in [("a", (10, 14)), ("b", (10, 6))]}

    def rank(self, pool, weather):
        if weather:
            self.assertEqual(weather["C"][self.day-DAY]["blocks"], [19]*4)
        return sd.rank(self.day, self.end, pool, self.masses, dict.fromkeys(self.masses, "C"),
                       self.valid, self.observed, weather)

    def forecast(self, picks, pool):
        return sd.predict(self.history, self.valid, {}, picks, pool)

    def test_runner_up_reuses_order_and_reports_offsetting_changes_without_writing_curves(self):
        audit = self.rank(self.dates, {})
        audit["candidates"].reverse()
        choice = self.forecast([self.end], self.dates)
        saved = deepcopy(choice)
        result = stress.runner_up(audit, choice, self.history, self.valid, self.end)
        self.assertEqual(result["second"], self.old)
        self.assertEqual((result["changed_users"], result["users_up"], result["users_down"]), (2, 1, 1))
        self.assertEqual(list(map(Decimal, result["hourly_change_mwh"])), [0]*24)
        self.assertEqual(saved, choice)
        self.assertNotIn("predictions", result)
        choice["sample_fallbacks"]["a"] = [self.old]
        result = stress.runner_up(audit, choice, self.history, self.valid, self.end)
        self.assertEqual((result["status"], result["common"]), ("coverage", 1))
        self.assertNotIn("change_mwh", result)

    def test_runner_private_curves_retain_nonparticipants_and_do_not_modify_original(self):
        audit = self.rank(self.dates, {})
        choice = self.forecast([self.end], self.dates)
        self.history["b"][self.old]["amounts"] = [Decimal(-2)]*24
        self.history["a"][self.old]["amounts"] = [Decimal(0)]*24
        saved = deepcopy(choice)
        trial = stress.runner_up(audit, choice, self.history, self.valid, self.end, curves=True)
        self.assertEqual(trial["direct_users"], ["a", "b"])
        self.assertEqual(list(map(Decimal, trial["predictions"]["a"])), [Decimal("8.75")]*24)
        self.assertEqual(list(map(Decimal, trial["predictions"]["b"])), [Decimal("8.5")]*24)
        self.assertEqual(choice, saved)
        choice["sample_fallbacks"]["b"] = [self.old]
        held = stress.runner_up(audit, choice, self.history, self.valid, self.end, curves=True)
        self.assertEqual((held["status"], held["direct_users"]), ("coverage", []))
        self.assertEqual(held["predictions"], saved["predictions"])

    def test_runner_up_skips_unranked_and_edited_samples_and_refuses_future(self):
        audit = self.rank(self.dates, self.issued)
        choice = self.forecast([self.end], self.dates)
        def run():
            return stress.runner_up(audit, choice, self.history, self.valid, self.end)

        self.history["b"][self.old]["amounts"] = [Decimal(-2)]*24
        self.assertEqual(Decimal(run()["change_mwh"]), -24)
        self.history["b"][self.old]["sample_changes"] = [1]
        self.assertEqual(run()["status"], "coverage")
        audit["candidates"][1]["day"] = self.day
        with self.assertRaisesRegex(ValueError, "截止"):
            run()
        del audit["candidates"][1]["score"]
        self.assertEqual(run()["status"], "no_alternative")
        choice["reference_dates"].append(self.old)
        self.assertEqual(run()["status"], "not_single")

    def test_recent_range_separates_opposite_movements_and_ignores_newer_rows(self):
        days = [self.end-2*DAY, self.end-DAY, self.end]
        calendar = dict(zip(days, ["日", "一", "工"], strict=True))
        bands = {"a": "low", "b": None, "c": "high"}
        valid = {u: {*days, self.day} for u in bands}
        history = {u: {d: {"amounts": [Decimal(i)]*24} for i, d in enumerate(days)} for u in bands}
        choice = {"predictions": {"a": ["3"]*24, "b": ["-1"]*24, "c": ["2"]*24}}
        report = stress.recent_range(choice, history, valid, calendar, self.day, self.end, bands)
        self.assertEqual(report["status"], "compared")
        self.assertEqual(report["kinds"], ["日", "一", "工"])
        self.assertEqual(report["days_to_delivery"], 7)
        self.assertEqual(report["above"], {"users": 1, "by_band": {"low": 1},
                                           "gap_mwh": "24", "largest_share": "1"})
        self.assertEqual(report["below"]["by_band"], {"unclassified": 1})
        self.assertEqual(report["below"]["gap_mwh"], "-24")
        with self.assertRaisesRegex(ValueError, "早于交付日"):
            stress.recent_range(choice, history, valid, calendar, self.day, self.day, bands)

    def test_recent_range_rejects_edited_days_and_inadequate_weight(self):
        days = [self.end-i*DAY for i in range(3)]
        valid = {str(i): set(days) for i in range(20)}
        history = {u: {d: {"amounts": [Decimal(1)]*24} for d in days} for u in valid}
        pred = {u: ["1"]*24 for u in valid}

        def evaluate():
            return stress.recent_range({"predictions": pred}, history, valid, {}, self.day, self.end,
                                       dict.fromkeys(valid, "low"))

        history["0"][self.end]["sample_changes"] = ["edited"]
        report = evaluate()
        self.assertEqual((report["common"], report["volume_share"]), (19, "0.95"))
        self.assertIsNone(report["above"]["largest_share"])
        pred["0"] = ["2"]*24
        self.assertEqual(evaluate()["status"], "coverage")
        pred["0"] = ["0"]*24
        history["1"][self.end-DAY]["source_record_status"] = "INVALID"
        self.assertNotIn("above", evaluate())

    def test_sample_age_counts_actual_dates_and_separates_old_fills_from_shared_samples(self):
        edge = self.day-28*DAY
        older = edge-7*DAY
        fill = older-7*DAY
        pool = [self.end, edge, older, fill]
        # A recent non-selected sample is available to a. Only b needs an old replacement.
        valid = {"a": {self.end, edge, older}, "b": {edge, fill}, "c": {edge}}
        history = {u: {d: {"record_status": "VALID", "amounts": [Decimal(v)]*24}
                       for d, v in [(self.end, 4), (edge, 2), (older, -2), (fill, 0)] if d in days}
                   for u, days in valid.items()}
        choice = sd.predict(history, valid, {}, [edge, older], pool)
        before = deepcopy(choice)
        report = stress.sample_age(choice, history, valid, pool, self.day, self.end)
        self.assertEqual(choice, before)
        self.assertEqual(report["users"], 2)
        self.assertEqual(report["older_users"], 2)
        self.assertEqual(report["older_fallback_users"], 1)
        self.assertEqual(report["no_recent_sample"], 0)
        self.assertEqual(report["insufficient_recent_samples"], 1)
        self.assertEqual(report["minimum_days_for_user_coverage"], 42)
        self.assertEqual(report["shortfalls"], {"b": {"recent_same_kind": 1, "used_dates": [edge, fill],
                                                      "minimum_days": 42, "last_unedited_any_kind": edge}})
        self.assertEqual(Decimal(report["weighted_abs_mwh"]), 72)
        self.assertEqual(Decimal(report["older_shared_mwh"]), 24)
        self.assertEqual(Decimal(report["older_fallback_mwh"]), 0)
        self.assertEqual([row["day"] for row in report["dates"]], [edge, older, fill])
        self.assertEqual(report["dates"][1]["days_before_received"], 28)
        self.assertEqual(report["dates"][1]["days_to_delivery"], 35)
        self.assertEqual(report["dates"][2]["role"], "fallback")
        self.assertNotIn("predictions", report)

    def test_sample_age_respects_cutoff_same_type_and_zero_load(self):
        old = self.day-49*DAY
        other = self.end-DAY
        future = self.end+DAY
        valid = {"a": {old, other, future}}
        history = {"a": {old: {"amounts": [Decimal(0)]*24}, other: {"sample_changes": [1]}, future: {}}}
        choice = {"reference_dates": [old], "sample_fallbacks": {}, "predictions": {"a": ["0"]*24}}
        report = stress.sample_age(choice, history, valid, [old, future], self.day, self.end)
        self.assertIsNone(report["older_share"])
        self.assertEqual(report["no_recent_sample"], 1)
        self.assertEqual(report["minimum_days_for_user_coverage"], 49)
        self.assertEqual(report["shortfalls"]["a"]["last_unedited_any_kind"], old)
        del history["a"][other]["sample_changes"]
        report = stress.sample_age(choice, history, valid, [old], self.day, self.end)
        self.assertEqual(report["shortfalls"]["a"]["last_unedited_any_kind"], other)
        self.assertEqual(report["shortfalls"]["a"]["recent_same_kind"], 0)
        with self.assertRaisesRegex(ValueError, "补选来源"):
            stress.sample_age(choice, history, valid, [future], self.day, self.end)

    def test_cross_week_excludes_both_selected_weeks_and_repeated_peers(self):
        # All Tuesdays below are a week apart. The first two peers compete within a week.
        first, second, third = [self.old-i*7*DAY for i in (1, 2, 3)]
        days = [self.end-DAY, self.old-DAY, first, first+DAY, second, third]
        rows = [{"day": d, "age": (self.day-d).days, "score": i, "today": i, "previous": None}
                for i, d in enumerate(days)]
        for u in self.valid:
            for d in days:
                self.valid[u].add(d)
                self.history[u][d] = {"amounts": [Decimal(9)]*16+[Decimal(10)]*8}
        choice = self.forecast(self.dates, self.dates)
        before = deepcopy(choice)
        audit = {"weather_used": True, "candidates": rows[::-1]}
        result = stress.cross_week(audit, choice, self.history, self.valid, self.masses)
        self.assertEqual(choice, before)
        self.assertEqual(result["dates"], [first, second, third])
        self.assertEqual(result["max_thermal"], 5)
        self.assertEqual(result["above_hours"], 16)
        self.assertEqual(result["below_hours"], 0)
        self.assertEqual(list(map(Decimal, result["hourly_outside_mwh"])), [2]*16+[0]*8)
        # Removing 'a' leaves 'b' below its peers. One customer drives the apparent shift.
        self.assertEqual(result["min_hours_without_one"], 0)
        self.assertNotIn("predictions", result)
        rows[-1] = {"day": third, "age": 35, "reason": "气温资料不足"}
        audit["candidates"] = rows
        result = stress.cross_week(audit, choice, self.history, self.valid, self.masses)
        self.assertEqual(result["status"], "insufficient_weeks")
        self.assertNotIn("above_hours", result)

    def test_cross_week_no_weather_uses_only_eligible_recent_unedited_records(self):
        dates = [self.old-i*7*DAY for i in (1, 2, 3)]
        rows = [{"day": d, "age": (self.day-d).days, "reason": "气温资料不足"} for d in dates]
        rows.append({"day": self.old, "age": 14, "reason": "负荷覆盖不足"})
        audit = {"weather_used": False, "candidates": rows[::-1]}
        choice = self.forecast([self.end], self.dates)
        for u in self.valid:
            for d in dates:
                self.valid[u].add(d)
                self.history[u][d] = {"amounts": [Decimal(11)]*24}

        def check():
            return stress.cross_week(audit, choice, self.history, self.valid, self.masses)

        result = check()
        self.assertEqual(result["dates"], dates)
        self.assertIsNone(result["max_thermal"])
        self.assertEqual(result["below_hours"], 24)
        self.assertEqual(result["min_hours_without_one"], 24)
        self.assertEqual(list(map(Decimal, result["hourly_outside_mwh"])), [-2]*24)
        for key, value in (("sample_changes", [1]), ("source_record_status", "PARTIAL")):
            self.history["a"][dates[1]][key] = value
            self.assertEqual(check()["status"], "insufficient_coverage")
            del self.history["a"][dates[1]][key]
        choice["sample_fallbacks"]["a"] = [self.old]
        self.assertEqual(check()["status"], "insufficient_coverage")
        choice["sample_fallbacks"].clear()
        self.valid["b"].remove(dates[0])
        self.assertEqual(check()["status"], "insufficient_coverage")

    def test_cross_week_retries_only_for_joint_coverage_and_retains_the_failed_dates(self):
        peers = [self.old-i*7*DAY for i in (1, 2, 3, 4)]
        audit = {"weather_used": False, "candidates": [
            {"day": d, "age": (self.day-d).days, "reason": "气温资料不足"} for d in peers]}
        # 19/20 users pass the count test but cannot compensate for the missing large account.
        masses = {str(i): 1 for i in range(20)}
        masses["0"] = 2
        dates = {self.end, *peers}
        valid = {u: set(dates) for u in masses}
        history = {u: {d: {"amounts": [Decimal(1)]*24} for d in dates} for u in masses}
        choice = {"reference_dates": [self.end], "sample_fallbacks": {},
                  "predictions": {u: ["1"]*24 for u in masses}}
        valid["0"].remove(peers[1])
        check = stress.cross_week(audit, choice, history, valid, masses)
        self.assertEqual(check["initial"]["dates"], peers[:3])
        self.assertEqual(check["initial"]["users"], 19)
        self.assertLess(check["initial"]["share"], .95)
        self.assertEqual(check["dates"], [peers[0], peers[2], peers[3]])
        self.assertEqual(check["users"], 20)
        self.assertEqual(check["above_hours"], 0)
        self.assertIsNone(check["min_hours_without_one"])
        valid["0"].add(peers[1])
        valid["1"].remove(peers[1])
        history["0"][peers[1]]["amounts"] = [Decimal(1000)]*24
        check = stress.cross_week(audit, choice, history, valid, masses)
        self.assertNotIn("initial", check)
        self.assertEqual(check["dates"], peers[:3])
        self.assertEqual(check["users"], 19)

    def test_range_retains_exact_coverage_even_when_switching_to_a_single_day_would_add_a_user(self):
        self.valid["c"] = {self.end}
        self.history["c"] = {self.end: self.history["a"][self.end]}
        audit = {"candidates": [{"day": d, "reason": "气温资料不足"} for d in self.dates]}
        for refs in ([self.end], self.dates):
            choice = self.forecast(refs, self.dates)
            before = deepcopy(choice)
            curves = sd.same_coverage_curves(self.history, self.valid, {}, audit, choice)
            self.assertEqual(choice, before)
            self.assertEqual(set(curves), {(self.end,), (self.old,)} if len(refs) == 1 else {tuple(self.dates)})
            for picks, curve in curves.items():
                check = self.forecast(picks, self.dates)["predictions"]
                self.assertEqual(check.keys(), choice["predictions"].keys())
                self.assertEqual(curve, tuple(sum(map(Decimal, h)) for h in zip(*check.values(), strict=True)))
            report = stress.candidate_range(curves, refs)
            self.assertEqual(report["distinct_curves"], 1)
            self.assertEqual(Decimal(report["max_hourly_abs_sum_mwh"]), 0)

    def test_range_preserves_individual_substitution_but_excludes_low_coverage_shared_dates(self):
        other = self.old-7*DAY
        self.history["b"][other] = self.history["b"].pop(self.old)
        self.valid["b"] = {self.end, other}
        pool = [*self.dates, other]
        audit = {"candidates": [{"day": other, "reason": "负荷覆盖不足"}, {"day": self.old}, {"day": self.end}]}
        choice = self.forecast(self.dates, pool)
        curves = sd.same_coverage_curves(self.history, self.valid, {}, audit, choice)
        self.assertEqual(set(curves), {(self.end,), (self.old,), tuple(self.dates)})
        self.assertEqual(curves[tuple(self.dates)], (Decimal(20),)*24)
        self.assertEqual(curves[(self.old,)], (Decimal(24),)*24)
        limits = stress.candidate_range(curves, list(reversed(self.dates)))
        self.assertEqual(limits["distinct_curves"], 2)
        self.assertEqual(limits["maximum"], {"dates": [self.old], "mwh": "576"})
        self.assertEqual(Decimal(limits["max_hourly_abs_sum_mwh"]), 96)

    def run_cases(self):
        base = self.forecast([self.end], self.dates)
        original = deepcopy((base, self.issued, self.dates))
        result = stress.evaluate(base, self.day, self.dates, self.masses, self.issued, self.rank, self.forecast)
        self.assertEqual(original, (base, self.issued, self.dates))
        return result["scenarios"]

    def test_temperature_and_omission_detect_offsetting_users(self):
        cold, warm, omit = self.run_cases()
        self.assertFalse(cold["changed"])
        self.assertEqual(warm["reference_dates"], [self.old, self.end])
        self.assertEqual(omit["reference_dates"], [self.old])
        for s, gross in [(warm, ".2"), (omit, ".4")]:
            self.assertEqual(Decimal(s["hourly_gap"]), 0)
            self.assertEqual(Decimal(s["offset_gap"]), Decimal(gross))
            self.assertEqual(s["status"], "ready")
            self.assertEqual(Decimal(s["cancelled_share"]), 1)

    def test_removed_date_cannot_supply_a_replacement(self):
        self.valid["c"] = {self.end}
        self.history["c"] = {self.end: self.history["a"][self.end]}
        self.masses.update({str(i): 1 for i in range(18)}, c=1)
        for u in map(str, range(18)):
            self.history[u] = self.history["b"]
            self.valid[u] = set(self.dates)
        omit = self.run_cases()[-1]
        self.assertEqual((omit["lost"], omit["users"], omit["fallback_users"]), (["c"], 20, 0))
        self.assertIn("覆盖名单变化", omit["reasons"][-1])

    def test_missing_weather_and_no_alternative_do_not_pass(self):
        self.issued.clear()
        self.dates = [self.end]
        cold, warm, omit = self.run_cases()
        self.assertEqual([s["status"] for s in (cold, warm, omit)], ["review", "review", "unavailable"])
        self.assertNotIn("hourly_gap", omit)

    def test_recent_support_requires_complete_settlement_on_visible_dates(self):
        old = self.end-7*DAY
        edge = self.end-6*DAY
        choice = {"predictions": {"a": ["0"]*24, "b": ["2"]*24}, "missing": {"c": "缺样"},
                  "reference_dates": [self.end-8*DAY], "sample_fallbacks": {"a": [old], "b": [old]}}
        history = {"a": {old: {}, edge: {"source_record_status": "PARTIAL"}, self.end: {}},
                   "b": {old: {}, edge: {}}}
        valid = {u: set(rows) for u, rows in history.items()}
        report = stress.coverage(choice, history, valid, {self.end}, self.day, self.end)
        self.assertEqual((report["recent_users"], report["missing_users"]), (1, 1))
        self.assertEqual(set(report["stale"]), {"a"})
        self.assertEqual(report["stale"]["a"]["used_dates"], [str(old)])
        self.assertTrue(report["stale"]["a"]["all_zero"])
        history["a"][edge] = {"amounts": [Decimal(0)]*24}
        self.assertFalse(stress.coverage(choice, history, valid, {self.end}, self.day, self.end)["stale"])

    def test_masking_latest_recomputes_weights_and_never_uses_hidden_fills(self):
        cities = {str(i): "C" for i in range(20)}
        calendar = dict.fromkeys(self.dates, "工")
        history = {u: deepcopy(self.history["a"]) for u in cities}
        del history["0"][self.old]
        history["0"][self.end]["amounts"] = [Decimal(1000)]*24

        def masked():
            return sd.without_latest("hainan", self.day, self.end, "工", calendar, cities,
                                     history, {}, self.observed, self.issued)

        prior, audit, end = masked()
        self.assertEqual((end, prior["reference_dates"]), (self.old, [self.old]))
        self.assertEqual(set(prior["missing"]), {"0"})
        self.assertFalse(prior["sample_fallbacks"])
        self.assertEqual(audit["candidates"][0]["share"], 1.)
        before = deepcopy((prior, audit, end))
        for rows in history.values():
            del rows[self.end]
        self.assertEqual(masked(), before)
        with self.assertRaisesRegex(sd.decision.NoReference, "遮挡后"):
            calendar[self.old] = "六"
            masked()

    def test_masking_only_observed_day_cannot_prove_stability(self):
        with self.assertRaisesRegex(sd.decision.NoReference, "完整实绩"):
            sd.without_latest("hainan", self.day, self.end, "工", {self.end: "工"}, {"a": "C"},
                              {"a": {self.end: self.history["a"][self.end]}}, {}, self.observed, self.issued)

    def test_settlement_separates_coverage_fills_and_numerically_unchanged_users(self):
        prior = {"reference_dates": self.dates, "sample_fallbacks": {"a": [self.old-DAY]},
                 "predictions": {"a": ["1"]*24, "b": ["2"]*24}}
        current = {"reference_dates": self.dates[::-1], "sample_fallbacks": {},
                   "predictions": {"a": ["1.00"]*24, "c": ["4"]*24}}
        audit = {"weather_used": True, "lag": False}
        row = stress.settlement(prior, current, audit, audit, self.old, {"a": 1, "b": 1, "c": 1},
                                lambda _: self.fail("未发生实际调量"))
        self.assertEqual((row["status"], row["changed"], row["changed_users"]), ("review", False, 0))
        self.assertEqual(row["fallback_changes"], ["a"])
        self.assertEqual((row["impact"]["lost"], row["impact"]["gained"]), (["b"], ["c"]))
        self.assertEqual(Decimal(row["impact"]["change_mwh"]), 0)

    def test_settlement_group_vote_is_on_the_common_forecast_roster(self):
        users = list("abcde")
        prior = {"reference_dates": [self.old], "sample_fallbacks": {},
                 "predictions": {u: ["100"]*24 for u in users}}
        current = {"reference_dates": [self.end], "sample_fallbacks": {},
                   "predictions": {u: ["101"]+["100"]*23 for u in users}}
        prior["predictions"]["removed"] = ["2"]*24
        def bands(common):
            self.assertEqual(common, users)
            return dict.fromkeys(common, "low")

        audit = {"weather_used": True, "lag": False}
        row = stress.settlement(prior, current, audit, audit, self.old, dict.fromkeys(users+["removed"], 1), bands)
        self.assertEqual((row["changed"], row["status"], row["changed_users"]), (True, "review", 5))
        alert, = row["alerts"]
        self.assertEqual((alert["kind"], alert["band"], alert["hour"], alert["up"]), ("broad", "low", 0, 5))
        self.assertEqual(Decimal(alert["net"]), 5)
        current["predictions"]["a"][0] = "110"
        row = stress.settlement(prior, current, audit, audit, self.old, dict.fromkeys(users+["removed"], 1), bands)
        self.assertEqual(row["alerts"][0]["kind"], "concentrated")

    def bounds(self):
        audit = self.rank(self.dates, self.issued)
        return stress.temperature_bounds(self.day, self.dates, self.issued, self.observed, audit, self.rank)

    def test_opposing_period_errors_trigger_a_switch_missed_by_parallel_shifts(self):
        self.observed["C"][self.old] = [23.9, 20.1, 23.9, 20.1]
        original = deepcopy(self.issued)
        cold, warm, _ = self.run_cases()
        self.assertFalse(cold["changed"] or warm["changed"])
        bounds = self.bounds()
        self.assertEqual(bounds["status"], "switch")
        self.assertEqual(bounds["stable_c"], [.1, .25, .5])
        self.assertEqual(bounds["offsets_c"], {"C": [1., -1., 1., -1.]})
        self.assertEqual(set(bounds["reference_dates"]), set(self.dates))
        self.assertEqual(self.issued, original)

    def test_dual_selection_can_be_displaced_by_a_third_day_before_losing_the_second(self):
        third = self.old-7*DAY
        self.observed["C"].update({self.old: [22]*4, third: [22.5]*4, third-DAY: [19]*4})
        self.dates.append(third)
        for dates in self.valid.values():
            dates.add(third)
        # Equal lead temperatures keep the two winners together. A sufficiently
        # close third day can nevertheless displace one of them.
        audit = self.rank(self.dates, self.issued)
        self.assertEqual(audit["choices"]["similar"], [self.end, self.old])
        result = self.bounds()
        self.assertEqual(result["status"], "switch")
        self.assertIn(third, result["reference_dates"])

    def test_certification_requires_weather_alternatives_and_strict_margins(self):
        self.observed["C"][self.old] = [33]*4
        self.assertEqual(self.bounds(), {"status": "invariant", "stable_c": [.1, .25, .5, 1.]})
        self.dates.pop()
        self.assertEqual(self.bounds()["status"], "no_alternative")
        self.issued = {}
        self.assertEqual(self.bounds()["status"], "no_weather")

    def test_boundary_is_not_certified_even_when_original_tie_break_holds(self):
        self.dates[1] = self.end-14*DAY
        for dates in self.valid.values():
            dates.add(self.dates[1])
        self.observed["C"][self.dates[1]] = [22]*4
        self.observed["C"][self.dates[1]-DAY] = [19]*4
        self.assertEqual(self.bounds()["status"], "boundary")

    def test_opposite_cities_preserve_lag_and_cross_nonlinear_temperature_breaks(self):
        self.issued["D"] = deepcopy(self.issued["C"])
        self.observed["D"] = deepcopy(self.observed["C"])
        for city, t, other in (("C", 23.9, 25.4), ("D", 18.1, 16.6)):
            self.issued[city][self.day]["blocks"] = [t]*4
            self.observed[city][self.end] = [t]*4
            self.observed[city][self.old] = [other]*4

        def rerank(pool, weather):
            for city in weather:
                self.assertEqual(weather[city][self.day-DAY], self.issued[city][self.day-DAY])
            return sd.rank(self.day, self.end, pool, self.masses, {"a": "C", "b": "D"},
                           self.valid, self.observed, weather)

        audit = rerank(self.dates, self.issued)
        result = stress.temperature_bounds(self.day, self.dates, self.issued, self.observed, audit, rerank)
        self.assertEqual(result["status"], "switch")
        self.assertEqual(result["offsets_c"], {"C": [1.]*4, "D": [-1.]*4})
        for sign in (-1, 1):
            test = rerank(self.dates, stress.shift(self.issued, self.day, sign))
            self.assertEqual(test["choices"], audit["choices"])
