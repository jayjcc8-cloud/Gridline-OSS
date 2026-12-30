import unittest
from importlib.util import find_spec

from src.modeling import load_ml_overrun as risk


@unittest.skipUnless(find_spec("numpy"), "offline environment")
class OverrunTest(unittest.TestCase):
    def test_strict_wape_and_net_gap_are_distinct(self):
        import numpy as np

        actual = np.full((2, 24), 5.0)
        pred = actual.copy()
        pred[0, :6] += 1
        pred[0, 6:12] += [2, -2] * 3
        pred[0, 12:18] -= 2
        pred[:, 18:] += np.array([[4], [-4]])
        labels, gap = risk.labels(pred, actual)
        np.testing.assert_array_equal(labels, [False, True, True, False])
        np.testing.assert_allclose(gap, [-1 / 11, 0, 0.25, 0])

    def test_calendar_does_not_include_weather_or_load(self):
        import numpy as np

        info = {"kind": "六", "period": "月末", "source": "三源"}
        pred = np.ones((2, 24))
        seq = np.ones((2, 8, 24))
        protected = np.array([True, False])
        x = risk.design(info, pred, pred, seq, protected, np.full(4, 31.0))
        y = risk.design(info, pred * 2, pred, seq, protected, np.full(4, 24.0))
        np.testing.assert_array_equal(
            x[:, : risk.CALENDAR_WIDTH], y[:, : risk.CALENDAR_WIDTH]
        )
        np.testing.assert_array_equal(
            x[2, : risk.CALENDAR_WIDTH], [0, 0, 1, 0, 0, 1, 0, 0, 1]
        )
        self.assertFalse(np.array_equal(x, y))

    @unittest.skipUnless(find_spec("sklearn"), "offline training environment")
    def test_cutoff_scaling_and_single_class(self):
        import numpy as np

        rng = np.random.default_rng(22)
        x = rng.normal(size=(4, 12))
        past = [
            (i, rng.normal(size=x.shape), np.zeros(4, bool), np.zeros(4))
            for i in range(14)
        ]
        self.assertEqual(risk.estimate(past, 12, x)[1], {})
        log, probs, _ = risk.estimate(past, 13, x)
        self.assertEqual(log["末标签"], 13)
        np.testing.assert_allclose(probs[risk.RISK], 0.5 / 57)
        past[0][2][0] = True
        before = risk.estimate(past, 13, x)
        past.append((14, x * 1e9, np.ones(4, bool), np.full(4, 10.0)))
        after = risk.estimate(past, 13, x)
        self.assertEqual(before[0], after[0])
        np.testing.assert_array_equal(before[2], after[2])
        for name, p in before[1].items():
            np.testing.assert_array_equal(p, after[1][name])

    def test_thresholds_cap_and_protection(self):
        import numpy as np

        anchor = np.repeat(np.array([[10.0], [2.0], [0.0], [-1.0]]), 24, axis=1)
        protected = np.array([True, False, False, False])
        risks = {risk.RISK: np.array([0.1, 0.11, 0.09, 0.2])}
        gap = np.array([0.01, -0.3, 0.04, 0.009])
        forecast, moves = risk.adjustment(anchor, protected, risks, gap)
        np.testing.assert_allclose(moves, [0.005, -0.01, 0, 0])
        np.testing.assert_allclose(forecast[1, ::6], [2.01, 1.98, 2, 2])
        np.testing.assert_array_equal(forecast[[0, 2, 3]], anchor[[0, 2, 3]])
        cold, _ = risk.adjustment(anchor, protected, {}, gap)
        np.testing.assert_array_equal(cold, anchor)
