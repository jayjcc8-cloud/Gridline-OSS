import unittest
from datetime import date

from src.modeling import load_ml_conditional as c


class ConditionalTest(unittest.TestCase):
    def test_missing_source(self):
        self.assertEqual(c.choice("回退", True, date(2024, 2, 29)), c.seq.MAIN)
        self.assertEqual(c.choice("回退", True, date(2026, 11, 1)), c.seq.FREE)
        self.assertEqual(c.choice("回退", True, date(2024, 2, 28)), c.seq.FREE)

    def test_complete_or_untrained(self):
        for source in ("三源", "回退"):
            self.assertEqual(c.choice(source, False, date(2026, 7, 31)), c.HALF)
        self.assertEqual(c.choice("三源", True, date(2026, 9, 14)), c.seq.MAIN)
        with self.assertRaises(ValueError):
            c.choice("", True, date(2026, 10, 1))
