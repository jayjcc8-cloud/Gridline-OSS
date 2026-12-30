import unittest
from datetime import date

from src.modeling import load_ml_inputs as inputs, load_ml_sequence as sequence


class TrainingWindowTests(unittest.TestCase):
    def test_cutoff_inclusive_and_limited(self):
        rows = [{"day": str(date(2026, 1, 1) + i * inputs.DAY)} for i in range(50)]
        self.assertEqual(sequence.eligible(rows, rows[45]["day"]), rows[4:46])

    def test_history_boundary(self):
        d = date(2026, 5, 1)
        for dates in ({d, d + inputs.DAY}, {d - inputs.DAY}, set()):
            with self.subTest(dates=dates), self.assertRaisesRegex(ValueError, "同型历史或历史越界"):
                inputs.profiles(["a", "u"], {}, {"a": {d}, "u": dates}, [d], d, "工")
