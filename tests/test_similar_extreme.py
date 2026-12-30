from copy import deepcopy
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from src.modeling import similar_extreme as se
from src.modeling.load_patterns import DAY


class DownsideTests(TestCase):
    def setUp(self):
        self.day = date(2026, 7, 26)
        self.end = self.day-6*DAY
        self.dates = [self.day-7*k*DAY for k in range(1, 5)]
        self.audit = {"weights": {"a": .75, "b": .25},
                      "candidates": [{"day": d, "score": 1, "age": i} for i, d in enumerate(self.dates)]}
        self.obs = {c: {d: [24, 26, 25, 22] for d in self.dates} for c in self.audit["weights"]}
        self.fc = {c: {self.day: {"blocks": [23, 25, 25, 20]}} for c in self.obs}

    def check_weather(self, rain=None):
        return se.assess(self.day, self.end, self.audit, self.obs, self.fc, rain)

    def test_cold_uses_only_scored_historical_dates_and_original_weights(self):
        self.audit["candidates"].append({"day": self.day, "reason": "气温资料不足"})
        info = self.check_weather()
        self.assertTrue(info["alert"])
        self.assertIsNone(info["wet"])
        self.assertEqual([b["below"] for b in info["blocks"]], [True, True, False, False])
        self.obs["b"][self.dates[-1]][0] = 23
        self.assertFalse(self.check_weather()["cold"])
        self.assertTrue(self.check_weather(50)["alert"])
        self.assertFalse(self.check_weather(49.99)["alert"])
        with self.assertRaises(ValueError):
            self.check_weather(float("nan"))
        self.audit["candidates"][0]["day"] = self.end+DAY
        with self.assertRaises(ValueError):
            self.check_weather()

    def test_small_sample_does_not_prove_cold(self):
        self.audit["candidates"].pop()
        self.assertFalse(self.check_weather()["cold"])
        self.assertTrue(self.check_weather(60)["alert"])

    @patch.object(se.weather_archive, "weather_batches")
    def test_wrong_forecast_vintage_cannot_supply_missing_precipitation(self, batches):
        cutoff = datetime(2026, 7, 25, 13, tzinfo=UTC)
        weights = self.audit["weights"]
        issued = {c: {self.day: {"source_version": c, "issued_at": 1}} for c in weights}
        cells = {(c, h): (Decimal(1 if c == "a" else 3),) for c in weights for h in range(24)}
        rejected = {(c, h): (Decimal(100),) for c in weights for h in range(24)}
        batches.return_value = [(self.day, issued[c][self.day], cells) for c in weights]
        batches.return_value.append((self.day, {"source_version": "b", "issued_at": 2}, rejected))
        window = SimpleNamespace(day=self.day, cutoff=cutoff, cities={"x": "a", "y": "b"}, issued=issued)
        self.assertEqual(se.archived_rain("guangdong", window, weights), 36)
        self.assertEqual(batches.call_args.kwargs["day_cutoffs"], {self.day: cutoff})
        cells.pop(("b", 23))
        self.assertIsNone(se.archived_rain("guangdong", window, weights))

    def test_exact_coverage_and_lowest_tie_break_with_separate_controls(self):
        a, b, c, d = self.dates
        options = {(a,): [Decimal(9)]*24, (b, c): [Decimal(5)]*24,
                   (d,): [Decimal(5)]*24, (c,): [Decimal(5)]*24}
        trial = {"variants": {"guarded": {"predictions": {"u": ["9"]*24}},
                              "period_alert": {"predictions": {"u": ["7.25"]*24}}}}
        base = {"reference_dates": [a]}
        saved = deepcopy(trial["variants"])
        self.fc["a"][self.day]["blocks"] = [30]*4
        se.extend(trial, base, self.check_weather(), options, lambda _: self.fail("无预警不能换日"))
        self.assertEqual(trial["variants"]["period_downside"]["predictions"], saved["period_alert"]["predictions"])
        with self.assertRaises(ValueError):
            se.extend(trial, base, self.check_weather(50), options, lambda _: {"predictions": {"x": ["5"]*24}})
        with self.assertRaises(ValueError):
            se.extend(trial, base, self.check_weather(50), options, lambda _: {"predictions": {"u": ["6"]*24}})
        se.extend(trial, base, self.check_weather(50), options, lambda _: {"predictions": {"u": ["5"]*24}})
        self.assertEqual(trial["downside"]["low_dates"], (c,))
        for key, value in zip(se.VARIANTS, ["5", "7", "9", "7"], strict=True):
            self.assertEqual(trial["variants"][key]["predictions"]["u"], [value]*24)
        self.assertEqual(saved, {k: trial["variants"][k] for k in saved})
