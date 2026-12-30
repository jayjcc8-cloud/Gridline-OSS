import json
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from src.markets import LOCAL
from src.markets.open_meteo import write_gzip
from src.modeling import similar_days, similar_extreme
from src.modeling import similar_factor_weather as weather
from src.modeling import similar_factors as factors
from src.modeling.load_patterns import DAY


class WeatherTests(TestCase):
    def setUp(self):
        self.day = date(2026, 12, 16)
        self.cut = datetime(2026, 12, 15, 17, tzinfo=LOCAL)
        self.rows = [(Decimal(20), Decimal(22), Decimal(50), Decimal(100), Decimal(1))] * 24

    def test_field_availability_and_wet_weight_share(self):
        dry = [(20, None, 60, 200, 0)] * 24
        result = weather.aggregate({"a": self.rows, "b": dry}, {"a": 0.8, "b": 0.2})
        self.assertEqual(result["rain"], [0.8] * 24)
        self.assertEqual(result["solar"], [120] * 24)
        self.assertNotIn("apparent", result)
        self.assertEqual(weather.aggregate({"a": self.rows}, {"a": 0.8, "b": 0.2}), {})

    def test_partial_unweighted_city_still_sets_batch_receipt(self):
        early = self.cut.replace(hour=16).isoformat()
        data = json.dumps({"temperature_2m": 20, "precipitation": 1,
                           "units": {"temperature_2m": "°C", "precipitation": "mm"}})
        rows = [dict(location_id="a", model_name="GFS", source_version="run",
                     valid_time=datetime(2026, 12, 16, h, tzinfo=LOCAL).isoformat(), issued_at=early,
                     available_at=early, ingested_at=early, variables_and_units=data) for h in range(24)]
        rows.append(dict(rows[0], location_id="b", ingested_at=self.cut.isoformat()))
        window = SimpleNamespace(day=self.day, cutoff=self.cut, cities={"x": "a", "y": "b"},
                                 calendar={}, observed={})
        with TemporaryDirectory() as temp:
            folder = Path(temp) / "database"
            path = folder / "weather_forecasts.csv.gz"
            write_gzip(path, tuple(rows[0]), rows)
            self.enterContext(patch.object(weather, "weather_directory", return_value=folder))
            self.enterContext(patch.object(similar_extreme.pattern_inputs, "weather_directory", return_value=folder))
            _, source, _ = next(weather.batches(path, {self.day}, self.cut, {"a", "b"}, forecast=True))
            self.assertEqual(source["available_at"], self.cut.isoformat())
            window.issued = {"a": {self.day: dict(source, blocks=[20] * 4)}}
            target, _ = weather.as_of("guangdong", window, {"a": 1})
            self.assertEqual(target["temperature"], [20] * 24)
            self.assertEqual(similar_extreme.archived_rain("guangdong", window, {"a": 1}), 24)

    def test_never_borrow_another_vintage_to_supply_solar(self):
        cells = {("c", h): row for h, row in enumerate(self.rows)}
        partial = dict(cells)
        partial["c", 12] = (20, 22, 50, None, 1)
        prior = self.day - 7 * DAY
        forecasts = {"c": {self.day: {"model": "locked", "blocks": [20] * 4}}}

        def batches(path, days, cutoff, cities, **kwargs):
            self.assertEqual(kwargs["day_cutoffs"], dict.fromkeys(days, self.cut))
            if kwargs["forecast"]:
                yield self.day, {"model": "other"}, cells
                yield self.day, {"model": "locked"}, partial
            else:
                yield prior, {}, partial
                yield prior, {}, cells

        window = SimpleNamespace(day=self.day, cutoff=self.cut, cities={"x": "c"}, issued=forecasts,
                                 calendar={prior: "工"}, end=prior, quarantine=set(), observed={"c": {prior: [20] * 4}})
        with patch.object(weather.weather_archive, "weather_batches", batches):
            target, past = weather.as_of("guangdong", window, {"c": 1})
        self.assertNotIn("solar", target)
        self.assertNotIn("solar", past[prior])
        self.assertIn("rain", target)


class FactorTests(TestCase):
    def setUp(self):
        self.day = date(2026, 12, 16)
        self.a, self.b = self.day - 7 * DAY, self.day - 14 * DAY
        self.cal = {self.a: "工", self.b: "工"}
        self.hist = {
            "u": {
                d: {"record_status": "VALID", "amounts": [Decimal(v)] * 24}
                for d, v in [(self.a, 5), (self.b, -1)]
            }
        }
        self.valid = {"u": set(self.cal)}
        self.audit = {
            "weather_used": True,
            "candidates": [
                {"day": self.a, "age": 7, "score": 1.0},
                {"day": self.b, "age": 14, "score": 1.75},
            ],
        }
        self.target = {"solar": [100.0] * 24, "humidity": [55.0] * 24, "rain": [1.0] * 24}
        self.past = {self.a: {**self.target, "solar": [500.0] * 24}, self.b: deepcopy(self.target)}
        self.base = self.predict([self.a])

    def predict(self, refs):
        return similar_days.predict(self.hist, self.valid, {}, refs, list(self.cal))

    def trial(self, predict=None):
        return factors.evaluate(
            self.day,
            self.a,
            self.audit,
            self.hist,
            self.valid,
            {"u": 100},
            self.cal,
            self.target,
            self.past,
            self.base,
            predict or self.predict,
        )

    def test_only_noon_changes_and_split_ignores_solar_at_night(self):
        before = deepcopy(self.base)
        trial = self.trial()
        variants = trial["variants"]
        self.assertEqual(variants["solar"]["predictions"]["u"], ["-1"] * 24)
        self.assertEqual(variants["noon"]["predictions"]["u"], ["5"] * 10 + ["-1"] * 5 + ["5"] * 9)
        self.assertEqual(variants["split"]["predictions"]["u"], ["5"] * 6 + ["-1"] * 12 + ["5"] * 6)
        self.assertEqual(variants["sensitive"]["predictions"], before["predictions"])
        self.assertEqual(self.base, before)
        trial["sensitive_ids"] = ["hidden-id"]
        preview = factors.preview(trial)
        self.assertNotIn("hidden-id", json.dumps(preview, default=str))
        self.assertNotIn("predictions", json.dumps(preview, default=str))
        self.assertEqual(preview["subtotal_hours"]["noon"], variants["noon"]["predictions"]["u"])

    def test_missing_hour_disables_field_pool_wide(self):
        self.past[self.b]["solar"][0] = None
        trial = self.trial()
        self.assertNotIn("solar", trial["fields"])
        self.assertEqual(trial["variants"]["solar"]["predictions"], self.base["predictions"])

    def test_humidity_and_rain_can_rerank_independently(self):
        self.past[self.a]["humidity"] = [90.0] * 24
        self.past[self.a]["rain"] = [0.0] * 24
        trial = self.trial()
        self.assertEqual(trial["variants"]["humidity"]["segments"][0]["reference_dates"], [self.b])
        self.assertEqual(trial["variants"]["rain"]["segments"][0]["reference_dates"], [self.b, self.a])

    def test_different_coverage_falls_back_even_for_one_segment(self):
        trial = self.trial(lambda refs: {"reference_dates": refs, "predictions": {"v": ["-1"] * 24}})
        noon = trial["variants"]["noon"]
        self.assertTrue(noon["segments"][2]["coverage_fallback"])
        self.assertEqual(noon["predictions"], self.base["predictions"])

    def test_invalid_scope_or_future_inputs_fail_closed(self):
        self.past[self.day] = self.target
        with self.assertRaises(ValueError):
            self.trial()
        del self.past[self.day]
        self.cal[self.b] = "六"
        with self.assertRaises(ValueError):
            self.trial()

    def test_insufficient_candidates(self):
        self.audit["candidates"].pop()
        self.assertEqual(self.trial()["status"], "unavailable")

    def test_sensitivity_uses_similar_temperature_and_same_weekday(self):
        days = [self.a - i * 7 * DAY for i in range(7)]
        weather_rows = {
            d: {"solar": [100 + 200 * (i % 2)] * 24, "temperature": [22] * 24} for i, d in enumerate(days)
        }
        cal = dict.fromkeys(days, "工")
        pairs = factors.solar_pairs(weather_rows, cal)
        curves = {d: [5] * 10 + [5 - i % 2] * 5 + [5] * 9 for i, d in enumerate(days)}
        self.assertTrue(factors.responsive(curves, pairs))
        weather_rows[self.a]["temperature"] = [26] * 24
        self.assertFalse(factors.responsive(curves, factors.solar_pairs(weather_rows, cal)))
        cal[days[-1]] = "一"
        self.assertEqual(len(factors.solar_pairs(weather_rows, cal)), 4)

    def test_transition_blends_same_hours_and_never_changes_original(self):
        before = self.trial()["variants"]
        self.assertEqual(before["transition"]["predictions"]["u"][4:8], ["5", "2", "2", "-1"])
        self.assertEqual(before["combined"]["predictions"]["u"][4:8], ["5", "5", "-1", "-1"])
        self.hist["u"][self.b]["amounts"][5:7] = [Decimal(3), Decimal(9)]
        result = self.trial()["variants"]["transition"]
        self.assertEqual(result["predictions"]["u"][5:7], ["4", "7"])
        self.assertEqual(result["segments"][0]["half_mix"], [{"hour": 5, "other_dates": [self.b]}])
        rejected = self.trial(lambda r: {"reference_dates": r, "predictions": {}})["variants"]["transition"]
        self.assertEqual(rejected["predictions"], self.base["predictions"])
