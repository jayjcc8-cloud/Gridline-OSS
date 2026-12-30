import unittest
from datetime import date, timedelta
from importlib.util import find_spec

from src.modeling import load_ml_heat as b


@unittest.skipUnless(find_spec("numpy"), "offline environment")
class HeatBlockTest(unittest.TestCase):
    def test_delay(self):
        d = date(2026, 7, 2)
        w = {d - timedelta(days=i): [20, 25, t, 27] for i, t in enumerate((28, 33, 31))}
        self.assertEqual(b.design(d, w)[0, -1], 1)
        w[d - timedelta(days=2)][2] = 30
        self.assertEqual(b.design(d, w)[0, -1], 0)
        del w[d - timedelta(days=1)]
        self.assertIsNone(b.design(d, w))

    def test_sustained(self):
        import numpy as np

        x = np.ones((3, 8, 24))
        x[0, :2, 6:18] = 10
        x[1, :3, 6:18] = 10
        x[2] = 0
        np.testing.assert_array_equal(b.sustained(x), [True, False, False])

    def test_allocation(self):
        import numpy as np

        anchor = np.ones((4, 24))
        full = anchor.copy()
        full[1] *= 1.03
        lag = anchor.copy()
        lag[2] *= 0.98
        main = b.allocate(
            anchor,
            full,
            lag,
            np.array([True, False, False, False]),
            np.array([True, False, True, True]),
        )
        np.testing.assert_allclose(main[:, 6], [1, 1.01, 1.01, 1.01])
        np.testing.assert_allclose(main[:, 18], [1, 1, 0.995, 0.995])
        np.testing.assert_allclose(main.sum(0), [3.99] * 6 + [4.03] * 12 + [3.99] * 6)
        np.testing.assert_array_equal(main[0], anchor[0])
