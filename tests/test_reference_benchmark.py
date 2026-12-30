"""Reference selection, leakage boundaries and the independent model submission contract."""

import gzip
import json
import unittest
from copy import deepcopy
from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from src.modeling import adaptive, direct_load, selection_replay
from src.modeling import reference_benchmark as bench
from src.modeling.load_patterns import DAY, calendar_plan, describe


class ReferenceSelection(unittest.TestCase):
    def setUp(self):
        self.end = date(2026, 12, 10)
        self.days = [self.end - i * DAY for i in range(84)]
        self.calendar = {d: "一工工工工六日"[d.weekday()] for d in self.days}
        self.curves = {d: [1.] * 24 for d in self.days}
        self.temp = {}

    def select(self, label="工", forecast=None):
        pattern = describe(self.curves, self.calendar, calendar_plan(self.calendar), self.end, {})
        return adaptive.select(self.curves, self.calendar, self.end, self.end + 5 * DAY, label,
                               pattern, self.temp, forecast)

    def test_cross_type_requires_similar_shape_and_old_dates_expire(self):
        result = self.select("日")
        self.assertTrue(result["borrowed"])
        self.assertAlmostEqual(sum(r["base"] for r in result["references"]), 1)
        for d in self.days:
            if self.calendar[d] == "日":
                self.curves[d] = [0.] * 12 + [2.] * 12
        sunday = self.select("日")
        self.assertFalse(sunday["borrowed"])
        self.assertEqual(len(sunday["references"]), 2)
        newest, older = sunday["references"]
        self.assertAlmostEqual(newest["base"], older["base"] * 2)
        for ref in sunday["references"]:
            del self.curves[ref["day"]]
        self.assertIn("reason", self.select("日"))
        self.assertIn("reason", self.select("法2"))
        self.assertIn("reason", self.select(None))

    def test_night_change_removes_older_samples_only_after_18(self):
        for d in self.days[:3]:
            self.curves[d] = [1.] * 18 + [1.5] * 6
        result = self.select()
        self.assertEqual(result["shift"], self.days[2])
        self.assertEqual(result["references"][-1]["changed"], 0)
        stages = result["stages"]
        self.assertEqual(stages["profile"][:18], stages["shift"][:18])
        self.assertLess(float(stages["profile"][18]), 1.5)
        self.assertEqual(stages["shift"][18:], ["1.50000000"] * 6)

    def test_change_without_new_sunday_keeps_shape_and_scales_only_level(self):
        for d in self.days:
            if self.calendar[d] == "日":
                self.curves[d] = [0.25] * 24
        for d in self.days[:4]:
            self.curves[d] = [1.6] * 24
        result = self.select("日")
        self.assertEqual(result["shift"], self.days[3])
        self.assertAlmostEqual(result["factor"], 1.6)
        self.assertEqual(result["stages"]["shift"], ["0.40000000"] * 24)
        del self.curves[self.days[1]]
        self.assertIsNone(self.select("日")["shift"])

    def test_local_temperature_response_abstains_or_clips_to_history(self):
        for i, d in enumerate(self.days):
            t = 20. if i % 2 else 28.
            self.temp[d] = [t] * 4
            self.curves[d] = [t / 25] * 24
        unadjusted = self.select()
        self.assertEqual(unadjusted["weather"], "unavailable")
        self.assertEqual(unadjusted["stages"]["shift"], unadjusted["stages"]["weather"])
        result = self.select(forecast={"blocks": [38] * 4})
        self.assertEqual(result["weather"], "applied")
        self.assertEqual(result["thermal"][0]["effective"], 28)
        self.assertGreater(float(result["stages"]["weather"][0]), float(result["stages"]["shift"][0]))
        self.assertEqual(result["stages"]["shift"], unadjusted["stages"]["shift"])

    def test_example_model_does_not_read_future_and_cache_holds_no_user_loads(self):
        cache = {}
        self.curves[self.end + DAY] = [999.] * 24
        def predict():
            return direct_load.predict(self.curves, self.calendar, self.end, "工", {}, None, cache)
        self.assertEqual(predict()["stages"]["direct"], ["1.00000000"] * 24)
        self.curves = {d: [3.] * 24 for d in self.days}
        self.assertEqual(predict()["stages"]["direct"], ["3.00000000"] * 24)
        self.assertEqual(len(cache), 1)


class FrozenEvaluation(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        def pair(level):
            return {"actual": ["2"] * 24, "shift": [level] * 24, "profile": [level] * 24, "weather": [level] * 24,
                    "borrowed": False, "shifted": False, "adjusted": False}
        self.day = "2026-12-09"
        self.data = {"common": ["A", "B"], "mode": "rolling", "market": "guangdong", "version": "test",
                     "revision": 20, "daily": {self.day: {"A": pair("1"), "B": pair("3")}},
                     "rows": [{"day": self.day, "target_kind": "工", "cutoff": "2026-12-08T21:00:00+08:00",
                               "excluded": {}}]}
        self.path = bench.save(self.data, self.root)
        request = json.loads((self.path / "request.json").read_text())
        self.assertNotIn("hours", request["rows"][0])
        self.assertNotIn("actual", str(request))
        request["model"] = "test-model"
        for row in request["rows"]:
            row["hours"] = ["2.5"] * 24
        self.request = request

    def test_cancellation_and_user_metrics_remain_distinct(self):
        result = bench.score(self.path, self.request)
        base, other = result["scores"][:2]
        self.assertEqual(Decimal(base["profile"]["absolute_mwh"]), 0)
        self.assertEqual(Decimal(base["gross"]), 48)
        self.assertEqual(Decimal(other["gross"]), 24)
        self.assertEqual(Decimal(other["profile"]["absolute_mwh"]), 24)
        self.assertEqual(other["wins"], 0)
        self.assertEqual(result["users"]["wins"], 2)
        self.assertEqual(result["by_kind"]["工"]["days"], 1)
        self.assertEqual(result["by_kind"]["法"], {"days":0, "scores":[]})
        self.assertEqual(Decimal(result["by_user"][0]["change_mwh"]), -12)
        self.assertEqual(self.path, bench.save(self.data, self.root))

    def test_frozen_baseline_changes_both_portfolio_and_household_comparisons(self):
        baseline = deepcopy(self.request)
        baseline["model"] = "automatic-days"
        result = bench.score(self.path, self.request, baseline=baseline)
        self.assertEqual(result["reference"], "baseline")
        self.assertEqual(result["baseline_model"], "automatic-days")
        self.assertEqual(result["scores"][1]["ties"], 1)
        self.assertEqual(result["users"]["ties"], 2)
        self.assertEqual(Decimal(result["scores"][2]["profile"]["absolute_mwh"]), 0)
        baseline["rows"].pop()
        with self.assertRaises(ValueError):
            bench.score(self.path, self.request, baseline=baseline)

    def test_challenger_cannot_drop_or_duplicate_users_or_change_cutoff(self):
        for change in (lambda r:r.pop(), lambda r:r.append(r[0]), lambda r:r[0].update(cutoff="later"),
                       lambda r:r[0]["hours"].pop(), lambda r:r[0]["hours"].__setitem__(7,"NaN"),
                       lambda r:r[0]["hours"].__setitem__(7,None)):
            challenge = deepcopy(self.request)
            change(challenge["rows"])
            with self.assertRaises(ValueError):
                bench.score(self.path, challenge)
        with self.assertRaises(ValueError):
            bench.score(self.path, self.request | {"benchmark_id":"wrong"})
        with self.assertRaises(ValueError):
            bench.score(self.path, self.request | {"unit":"kWh"})

    def test_snapshot_change_rejected_and_corrected_fact_reenters(self):
        with gzip.open(self.path / "reference.json.gz", "wt") as stream:
            json.dump({**self.data, "revision": 21}, stream)
        with self.assertRaisesRegex(ValueError, "指纹"):
            bench.score(self.path, self.request)
        fact = {"amounts":[Decimal(1)] * 24, "record_status":"VALID"}
        fact["amounts"][15] = Decimal("-4949.62")
        trial = {"meter_scope":"test", "rows":[{"user_code":"A", "scope_issue":None, "selection":{
            "stages":{"shift":["1"] * 24}, "borrowed":False, "shift":None, "weather":"weak"}}]}
        def pair():
            return selection_replay._pair("guangdong", date.fromisoformat(self.day), None, trial, {"A":fact})
        self.assertEqual(pair()[1], {"A":"export"})
        fact["amounts"][15] = Decimal("-0.02")
        self.assertEqual(pair()[0]["A"]["actual"][15], "-0.02")

    def test_experiment_rejects_non_reproducible_raw_model(self):
        original, stamp = bench.load(self.path)
        curves = {self.day: {u:["2"]*24 for u in original["common"]}}
        request = bench.submission(original, stamp, direct_load.VERSION, curves)
        request["rows"][0]["hours"] = ["3"] * 24
        (self.path/"example.json").write_text(json.dumps(request))
        with self.assertRaisesRegex(ValueError,"未复现"):
            bench._ridge_scores(self.path, self.root, original, stamp, {("raw","direct"):curves})
        self.assertFalse((self.root/"raw_direct.json").exists())


class PreparedRidge(unittest.TestCase):
    def test_normalization_reverses_before_rounding_and_quality_changes_the_fit(self):
        end = date(2026,12,5)
        days = [end-i*DAY for i in range(42)]
        calendar = {d:"工" for d in days}
        samples = {d:[1.]*24 for d in days}
        samples[end][0] = 10.
        cache = {}
        weights = dict.fromkeys(days, 1.)
        def fit(samples, **kw):
            return direct_load.predict(samples, calendar, end, "工", {}, None, cache, **kw)["stages"]["direct"]
        original = fit(samples)
        normalized = {d:[v/7 for v in c] for d,c in samples.items()}
        self.assertEqual(fit(normalized, quality=weights, scale=7), original)
        weights[end] = .25
        weighted = fit(normalized, quality=weights, scale=7)
        self.assertLess(float(weighted[0]),float(original[0]))
        self.assertEqual(weighted[1:],original[1:])
        self.assertEqual(fit(samples),original)
        weights[end] = 0
        with self.assertRaisesRegex(ValueError,"权重"):
            fit(samples,quality=weights)

    def test_weather_and_calendar_share_the_same_fit_days(self):
        end = date(2026,12,5)
        days = [end-i*DAY for i in range(44)]
        calendar = {d:"工" for d in days}
        temps = {d:[18.+i%12]*4 for i,d in enumerate(days[:40])}
        samples = {d:[temps[d][0] if d in temps else 999.]*24 for d in days}
        model = direct_load.predict(samples, calendar, end, "工", temps, {"blocks":[29]*4}, {},
                                    quality=dict.fromkeys(days,1.))
        self.assertEqual(model["days"],40)
        self.assertTrue(model["weather"])
        self.assertLess(float(model["stages"]["calendar"][0]), 26)
        self.assertGreater(float(model["stages"]["direct"][0]),26)
