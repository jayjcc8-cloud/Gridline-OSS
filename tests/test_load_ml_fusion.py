import unittest
from importlib.util import find_spec

from src.modeling import load_ml_fusion as fusion


@unittest.skipUnless(find_spec("numpy"), "需要负荷实验环境")
class FusionTest(unittest.TestCase):
    def setUp(self):
        import numpy as np

        self.base = np.tile([[10.0, 7.0], [-1.0, 3.0], [5.0, 1.0], [2.0, 0.0]], (1, 12))
        self.trial = np.tile(
            [[-4.0, 8.0], [2.0, -3.0], [-1.0, -1.0], [8.0, 0.0]], (1, 12)
        )
        self.protected = np.array([True, False, False, False])

    def test_zero_mass_signed_and_leaders(self):
        import numpy as np

        out = fusion.adjust(self.base, self.trial, self.protected, balance=True)
        np.testing.assert_allclose(out.sum(0), self.base.sum(0))
        np.testing.assert_array_equal(out[0], self.base[0])
        np.testing.assert_array_equal(out[:, 1], self.base[:, 1])
        np.testing.assert_array_equal(out[:, 0], [10, -1, 0, 7])

    def test_protection_fallback_and_cutoff(self):
        import numpy as np

        users = ["a", "b", "c"]
        protected = np.array([True, False, False])
        record = {
            "end": "2026-05-03",
            "details": {
                "a": {"weights": [{"2026-05-03": 1}]},
                "b": {"fallback": "missing"},
                "c": {"weights": [{"2026-05-02": 1}]},
            },
        }
        a, b, c = np.ones((3, 3, 24))
        a[2, 0] = b[2, 1] = c[2, 2] = -1.0
        locked = fusion.locked_cells(users, record, protected, a, b, c)
        self.assertTrue(locked[:2].all())
        self.assertTrue(locked[2, :3].all())
        self.assertFalse(locked[2, 3:].any())
        np.testing.assert_array_equal(protected, [True, False, False])
        record["details"]["c"]["weights"].append({"2026-05-04": 1})
        with self.assertRaisesRegex(ValueError, "截止日"):
            fusion.locked_cells(users, record, protected, a, b, c)

    def test_normalize_only_free_cells_and_preserve_zero_mass(self):
        import numpy as np

        base = np.array([[2.0, 4.0, 1.0], [6.0, 2.0, 2.0], [3.0, -1.0, 3.0]])
        trial = np.array([[1.0, 0.0, -3.0], [1.0, 0.0, 4.0], [99.0, 99.0, 1.0]])
        lock = np.zeros_like(base, bool)
        lock[2, 0] = True
        pred = fusion.balance(base, trial, lock)
        np.testing.assert_allclose(pred, [[4, 4, 1], [4, 2, 4], [3, -1, 1]])
        np.testing.assert_allclose(pred.sum(0), base.sum(0))
