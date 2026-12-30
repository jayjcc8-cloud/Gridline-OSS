import json
from copy import deepcopy
from datetime import date
from decimal import Decimal
from unittest import TestCase

from src.modeling import similar_days as sd
from src.modeling import similar_profile as sp
from src.modeling.load_patterns import DAY


class ProfileRankingTests(TestCase):
    def setUp(self):
        self.day = date(2026, 12, 15)
        self.end = self.day-6*DAY
        self.days = [self.end-i*DAY for i in range(50)]
        self.calendar = dict.fromkeys(self.days, "工")
        self.forecast = {"C": {self.day: {"blocks": [22]*4}}}
        self.obs = {"C": {d: [16+(i*3 % 13), 22, 22, 22] for i, d in enumerate(self.days)}}
        self.history = {"a": {d: {"amounts": [Decimal(self.obs["C"][d][0])]*6+[Decimal(10)]*18,
                                  "record_status": "VALID"} for d in self.days}}
        self.valid = {"a": set(self.days)}
        self.mass = {"a": 312.}
        self.dates = self.days[:2]
        self.cities = {"a": "C"}

    def predict(self, refs):
        return sd.predict(self.history, self.valid, {}, refs, self.days)

    def run_trial(self, forecast=None):
        audit = sd.rank(self.day, self.end, self.dates, self.mass, self.cities,
                        self.valid, self.obs, self.forecast)
        base = self.predict(audit["choices"]["similar"])
        saved = deepcopy((base, audit))
        trial = sp.evaluate(self.day, self.end, audit, self.history, self.valid, self.mass, self.calendar,
                            self.cities, self.obs, self.forecast, base, forecast or self.predict)
        self.assertEqual(saved, (base, audit))
        return trial

    def test_observed_response_can_change_the_winner_before_averaging(self):
        a, b = self.dates
        self.obs["C"][a] = [23, 22, 22, 22]
        self.obs["C"][b] = [22, 23.5, 22, 22]
        self.history["a"][a]["amounts"][:6] = [Decimal(23)]*6
        self.history["a"][b]["amounts"][:6] = [Decimal(22)]*6
        trial = self.run_trial()
        self.assertEqual(trial["thermal_blocks"], 1)
        self.assertAlmostEqual(sum(trial["block_weights"]["C"]), 1)
        self.assertGreater(trial["block_weights"]["C"][0], .25)
        self.assertEqual(trial["original"][0], a)
        self.assertEqual(trial["variants"]["thermal"]["proposed"][0], b)
        self.assertNotIn("predictions", json.dumps(sp.summary(trial), default=str))
        self.assertNotIn("users", sp.summary(trial))

    def test_thermal_adjustment_crosses_two_day_threshold(self):
        a, b = self.dates
        self.obs["C"][a] = [23.8, 22, 22, 22]
        self.obs["C"][b] = [22]*4
        self.history["a"][a]["amounts"][:6] = [Decimal("23.8")]*6
        self.history["a"][b]["amounts"][:6] = [Decimal(22)]*6
        trial = self.run_trial()
        self.assertEqual(trial["original"], [b, a])
        self.assertEqual(trial["variants"]["thermal"]["reference_dates"], [b])
        self.assertEqual(trial["variants"]["thermal"]["predictions"], self.predict([b])["predictions"])

    def test_profile_preview_does_not_change_recommendation_or_expose_curves(self):
        from tests.test_similar_decision import DecisionTests
        case = DecisionTests()
        case.setUp()
        pack = case.pack()
        original = sd.recommendation(pack)
        preview = sd.recommendation(dict(pack, profile_trial=self.run_trial()))
        trial = preview.pop("profile_ranking")
        self.assertEqual(original, preview)
        self.assertEqual(trial["action"], "diagnostic_only")
        self.assertNotIn("users", trial)
        self.assertNotIn("predictions", json.dumps(trial, default=str))

    def test_holdout_respects_actual_delay_and_both_slope_signs(self):
        obs = self.obs["C"]
        curves = {d: [-obs[d][0]]*6+[1]*18 for d in self.days}
        response = sp._response(curves, self.calendar, obs, [22]*4, 6, 300)
        self.assertEqual(len(response), 1)
        self.assertLess(response[0]["slope_mwh_per_c"], 0)
        self.assertGreater(response[0]["boost"], 0)
        self.assertEqual(sp._response(curves, self.calendar, obs, [31]*4, 6, 300), [])
        self.assertEqual(sp._response(curves, self.calendar, obs, [22]*4, 40, 300), [])

    def test_profile_excludes_itself_other_kinds_and_sparse_users(self):
        curves = {d: [1.]*24 for d in self.days}
        curves[self.end] = [10.]*24
        other = self.days[1]
        values = sp._profile(curves, self.dates, "工", self.calendar, 24)
        self.assertEqual(values, {self.end: .125, other: -.125})
        self.calendar.update(dict.fromkeys(self.days[4:], "一"))
        self.assertEqual(sp._profile(curves, self.dates, "工", self.calendar, 24), {})

    def test_profile_changes_selected_dates_and_rejects_changed_coverage(self):
        a, b = self.dates
        self.obs["C"] = {d: [22]*4 for d in self.days}
        self.obs["C"][b] = [22.45]*4
        for d in self.days:
            self.history["a"][d]["amounts"] = [Decimal(1 if d == b else 10)]*24
        trial = self.run_trial()
        self.assertEqual(trial["original"], [a, b])
        self.assertEqual(trial["variants"]["combined"]["reference_dates"], [a])
        self.assertEqual(trial["variants"]["thermal"]["reference_dates"], [a, b])
        self.assertEqual(trial["thermal_users"], 0)
        fallback = self.run_trial(lambda _: {"predictions": {"other": ["1"]*24}})
        view = fallback["variants"]["combined"]
        self.assertEqual(view["reference_dates"], [a, b])
        self.assertEqual(view["status"], "coverage_fallback")

    def test_no_targets_or_edited_samples_in_evidence(self):
        expected = self.run_trial()
        self.valid["a"].add(self.day)
        self.history["a"][self.day] = {"amounts": [Decimal(9999)]*24}
        self.assertEqual(expected, self.run_trial())
        for d in self.days:
            self.history["a"][d]["sample_changes"] = ["edited"]
        no_data = self.run_trial()
        self.assertEqual((no_data["profile_users"], no_data["thermal_users"]), (0, 0))
        for variant in no_data["variants"].values():
            self.assertEqual(variant["reference_dates"], no_data["original"])

    def test_weather_missing_keeps_the_unscored_fallback(self):
        self.forecast.clear()
        trial = self.run_trial()
        self.assertEqual(trial["status"], "unavailable")
        self.assertFalse(trial["variants"])
