from copy import deepcopy
from datetime import date
from unittest import TestCase

from src.modeling import similar_days, similar_temperature
from src.modeling.load_patterns import DAY


class TemperatureChangeTest(TestCase):
    def setUp(self):
        self.day = date(2026, 11, 12)
        self.first, self.second = self.day-7*DAY, self.day-9*DAY
        self.observed = {"a": {self.first: [28]*4, self.first-DAY: [23]*4,
                               self.second: [28]*4, self.second-DAY: [20]*4}}
        record = {"model": "gfs", "source_version": "1", "issued_at": "2026-11-10T06:00:00Z"}
        self.issued = {"a": {self.day: {**record, "blocks": [30]*4},
                             self.day-DAY: {**record, "blocks": [24]*4}}}

    def rank(self):
        days = [self.first, self.second]
        return similar_days.rank(self.day, self.first, days, dict.fromkeys(self.issued, 1),
                                 {c: c for c in self.issued}, dict.fromkeys(self.issued, days),
                                 self.observed, self.issued)

    def evaluate(self, audit):
        return similar_temperature.evaluate(self.day, audit, self.observed, self.issued)

    def test_pair_check_uses_issued_blocks_and_preserves_membership(self):
        self.observed["a"][self.second] = [33]*4
        audit = self.rank()
        before = deepcopy(audit)
        base = {"reference_dates": [self.first], "predictions": {"x": [1]*24}}

        def check(predictions):
            return similar_temperature.pair_check(self.day, audit, self.observed, self.issued,
                                                  base, lambda dates: predictions)

        report = check(base["predictions"])
        self.assertEqual(report["trial"], (self.first, self.second))
        self.assertEqual(report["action"], "diagnostic_only")
        self.assertEqual(report["original_score"], 3.25)
        self.assertAlmostEqual(report["best_score"], .75 + .25*2.5 + 1/28)
        self.observed["a"][self.day] = [99]*4
        self.assertEqual(check(base["predictions"]), report)
        blocked = check({"y": [0]*24})
        self.assertEqual((blocked["status"], blocked["lost"], blocked["gained"]), ("coverage", 1, 1))
        self.assertEqual(blocked["trial"], (self.first,))
        self.assertEqual(audit, before)
        self.assertEqual(base["reference_dates"], [self.first])

    def test_pair_check_does_not_cancel_cold_and_hot_departures(self):
        self.observed["a"][self.first] = [16]*4
        self.observed["a"][self.second] = [26]*4
        self.issued["a"] = {self.day: {"blocks": [21]*4}}
        audit = self.rank()
        base = {"reference_dates": audit["choices"]["similar"], "predictions": {"x": [1]*24}}
        report = similar_temperature.pair_check(self.day, audit, self.observed, self.issued, base, None)
        self.assertEqual(report["trial"], (self.first, self.second))
        self.assertAlmostEqual(report["best_score"], 4 + 1/28)
        audit["weather_used"] = False
        result = similar_temperature.pair_check(self.day, audit, {}, {}, base, None)
        self.assertEqual(result["status"], "unavailable")

    def test_signed_index_change_preserves_original_and_ignores_future_observation(self):
        audit = self.rank()
        original = deepcopy(audit)
        report = self.evaluate(audit)
        self.assertEqual(audit, original)
        self.assertEqual(audit["choices"]["similar"], [self.first])
        self.assertEqual(report["reference_dates"], [self.second])
        self.assertEqual(report["vintage"], "same_run")
        self.assertEqual([v["trend_distance"] for v in report["scores"]], [0, 3])
        self.assertEqual(report["outside_hours"], [0, 6, 12, 18])
        self.assertEqual(report["mismatch_c"], 1)
        self.assertFalse(report["mismatch"])
        self.assertTrue(report["large_change"])
        self.observed["a"][self.day] = [0]*4
        self.assertEqual(self.evaluate(audit), report)

    def test_opposing_cities_and_reference_days_do_not_cancel(self):
        self.issued["b"] = deepcopy(self.issued["a"])
        self.issued["a"][self.day]["blocks"] = [26]*4
        self.issued["b"][self.day]["blocks"] = [22]*4
        for city, current in (("a", 26), ("b", 22)):
            first, second = (22, 26) if city == "a" else (26, 22)
            self.observed[city] = {self.first: [current]*4, self.second: [current]*4,
                                   self.first-DAY: [first]*4, self.second-DAY: [second]*4}
        audit = self.rank()
        self.assertEqual(len(audit["choices"]["similar"]), 2)
        report = self.evaluate(audit)
        self.assertEqual(report["blocks"][0]["change_c"], 0)
        self.assertEqual(report["magnitude_c"], 2)
        self.assertEqual(report["mismatch_c"], 2)
        self.assertTrue(report["mismatch"])
        for v in self.issued["b"].values():
            v["source_version"] = "2"
        self.assertEqual(self.evaluate(audit)["vintage"], "mixed")

    def test_insufficient_and_mixed_inputs(self):
        yesterday = self.issued["a"][self.day-DAY]
        yesterday["issued_at"] = "2026-11-10T00:00:00Z"
        report = self.evaluate(self.rank())
        self.assertEqual(report["vintage"], "mixed")
        self.assertIn("warning", report)
        del yesterday["model"]
        self.assertEqual(self.evaluate(self.rank())["vintage"], "unknown")
        del self.issued["a"][self.day-DAY]
        report = self.evaluate(self.rank())
        self.assertEqual(report["status"], "no_previous")
        self.assertTrue(report["outside"])
        self.assertNotIn("reference_dates", report)
        self.assertIsNone(report["blocks"][0]["mismatch_c"])
        self.issued["a"].clear()
        self.assertEqual(self.evaluate(self.rank()), {"status": "no_weather"})

    def test_rejects_changed_selection_and_nonhistorical_candidates(self):
        audit = self.rank()
        audit["choices"]["similar"] = [self.second]
        with self.assertRaises(ValueError):
            self.evaluate(audit)
        audit = self.rank()
        audit["candidates"][1]["day"] = self.day
        with self.assertRaises(ValueError):
            self.evaluate(audit)
