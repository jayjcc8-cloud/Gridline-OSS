from datetime import date, datetime
from importlib.util import find_spec
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch

from tests.hainan_models import hainan_diagnostics as diagnostics
from tests.hainan_models import hainan_hourly as hourly
from src.modeling.load_patterns import DAY

END = date(2026, 12, 18)


class PriorityBatchWindow(TestCase):
    def test_sealed_dates_and_version_are_required_even_without_reloading_history(self):
        batch = {"version": hourly.priority.VERSION, "load_through": "2026-12-30",
                 "origin": {"day": "2027-01-01", "cutoff": "2026-12-31T21:00:00+08:00"}}
        day, cutoff, end = hourly.priority.batch_window(batch)
        self.assertEqual((day, cutoff.isoformat(), end),
                         (date(2027, 1, 1), batch["origin"]["cutoff"], date(2026, 12, 30)))
        for change in ({"version": "other"}, {"load_through": "2026-12-31"},
                       {"origin": {**batch["origin"], "day": "2026-12-31"}}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "冻结批次"):
                hourly.priority.batch_window({**batch, **change})


@skipUnless(find_spec("numpy"), "使用负荷实验环境运行")
class HourlyTemperature(TestCase):
    def test_weekend_and_local_weights_share_one_complete_archive_read(self):
        import numpy as np
        from tests.hainan_models import hainan_behavior

        window = SimpleNamespace(day=END + DAY)
        forecast = {"A": {window.day: np.full(24, 20.)}, "B": {}}
        history = {"A": {END: np.repeat([18., 23., 16., 22., 20.], [6, 4, 5, 3, 6])}, "B": {}}
        with patch.object(hourly, "_hourly_archive", side_effect=[forecast, history]) as read:
            gaps, weights = hainan_behavior._reference_weather(window, {END}, {"A"}, {"A", "B"})
        self.assertEqual(read.call_count, 2)
        self.assertEqual(gaps, {"A": {END: 50 / 24}})
        self.assertEqual(weights, {"A": {END: [0., .5, 1., 0., 0.]}})

    def test_shares_use_energy_by_hour_and_only_closed_days(self):
        mapping = {"a": "north", "b": "south", "c": "north"}
        meters = {
            END - i * DAY: {"a": [1] * 24, "b": [3, 1] * 12, "c": [0, 2] * 12}
            for i in range(28)
        }
        totals = {d: [4] * 24 for d in meters}
        meters[END + DAY] = {"b": [999] * 24}
        meters[END]["a"][0] += 28
        totals[END][0] += 28
        weights = hourly.city_weights(mapping, meters, totals, END)
        self.assertAlmostEqual(weights["north"][0], 56 / 140)
        self.assertEqual(weights["north"][1], 0.75)
        totals[END][1] += 1
        with self.assertRaisesRegex(ValueError, "不符"):
            hourly.city_weights(mapping, meters, totals, END)
        del meters[END]["b"]
        with self.assertRaisesRegex(ValueError, "不完整"):
            hourly.city_weights(mapping, meters, totals, END)

    def test_never_splice_incomplete_weather_batches(self):
        import numpy as np

        weights = {"a": np.full(24, 0.25), "b": np.full(24, 0.75)}
        a = {("a", h): (20,) for h in range(24)}
        b = {("b", h): (24,) for h in range(24)}
        parts = [(END, {}, a), (END, {}, b)]
        with patch.object(hourly, "batches", return_value=parts):
            with self.assertRaisesRegex(ValueError, "同批次"):
                hourly.temperatures({END}, None, weights, forecast=True)
            parts.append((END, {}, a | b))
            result = hourly.temperatures({END}, None, weights, forecast=True)
            np.testing.assert_allclose(result[END], 23)

    def test_cold_scenario_changes_only_exposed_hours_and_respects_slope(self):
        observations = {END - i * DAY: [20 + i % 5] * 24 for i in range(35)}
        history = {d: [t[0], 30 - t[0]] * 12 for d, t in observations.items()}
        result = hourly.predict(
            END + DAY, [10] * 24, history, observations, [15, 15] + [22] * 22
        )
        linear, limited = result["linear"], result["limited"]
        self.assertLess(linear[0], limited[0])
        self.assertGreater(linear[1], limited[1])
        self.assertEqual(linear[2:], limited[2:])
        self.assertEqual(result["lower"], [20] * 24)
        with self.assertRaisesRegex(ValueError, "越界"):
            hourly.predict(END, [10] * 24, history, observations, [20] * 24)

    def test_trailing_exposure_crosses_midnight_without_future_hours(self):
        import numpy as np

        a = np.arange(72).reshape(3, 24)
        x = hourly._exposure(a)
        np.testing.assert_array_equal(x["lag_0"], a[1:])
        np.testing.assert_array_equal(x["lag_24"], a[:-1])
        self.assertEqual(x["mean_3"][0, 0], 23)
        self.assertEqual(x["mean_12"][1, 1], 43.5)
        self.assertEqual(x["lag_6"][0, 0], 18)

    def test_hourly_response_uses_delivery_weekday_and_limits_cold_extrapolation(self):
        import numpy as np

        x = np.repeat(np.arange(6) + 20., 7)[:, None] * np.ones((1, 24))
        y = np.arange(42)[:, None] % 7 + 40 + x * np.array([1., -1.] * 12)
        cold = hourly._hourly_fit(y, x, np.full(24, 10.), 9)
        mild = hourly._hourly_fit(y, x, np.full(24, 22.5), 9)
        np.testing.assert_allclose(cold, hourly._hourly_fit(y, x, np.full(24, 20.), 9))
        self.assertLess(cold[0], mild[0])
        self.assertEqual(cold[1], mild[1])
        np.testing.assert_allclose(mild, y[1::7].mean(0))

    def test_response_skips_missing_vintage_preserves_v4_and_separates_shape(self):
        import numpy as np
        from types import SimpleNamespace

        city = "A"
        history = {END - i * DAY: {"amounts": [3., 1.] * 12} for i in range(42)}
        observed = {END - i * DAY: [20.] * 4 for i in range(43)}
        day = END + 5 * DAY
        issued = {d: {"id": 1, "blocks": [20.] * 4} for d in (day - DAY, day)}
        w = SimpleNamespace(day=day, end=END, cutoff=None, cities={"a": city, "b": city},
                            observed={city: observed}, issued={city: issued},
                            history={"a": history, "b": history}, valid={"a": history, "b": history})
        profiles = {u: {"industry": "卫生"} for u in w.cities}
        curves = {"a": [1.] * 24, "b": [0.] * 24}
        cells = {(city, i): (20.,) for i in range(24)}
        parts = [(d, {}, cells) for d in observed]
        forecasts = [(day, {"id": 1}, cells), (day - DAY, {"id": 2}, cells)]
        with patch.object(hourly, "batches", side_effect=[parts, forecasts]):
            self.assertEqual(hourly.response_plan(w, profiles, curves), ({}, ["a", "b"]))
        forecasts.append((day - DAY, {"id": 1}, cells))
        with patch.object(hourly, "batches", side_effect=[parts, forecasts]):
            plan, missing = hourly.response_plan(w, profiles, curves)
        self.assertFalse(missing)
        self.assertEqual(curves["a"], [1.] * 24)
        np.testing.assert_allclose(plan["a"][1]["mean_12"], [1., 0.] * 12)
        np.testing.assert_allclose(plan["a"][1]["level_only"], 0.5)
        np.testing.assert_allclose(plan["a"][1]["shape_only"], [0.25, -0.25] * 12)
        for shift in plan["b"][1].values():
            np.testing.assert_array_equal(shift, 0.)


@skipUnless(find_spec("numpy"), "使用负荷实验环境运行")
class ColdTransfer(TestCase):
    def setUp(self):
        import numpy as np

        self.window = SimpleNamespace(end=END, cutoff=datetime(2026, 12, 22, 12),
                                      day=END + 5 * DAY, cities={"shop": "A", "clinic": "A"})
        shop = dict(industry="批发和零售业", mode="temperature", fitted=16.)
        decisions = {"shop": shop, "clinic": dict(shop, industry="卫生", fitted=28.),
                     "other": dict(shop, industry="制造业"), "state": dict(shop, mode="state"),
                     diagnostics.SITE_B: shop}
        self.history = {END - i * DAY: np.full(24, 26 - i % 5) for i in range(42)}
        self.forecast = {self.window.day: np.full(24, 15.)}
        self.weights = [{str(END): 1.}] * 5
        self.batch = {
            "layered": {"decisions": decisions},
            "reference_weights": dict.fromkeys(self.window.cities, self.weights),
            "curves": {"workbench": dict.fromkeys(self.window.cities, [1.] * 24),
                       "layered": {"shop": [0.5, 1.5] * 12, "clinic": [1.] * 24}},
        }

    def plan(self):
        with patch.object(hourly, "_hourly_archive", side_effect=[{"A": self.history}, {"A": self.forecast}]):
            return diagnostics.cold_plan(self.window, self.batch)

    def test_only_as_of_temperature_users_keep_v4_shape_and_net_before_scoring(self):
        import numpy as np

        plan, info = self.plan()
        self.assertEqual(set(plan), {"shop", "clinic"})
        self.assertEqual(info["shop"]["weight"], 0.5)
        self.assertEqual(info["clinic"]["change"], 2.)
        curves = self.batch["curves"]["layered"]
        np.testing.assert_allclose(plan["shop"][1]["dynamic"], -4 * np.array(curves["shop"]) / 24)
        hours = [dict(predicted_mwh=10, actual_mwh=10)] * 24
        scores = diagnostics.trial_scores(plan, curves, curves, hours, {}, individual=True)
        self.assertAlmostEqual(scores["all"]["methods"]["dynamic"]["portfolio"], 2.)
        self.assertAlmostEqual(scores["commercial"]["methods"]["dynamic"]["portfolio"], 4.)
        self.assertAlmostEqual(scores["hospital"]["methods"]["dynamic"]["portfolio"], 2.)

    def test_no_substitution_for_missing_weather_or_references(self):
        del self.batch["reference_weights"]["shop"]
        self.forecast.clear()
        plan, info = self.plan()
        for u in self.window.cities:
            self.assertIn("skip", info[u])
            self.assertFalse(plan[u][1]["dynamic"].any())
        self.weights[0] = {str(END + DAY): 1.}
        with self.assertRaisesRegex(ValueError, "越界"):
            self.plan()
