import json
from contextlib import nullcontext
from datetime import date, datetime
from unittest import TestCase
from unittest.mock import patch

from src.hainan_readiness import SyncRequired
from src.modeling import diagnostics
from src.modeling import similar_days
from src.modeling import similar_decision as decision
from src.modeling.load_patterns import DAY


class DecisionTests(TestCase):
    def setUp(self):
        self.day = date(2026, 12, 15)
        self.end = self.day-6*DAY
        self.dates = [self.end, self.end-7*DAY, self.end-14*DAY]
        self.issued = {"C": {self.day: {"blocks": [22]*4}, self.day-DAY: {"blocks": [22]*4}}}
        self.observed = {"C": {d-i*DAY: [22]*4 for d in self.dates for i in (0, 1)}}

    def pack(self):
        audit = similar_days.rank(self.day, self.end, self.dates, {"U": 1}, {"U": "C"}, {"U": self.dates},
                                  self.observed, self.issued)
        results = {k: {"reference_dates": v, "sample_fallbacks": {}, "missing": {}, "predictions": {"U": ["10"]*24}}
                   for k, v in audit["choices"].items()}
        return {"origin": {"day": str(self.day), "cutoff": "2026-12-13T16:01:00+00:00", "last": str(self.end)},
                "members": 1, "quarantined_dates": [], "audit": audit, "results": results}

    def test_explanation_from_live_and_frozen_inputs_agrees(self):
        pack = self.pack()
        expected = json.loads(json.dumps(similar_days.recommendation(pack), default=str))
        self.assertEqual(expected, similar_days.recommendation(json.loads(json.dumps(pack, default=str))))
        d = expected["decision"]
        self.assertEqual((d["status"], d["settlement_lag_days"], d["lead_days"]), ("ready", 5, 1))
        self.assertEqual([r["weight"] for r in d["candidates"]], [.5, .5, 0])
        self.assertIn("仅取前两名", d["candidates"][2]["explanation"])
        self.assertEqual(d["reasons"], [])

    def test_multi_day_pair_is_not_counted_as_day_ahead(self):
        origin = {"day": "2026-12-15", "last": "2026-12-07", "cutoff": "2026-12-10T17:19:00+00:00"}
        self.assertEqual(decision.horizons(origin), {"lead_days": 4, "settlement_lag_days": 4,
                                                    "last_to_delivery_days": 8})

    def test_calendar_context_separates_delivery_from_both_references(self):
        origin = {"day": "2026-02-24", "cutoff": "2026-02-23T21:00:00+08:00"}
        refs = [date(2026, 2, 14), "2026-02-08"]
        result = decision.calendar_context(origin, refs, date(2026, 2, 18))
        self.assertIsNone(result["unobserved_week"])
        self.assertEqual([(e["role"], e["day"], e["event"], e.get("distance_days")) for e in result["events"]],
                         [("delivery", "2026-02-24", "after_break", 1),
                          ("reference", "2026-02-14", "weekend_work", None),
                          ("reference", "2026-02-14", "before_break", 1),
                          ("reference", "2026-02-08", "before_break", 7)])
        self.assertEqual(result["events"][0]["nearest_day_off"], "2026-02-23")
        self.assertEqual(result["events"][-1]["nearest_day_off"], "2026-02-15")

    def test_comparison_events_exclude_target_and_unused_weeks(self):
        origin = {"day": "2026-02-24", "cutoff": "2026-02-23T21:00:00+08:00"}
        peers = {"status": "compared", "dates": ["2026-02-14", "2026-02-06", "2026-01-30"]}
        events = decision.comparison_events(origin, peers, date(2026, 2, 18))
        self.assertEqual([(e["role"], e["day"], e["event"]) for e in events],
                         [("comparison", "2026-02-14", "weekend_work"), ("comparison", "2026-02-14", "before_break")])
        peers["status"] = "insufficient_coverage"
        self.assertEqual(decision.comparison_events(origin, peers, date(2026, 2, 18)), [])

    def test_calendar_context_excludes_unpublished_short_or_distant_breaks(self):
        for day, cutoff in [("2026-02-13", "2025-11-04"), ("2026-02-07", "2026-02-06"),
                            ("2026-04-30", "2026-04-29")]:
            origin = {"day": day, "cutoff": cutoff+"T21:00:00+08:00"}
            self.assertIsNone(decision.calendar_context(origin, [], date.fromisoformat(day)-6*DAY))

    def test_unobserved_week_uses_load_date_and_requires_a_matching_weekday_type(self):
        origin = {"day": "2026-11-21", "cutoff": "2026-11-20T21:00:00+08:00"}
        context = decision.calendar_context(origin, ["2026-11-07"], date(2026, 11, 12))
        self.assertEqual(context["unobserved_week"], "2026-11-14")
        self.assertIsNone(decision.calendar_context(origin, ["2026-11-07"], date(2026, 11, 14)))
        origin.update(day="2026-05-16", cutoff="2026-05-15T21:00:00+08:00")
        self.assertIsNone(decision.calendar_context(origin, [], date(2026, 5, 7)))

    def test_calendar_context_does_not_reselect_or_change_release(self):
        pack = self.pack()
        pack["origin"]["day"] = "2026-12-19"
        before = similar_days.recommendation(pack)
        self.assertEqual(before["decision"]["calendar_context"]["unobserved_week"], "2026-12-12")
        self.assertEqual(before["reference_dates"], pack["results"]["similar"]["reference_dates"])
        self.assertEqual([r["code"] for r in before["decision"]["reasons"]], ["long_gap"])
        self.assertEqual(json.loads(json.dumps(before, default=str)),
                         similar_days.recommendation(json.loads(json.dumps(pack, default=str))))

    def test_ties_and_inclusive_second_boundary(self):
        rows = [{"day": d, "score": score, "age": (self.day-d).days, "today": 0., "previous": None}
                for d, score in zip(self.dates, [1., 1., 1.5])]
        ranking = decision.ordered(rows[::-1])
        audit = {"choices": {"similar": decision.selected(ranking)}, "candidates": rows}
        self.assertIn("同分", decision.explain_rows(audit, 1)[0]["explanation"])
        self.assertEqual(decision.selected(ranking[1:]), self.dates[1:])
        rows[-1]["score"] += 1e-5
        self.assertEqual(decision.selected(ranking[1:]), self.dates[1:2])

    def test_weather_fallback_not_confused_with_a_scored_winner(self):
        self.issued.clear()
        d = decision.explain(self.pack())
        self.assertEqual(d["selection_status"], "review")
        self.assertEqual(d["reasons"][0]["code"], "no_weather")
        self.assertEqual([r["weight"] for r in d["candidates"]], [1, 0, 0])
        self.assertIsNone(d["candidates"][0]["rank"])
        self.assertIn("退回", d["candidates"][0]["explanation"])

    def test_sparse_weather_and_old_day(self):
        self.issued["C"].pop(self.day-DAY)
        self.dates.append(self.end-29*DAY)
        self.observed["C"] = {self.dates[-1]: [28]*4}
        d = decision.explain(self.pack())
        self.assertEqual([r["code"] for r in d["reasons"]],
                         ["single_candidate", "no_previous", "thermal_gap", "old_reference"])
        self.assertIn("历史气温资料不齐", d["rationale"])
        self.assertEqual(d["candidates"][0]["thermal"], 10)

    def test_missing_roster_is_separate_from_date_quality(self):
        p = self.pack()
        p["members"] = 21
        for result in p["results"].values():
            result["predictions"] = {str(i): ["10"]*24 for i in range(20)}
            result["missing"]["M"] = "缺样"
        d = decision.explain(p)
        self.assertEqual((d["selection_status"], d["status"]), ("ready", "review"))
        self.assertEqual(d["reasons"][0]["code"], "missing")

    def test_direct_users_only_and_no_hourly_cancellation(self):
        p = self.pack()
        p["members"] = 3
        for k, user in (("similar", "a"), ("recent", "b")):
            r = p["results"][k]
            r["predictions"].update(a=["1000"]*24, b=["2000"]*24)
            r["sample_fallbacks"][user] = [self.dates[2]]
        p["results"]["similar"]["predictions"]["U"] = ["8", "12"]*12
        d = decision.explain(p)
        c = d["vs_recent"]
        self.assertEqual((c["users"], c["daily_change_mwh"], c["divergence"]), (1, "0", "0.2"))
        self.assertEqual((c["peak_hour"], c["peak_change_mwh"], c["hours_down"], c["hours_up"]), (0, "-2", 12, 12))
        self.assertEqual([r["code"] for r in d["reasons"]], ["thin_comparison", "load_gap"])

    def test_zero_base_and_no_overlap_cannot_pass(self):
        p = self.pack()
        p["results"]["recent"]["predictions"]["U"] = ["0"]*24
        self.assertEqual(decision.explain(p)["reasons"][0]["code"], "no_comparison")
        p["results"]["recent"]["predictions"].clear()
        self.assertEqual(decision.explain(p)["vs_recent"]["users"], 0)
        self.assertEqual(decision.explain(p)["selection_status"], "review")

    def test_thresholds_do_not_change_reference_dates(self):
        p = self.pack()
        p["results"]["similar"]["predictions"]["U"] = ["11"]*24
        self.assertEqual(decision.explain(p)["status"], "ready")
        p["origin"]["day"] = "2026-12-17"
        p["results"]["similar"]["predictions"]["U"] = ["11.01"]*24
        d = decision.explain(p)
        self.assertEqual([r["code"] for r in d["reasons"]], ["long_gap", "load_gap"])
        self.assertEqual(d["vs_recent"]["users_up"], 1)
        self.assertEqual(p["results"]["similar"]["reference_dates"], self.dates[:2])

    def test_stale_coverage_is_distinct_from_missing_and_selection_quality(self):
        pack = self.pack()
        pack["stability"] = {"flagged": 0, "coverage": {"stale": {"U": {}}}}
        result = decision.explain(pack)
        self.assertEqual((result["selection_status"], result["status"]), ("ready", "review"))
        self.assertEqual(result["missing_users"], 0)
        self.assertEqual(result["reasons"][0]["code"], "stale_coverage")

    def test_private_trial_curves_never_appear_in_recommendation(self):
        pack = self.pack()
        private = {"predictions": {"a": ["3"]*24}, "direct_users": ["a"]}
        self.assertEqual(similar_days.recommendation(pack),
                         similar_days.recommendation(dict(pack, runner_trial=private, peer_trial=private)))

    def test_hainan_live_diagnostics_need_sync_and_history_remains_readable(self):
        cutoff = datetime.fromisoformat("2026-12-14T12:00:00+08:00")
        with (
            patch.object(diagnostics.local_db, "local_connection", return_value="dsn"),
            patch.object(diagnostics, "read_snapshot", return_value=nullcontext()) as snapshot,
            patch.object(diagnostics, "datetime", wraps=datetime) as clock,
            patch.object(diagnostics, "require_synced",
                         side_effect=SyncRequired("尚未同步")) as gate,
            patch.object(similar_days, "build", return_value=self.pack()) as build,
            patch.object(diagnostics.pattern_inputs, "build", return_value="past") as patterns,
        ):
            clock.now.return_value = cutoff
            for endpoint in (diagnostics.recommend_days, diagnostics.load_patterns):
                with self.assertRaisesRegex(SyncRequired, "尚未同步"):
                    endpoint("hainan", "组", self.day, cutoff)
                gate.assert_called_once_with("dsn", cutoff=cutoff, through=self.day)
                gate.reset_mock()
            snapshot.assert_not_called()
            build.assert_not_called()
            patterns.assert_not_called()
            diagnostics.recommend_days("guangdong", "组", self.day, cutoff)
            clock.now.return_value = cutoff + 2 * DAY
            diagnostics.recommend_days("hainan", "组", self.day, cutoff)
            self.assertEqual(build.call_args.args[-1], cutoff)
            self.assertEqual(diagnostics.load_patterns("hainan", "组", self.day, cutoff), "past")
            gate.assert_not_called()

    def test_stability_warns_without_changing_forecast(self):
        pack = self.pack()
        before = similar_days.recommendation(pack)
        after = similar_days.recommendation({**pack, "stability": {"flagged": 1}})
        self.assertEqual(after["decision"]["selection_status"], "review")
        self.assertEqual(after["decision"]["reasons"][0]["code"], "sensitivity")
        for key in ("reference_dates", "subtotal_hours", "covered"):
            self.assertEqual(before[key], after[key])

    def test_coverage_failure_preserves_detail_and_no_prediction(self):
        audit = similar_days.rank(self.day, self.end, self.dates, {"U": 1}, {"U": "C"}, {"U": set()}, {}, {})
        rows = decision.explain_rows(audit, 1)
        self.assertIn("户数、近期电量", rows[0]["explanation"])
        exc = decision.NoReference("coverage", "无法选日", rows, [self.end-DAY])
        with (patch.object(diagnostics.local_db, "local_connection"), patch.object(diagnostics, "read_snapshot", return_value=nullcontext()),
              patch.object(similar_days, "build", side_effect=exc)):
            response = diagnostics.recommend_days("hainan", "组", self.day, datetime.fromisoformat("2026-12-14T00:00+08:00"))
        data = json.loads(json.dumps(response, default=str))
        self.assertEqual((data["detail"], data["decision"]["status"]), ( "无法选日", "unavailable"))
        self.assertNotIn("subtotal_hours", data)
        self.assertEqual(data["decision"]["quarantined_dates"], [str(self.end-DAY)])

    def test_delivery_gap_uses_valid_load_end_and_preserves_source_clock(self):
        self.dates = self.dates[1:]
        pack = self.pack()
        pack["origin"]["day"] = "2026-12-16"
        pack["quarantined_dates"] = [self.end]
        result = decision.explain(pack)
        self.assertFalse(result["load_date_verified"])
        self.assertEqual(result["last_to_delivery_days"], 7)
        self.assertEqual(result["load_to_delivery_days"], 8)
        self.assertIn("long_gap", [r["code"] for r in result["reasons"]])
        pack["load_through"] = str(self.end-2*DAY)
        result = decision.explain(pack)
        self.assertTrue(result["load_date_verified"])
        self.assertEqual((result["load_to_delivery_days"], result["load_lag_days"]), (9, 7))
        for bad in (self.end, self.end+DAY):
            with self.assertRaisesRegex(ValueError, "已隔离"):
                decision.explain(dict(pack, load_through=str(bad)))

    def test_actual_forecast_update_risk_is_not_hidden_by_a_stable_current_pair(self):
        pack = self.pack()
        pack["forecast_update"] = {"status": "review", "impact": {"reasons": ["覆盖变化"]}}
        result = decision.explain(pack)
        self.assertEqual(result["selection_status"], "review")
        self.assertEqual([r["code"] for r in result["reasons"]], ["forecast_update"])

    def test_older_fallback_does_not_change_the_shared_selection_or_impute(self):
        p = self.pack()
        for result in p["results"].values():
            result["predictions"].update({str(i): ["5"]*24 for i in range(19)})
        p["members"] = 20
        choice = p["results"]["similar"]
        choice["sample_fallbacks"] = {"U": [self.end-28*DAY]}
        self.assertNotIn("old_fallbacks", decision.explain(p))
        old = str(self.end-29*DAY)
        choice["sample_fallbacks"] = {"U": [old]}
        result = decision.explain(p)
        self.assertEqual(result["selection_status"], "ready")
        self.assertEqual(result["old_fallbacks"], {"U": [old]})
        self.assertEqual(result["reasons"][0]["code"], "old_fallback")
        self.assertEqual(choice["predictions"]["U"], ["10"]*24)

    def test_switch_decomposes_coverage_and_single_customer_reversals(self):
        def hours(x):
            return [str(x)]+["0"]*23

        p = self.pack()
        p["results"]["previous_weather"] = {"predictions": {"A": hours(15), "B": hours(0), "C": hours(2)}}
        p["results"]["similar"]["predictions"] = {"A": hours(1), "B": hours(3), "D": hours(14)}
        impact = {"gained": ["D"], "lost": ["C"], "change_mwh": "-11", "hourly_change_mwh": hours(-11)}
        p["forecast_update"] = {"changed": True, "impact": impact}
        e = decision.switch_effect(p)
        self.assertEqual((e["common_change_mwh"], e["subtotal_change_mwh"]), ("-11", "1"))
        self.assertTrue(e["coverage_reversal"])
        self.assertEqual(e["direction_drivers"], [{"user_code": "A", "change_mwh": "-14", "others_mwh": "3"}])
        self.assertEqual(e["absolute_error_bound_mwh"], "11")
        impact["gained"] = []
        with self.assertRaisesRegex(ValueError, "增减户"):
            decision.switch_effect(p)
