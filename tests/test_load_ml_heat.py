import unittest
from datetime import date, timedelta
from importlib.util import find_spec

from src.modeling import load_ml_heat as heat


@unittest.skipUnless(find_spec("numpy"), "offline environment")
class HeatTest(unittest.TestCase):
    def test_calendar_gap(self):
        import numpy as np

        d = date(2026, 7, 3)
        w = {
            d: [24, 28, 33, 27],
            d - timedelta(days=2): [23] * 4,
            d + timedelta(days=1): [99] * 4,
        }
        self.assertIsNone(heat.design(d, w))
        w[d - timedelta(days=1)] = [27] * 4
        np.testing.assert_allclose(heat.design(d, w)[2], [9, 3, 4, 9, 0])

    def test_visibility(self):
        self.assertEqual(
            heat.visible([(i,) for i in range(90)], 65), [(i,) for i in range(10, 66)]
        )

    def test_day_type_and_missing(self):
        import numpy as np

        kinds = ["工", "六"] * 16
        x = np.zeros((32, 4, 5))
        x[:, :, 0] = np.arange(32)[:, None]
        y = np.ones((32, 3, 4))
        y[1::2, 0] = 2
        y[:, 1] = np.arange(32)[:, None]
        y[:5, 2] = np.nan
        rates, ready = heat.fit(x, y, kinds, x[-1], "工")
        self.assertFalse(ready[2].any())
        for v in rates.values():
            np.testing.assert_allclose(v[0], 0)
            np.testing.assert_allclose(v[1], 0.03)
            np.testing.assert_allclose(v[2], 0)
        self.assertFalse(heat.fit(x, y, kinds, x[-1], "日")[1].any())

    def test_hot_forecast_skips_month_end_and_uses_only_visible_labels(self):
        import numpy as np

        anchor = np.ones((2, 24))
        protected = np.array([False, True])
        data = {"temp": np.full(4, 32), "seq": np.ones((2, 7, 24))}
        history = [(i, np.full((4, 5), i), "工", {"a": np.full(4, 0.01 * i)}) for i in range(28)]

        def forecast(end, period):
            info = {"end": end, "kind": "工", "period": period}
            return heat.correct(info, ["a", "b"], data, np.full((4, 5), 31), history, anchor, protected)

        for end, period in ((26, "其他"), (27, "月末")):
            pred, ready = forecast(end, period)
            np.testing.assert_array_equal(pred, anchor)
            self.assertFalse(ready.any())
        pred, ready = forecast(27, "其他")
        self.assertTrue(ready[0].all())
        np.testing.assert_allclose(pred[0, 6:18], 1.03)
        np.testing.assert_allclose(pred[0, :6], 1.015)
        np.testing.assert_array_equal(pred[1], anchor[1])
