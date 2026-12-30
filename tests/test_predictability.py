import unittest
from datetime import date

from src.modeling import predictability as grades
from src.modeling.load_patterns import DAY


class GradeTests(unittest.TestCase):
    def setUp(self):
        self.end = date(2026, 12, 9)
        self.day = self.end+7*DAY
        self.curves = {self.end-i*7*DAY: [10]*24 for i in range(16)}
        self.calendar = dict.fromkeys(self.curves, "工")

    def test_exact_weekday_window_holiday_and_gap(self):
        self.curves[self.end+7*DAY] = [900]*24
        self.calendar[self.end-7*DAY] = "法1"
        del self.curves[self.end-28*DAY]
        r = grades.weekly(self.curves, self.calendar, self.day, self.end, "工")
        self.assertEqual((r["n"], r["pct"]), (7, 0))
        self.assertEqual(grades.weekly(self.curves, self.calendar, self.day, self.end, "法1")["n"], 0)

    def test_thresholds_zero_and_sparse_are_distinct(self):
        for p, band in [(9, "low"), (7.5, "medium"), (7, "high")]:
            self.assertEqual(grades.profile({i: ([p]*24, [10]*24) for i in range(4)})["band"], band)
        r = grades.profile({i: ([1]*24, [0]*24) for i in range(4)})
        self.assertEqual((r["band"], r["pct"], r["mean_error"]), ("zero", None, 24))
        self.assertEqual(grades.profile({})["band"], "insufficient")
        with self.assertRaises(ValueError):
            grades.profile({"bad": ([0]*23, [0]*24)})

    def test_shape_disagreement_when_daily_totals_are_equal(self):
        r = grades.profile({i: ([1]*12+[0]*12, [0]*12+[1]*12) for i in range(4)})
        self.assertEqual((r["mean_daily_error"], r["mean_error"], r["pct"]), (0, 24, 200))
