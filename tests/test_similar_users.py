from datetime import date
from decimal import Decimal
from unittest import TestCase

from src.modeling import similar_users as model
from src.modeling.load_patterns import DAY


def curve(n):
    return [Decimal(n)]*24


class SimilarUsersTests(TestCase):
    def setUp(self):
        self.end = date(2026, 12, 9)
        self.day = self.end+6*DAY
        self.refs = [self.end-7*DAY, self.end-9*DAY]
        self.calendar = {self.end-i*DAY: "工" for i in range(49)}
        self.data = {d: curve(10) for d in self.calendar}
        self.data[self.refs[1]] = curve(30)

    def forecast(self, quarantine=None):
        choice = {"reference_dates": self.refs, "predictions": {"a": ["20"]*24, "b": ["6"]*24},
                  "missing": {"c": "缺样"}, "sample_fallbacks": {"b": [self.end]}}
        result = model.forecast(choice, {"a": {d: {"amounts": c} for d, c in self.data.items()}},
                                {"a": set(self.data), "b": set(), "c": set()}, quarantine or set(),
                                self.calendar, self.day, self.end, {"a": "C"}, {}, {})
        self.assertEqual(choice["predictions"]["a"], ["20"]*24)
        self.assertEqual(result["predictions"]["b"], ["6"]*24)
        self.assertNotIn("c", result["predictions"])
        return result

    def test_independent_support_changes_only_direct_users_and_reverses(self):
        result = self.forecast()
        self.assertEqual(result["users"]["a"]["first_pct"], [60]*4)
        self.assertEqual(result["predictions"]["a"], ["18"]*24)
        self.assertEqual(result["subtotal_hours"], ["24"]*24)
        self.refs.reverse()
        rev = self.forecast()
        self.assertEqual(rev["users"]["a"]["first_pct"], [40]*4)
        self.assertEqual(rev["predictions"], result["predictions"])

    def test_stale_mixed_and_quarantined_evidence(self):
        self.data[self.end] = curve(25)
        self.assertEqual(self.forecast()["users"]["a"]["reason"], "mixed")
        self.assertEqual(self.forecast({self.end})["users"]["a"]["reason"], "level_support")
        self.day = self.end+8*DAY
        self.assertEqual(self.forecast()["users"]["a"]["reason"], "stale")
        with self.assertRaisesRegex(ValueError, "参考日"):
            self.forecast({self.refs[0]})

    def test_ref_dates_and_wrong_kinds_never_confirm_themselves(self):
        self.data = {d: self.data[d] for d in [*self.refs, self.end, self.end-DAY, self.end-2*DAY]}
        self.calendar[self.end-2*DAY] = "六"
        result = self.forecast()["users"]["a"]
        self.assertEqual((result["reason"], len(result["checks"])), ("sparse", 2))
        self.assertEqual(result["first_pct"], [50]*4)

    def test_low_variability_and_signed_curves_keep_equal_weights(self):
        for left, right, expected in [(10, 10, "low"), (-3, 8, "signed")]:
            self.data[self.refs[0]], self.data[self.refs[1]] = curve(left), curve(right)
            row = model.classify(self.data, self.calendar, self.refs, self.day, self.end, "C", {}, {})
            self.assertEqual((row["reason"], row["first_pct"]), (expected, [50]*4))

    def test_temperature_support_direction_and_no_extrapolation(self):
        observed = {d: [18+i%11]*4 for i, d in enumerate(self.data)}
        observed[self.refs[0]], observed[self.refs[1]] = [19]*4, [27]*4
        samples = {d: curve(t[0]) for d, t in observed.items()}
        key, steps, audit = model.weather_evidence(samples, self.calendar, self.refs, observed,
                                                   {"blocks": [19, 27, 23, 33]})
        self.assertEqual((key, steps), ("thermal", [1, -1, 0, 0]))
        self.assertEqual(audit["blocks"][3]["reason"], "outside_support")
        samples[self.refs[0]] = curve(30)
        _, steps, evidence = model.weather_evidence(samples, self.calendar, self.refs, observed, {"blocks": [19]*4})
        self.assertEqual(steps, [0]*4)
        self.assertEqual(evidence["blocks"][0]["reason"], "direction_conflict")
        self.assertEqual(audit["blocks"][0]["gain"], evidence["blocks"][0]["gain"])
        self.assertEqual(model.weather_evidence(samples, self.calendar, self.refs, observed, None)[0], "missing_weather")

    def test_same_direction_shrinks_by_city_and_block(self):
        profiles = {u: {"first_pct": [60, 50, 40, 50], "city": "a" if u < 5 else "b", "reason": "thermal"}
                    for u in range(8)}
        samples = {u: (curve(12), curve(10)) for u in profiles}
        votes = model.damp(profiles, samples)
        self.assertEqual(sum(v["vote"] for v in votes), 2)
        self.assertEqual(profiles[0]["first_pct"], [55, 50, 45, 50])
        self.assertEqual(profiles[5]["first_pct"], [60, 50, 40, 50])

    def test_single_day_and_wrong_baseline(self):
        self.data[self.refs[0]] = curve(11)
        with self.assertRaisesRegex(ValueError, "等权"):
            self.forecast()
        self.refs.pop()
        result = self.forecast()
        self.assertEqual(result["counts"], {"single": 1, "fallback": 1, "missing": 1})
        self.assertEqual(result["predictions"]["a"], ["20"]*24)
