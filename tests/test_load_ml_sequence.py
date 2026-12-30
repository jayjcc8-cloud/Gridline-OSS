import unittest
from importlib.util import find_spec

from src.modeling import load_ml_sequence as model


@unittest.skipUnless(find_spec("numpy"), "offline environment")
class SequenceTest(unittest.TestCase):
    def test_temporal_order_and_label_isolation(self):
        import numpy as np

        f = {
            "scale": np.ones(2) * 2,
            "seq": np.broadcast_to(np.arange(8)[None, :, None], (2, 8, 24)),
            "temp": np.zeros(4),
            "profile": np.zeros((2, 5)),
        }
        anchor = np.ones((2, 24))
        x, c = model.features(f, anchor)
        np.testing.assert_array_equal(x[0, :, 0], np.arange(6, -1, -1) / 2)
        self.assertEqual(c[0, 0], 3.5)
        f["y"] = anchor * 100
        f["mask"] = np.zeros(2, bool)
        for a, b in zip((x, c), model.features(f, anchor), strict=True):
            np.testing.assert_array_equal(a, b)

    def test_protected_and_conserved(self):
        import numpy as np

        a = np.ones((3, 24))
        move = np.full_like(a, 2)
        move[1] = -4
        protected = np.array([True, False, False])
        main = model.correction(a, move, protected, model.MAIN)
        free = model.correction(a, move, protected, model.FREE)
        for v in (main, free):
            np.testing.assert_array_equal(v[0], a[0])
            self.assertTrue((v >= 0).all())
        np.testing.assert_allclose(main.sum(0), a.sum(0))
        np.testing.assert_allclose(free[:, 0], [1, 0, 2])

    def test_cutoff(self):
        rows = [{"day": i} for i in range(10, 70)]
        self.assertEqual(
            [x["day"] for x in model.eligible(rows, "55")], list(range(14, 56))
        )
