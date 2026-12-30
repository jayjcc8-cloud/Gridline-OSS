from copy import deepcopy
from datetime import date
from decimal import Decimal
from unittest import TestCase

from src.modeling import similar_common_bias as bias
from src.modeling.load_patterns import DAY


class CommonBiasTests(TestCase):
    def setUp(self):
        self.end = date(2026, 11, 3)
        self.dates = [self.end-i*DAY for i in range(42)]
        self.calendar = {d: "工" for d in self.dates}
        self.observed = {"city": {d: [23+i%7]*4 for i, d in enumerate(self.dates)}}
        self.history = {u: {d: {"amounts": [Decimal(level)]*24} for d in self.dates}
                        for u, level in [("load", 120), ("export", -1), ("idle", 0)]}
        self.valid = {u: set(self.dates) for u in self.history}
        self.options = {(self.end,): [Decimal(99)]*24, (self.end-DAY,): [Decimal(103)]*24}
        self.anchor = {"load": ["100"]*24, "export": ["-1"]*24, "idle": ["0"]*24}

    def evaluate(self):
        trial = {"status": "trial", "downside": {"cold": False, "blocks": [{"target_c": 25.} for _ in range(4)]},
                 "variants": {"keep_alert": {"predictions": deepcopy(self.anchor), "anchor": [self.end]}}}
        bias.extend(trial, self.end+6*DAY, self.end, "工", self.calendar, self.history, self.valid,
                    self.observed, {"weights": {"city": 1.}}, self.options)
        self.assertEqual(self.anchor, trial["variants"]["keep_alert"]["predictions"])
        return trial

    def test_upper_bound_and_signed_energy(self):
        trial = self.evaluate()
        self.assertEqual(trial["common_bias"]["day"]["bias"], "low")
        for k in bias.VARIANTS:
            proposal = trial["variants"][k]["predictions"]
            self.assertEqual(list(map(Decimal, proposal["load"])), [103]*24)
            for u in ("export", "idle"):
                self.assertEqual(proposal[u], self.anchor[u])

    def test_in_range_is_not_common_bias(self):
        self.options[(self.end,)] = [Decimal(125)]*24
        result = self.evaluate()
        self.assertEqual(result["common_bias"]["day"]["bias"], "none")
        self.assertEqual(result["variants"]["outside_range"]["predictions"], self.anchor)
        self.assertNotEqual(result["variants"]["dual_shift"]["predictions"], self.anchor)

    def test_conservative_direction_and_no_double_correction(self):
        def check(base, slow, fast):
            return bias._signal(98, 102, Decimal(base), Decimal(100), Decimal(slow), Decimal(fast), True)

        row, rates = check(100, 85, 96)
        self.assertEqual(row["bias"], "high")
        self.assertEqual(rates["outside_range"], Decimal("-.02"))
        self.assertEqual(rates["slow_shift"], Decimal("-.03"))
        self.assertEqual(check(92, 95, 96)[1]["outside_range"], 0)
        self.assertEqual(check(100, 97, 98)[0]["bias"], "none")
        self.assertEqual(check(100, 97, 103)[1]["dual_shift"], 0)

    def test_ignore_future_and_edited_or_holiday_records(self):
        future = self.end+DAY
        self.calendar[future] = "工"
        for u, days in self.valid.items():
            days.add(future)
            self.history[u][future] = {"amounts": [Decimal(999)]*24}
        self.observed["city"][future] = [99]*4
        self.history["load"][self.end]["sample_changes"] = ["edited"]
        self.calendar[self.end-DAY] = "法"
        result = self.evaluate()["common_bias"]
        self.assertEqual(result["dates"], sorted(self.dates[2:]))
        self.assertEqual(result["recent"], 5)
        self.options[(future,)] = [Decimal(1)]*24
        with self.assertRaisesRegex(ValueError, "交付前"):
            self.evaluate()

    def test_insufficient_recent_or_material_coverage_falls_back(self):
        self.valid["load"].difference_update(self.dates[:5])
        trial = self.evaluate()
        self.assertEqual(trial["common_bias"]["status"], "insufficient_history")
        for k in bias.VARIANTS:
            self.assertEqual(trial["variants"][k]["predictions"], self.anchor)

    def test_flat_weather_does_not_generate_an_adjustment(self):
        self.observed["city"] = {d: [24]*4 for d in self.dates}
        trial = self.evaluate()
        self.assertEqual(trial["common_bias"]["day"]["bias"], "unsupported")
        for k in bias.VARIANTS:
            self.assertEqual(trial["variants"][k]["predictions"], self.anchor)

    def test_different_half_lives_and_missing_hour(self):
        for d in self.dates[:7]:
            self.history["load"][d]["amounts"] = [Decimal(50)]*24
        report = self.evaluate()["common_bias"]
        self.assertLess(Decimal(report["day"]["fast_mwh"]), Decimal(report["day"]["slow_mwh"]))
        self.anchor["load"].pop()
        with self.assertRaisesRegex(ValueError, "24"):
            self.evaluate()

    def test_unpenalized_day_types_keep_distinct_load_levels(self):
        for i, d in enumerate(self.dates):
            if i % 7 == 0:
                self.calendar[d] = "日"
                self.history["load"][d]["amounts"] = [Decimal(50)]*24
        trial = self.evaluate()
        info = trial["common_bias"]["day"]
        self.assertEqual(Decimal(info["kind_mwh"]), 119*24)
        self.assertLess(Decimal(info["slow_mwh"]), Decimal(info["kind_mwh"]))

    def test_protection_keeps_all_of_k_on_cold_days(self):
        trial = self.evaluate()
        trial["downside"]["cold"] = True
        bias.extend(trial, self.end+6*DAY, self.end, "工", self.calendar, self.history, self.valid,
                    self.observed, {"weights": {"city": 1.}}, self.options)
        self.assertEqual(trial["variants"]["kind_protected"]["predictions"], self.anchor)
        self.assertNotEqual(trial["variants"]["kind_shift"]["predictions"], self.anchor)
