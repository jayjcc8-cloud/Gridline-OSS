"""Regression cases for descriptive user-level features, independent of actual portfolios."""

import unittest
from datetime import date, datetime
from decimal import Decimal

from src.markets import LOCAL
from src.markets.day_types import known_day_type
from src.modeling.load_patterns import DAY, WINDOW, calendar_plan, describe
from src.modeling.pattern_inputs import _usable


class LoadPatterns(unittest.TestCase):
    def setUp(self):
        self.end = date(2026, 12, 9)
        cutoff = datetime(2026, 12, 14, 10, tzinfo=LOCAL)
        self.calendar = {self.end - i * DAY: known_day_type(self.end - i * DAY, cutoff) for i in range(WINDOW)}
        self.plan = calendar_plan(self.calendar)
        self.curves = {d: [1.] * 24 for d in self.calendar}

    def result(self, temperatures=None):
        return describe(self.curves, self.calendar, self.plan, self.end, temperatures or {})

    def test_all_five_kinds_makeup_and_holiday_boundaries(self):
        days, pairs = self.plan
        self.assertEqual(list(days), list("一工六日法"))
        self.assertIn(date(2026, 10, 10), days["工"])
        self.assertNotIn(date(2026, 10, 10), days["六"])
        self.assertEqual(sorted(sum(days.values(), [])), sorted(self.calendar))
        self.assertTrue(all(d not in refs for (d,), refs, _ in pairs["工"]))
        for d in days["法"]:
            self.curves[d] = [0.5] * 24
        result = self.result()
        types = result["day_types"]
        self.assertEqual(sum(t["days"] for t in types.values()), WINDOW)
        self.assertEqual(types["工"]["status"], "similar")
        self.assertEqual(types["法"]["daily_mwh"], 12)
        self.assertEqual(types["法"]["hours"], ["0.50000000"] * 24)
        self.assertEqual(types["法"]["periods"], 2)
        self.assertEqual(types["法"]["votes"], {"lower": 2})
        self.assertEqual(types["法"]["ratio_pct"], 50)
        self.assertEqual(types["法"]["status"], "insufficient")
        self.assertEqual([h["label"] for h in result["holidays"]],
                         ["法", "法2", "法3", "法", "法2", "法3", "法4", "法5", "法6", "法7"])
        del self.curves[date(2026, 10, 4)]
        result = self.result()
        self.assertEqual(result["day_types"]["法"]["periods"], 1)
        self.assertIsNone(result["holidays"][6]["mwh"])

    def test_holiday_subtypes_and_unpublished_calendar(self):
        first = date(2026, 2, 1)
        end = date(2026, 2, 20)
        cutoff = datetime(2026, 2, 21, 10, tzinfo=LOCAL)
        calendar = {first + i * DAY: known_day_type(first + i * DAY, cutoff) for i in range(20)}
        calendar[first] = None
        result = describe({d: [1.] * 24 for d in calendar}, calendar, calendar_plan(calendar), end, {})
        self.assertEqual([h["label"] for h in result["holidays"]][:3], ["法1", "法1", "法"])
        self.assertEqual(result["day_types"]["法"]["periods"], 0)  # ongoing block
        self.assertEqual(result["recent"]["status"], "insufficient")
        self.assertEqual(sum(t["days"] for t in result["day_types"].values()), 19)

    def test_last_complete_holiday_counts_but_does_not_become_its_own_reference(self):
        # One repeated sublabel within a block must not substitute for independent holidays.
        end = date(2026, 12, 7)
        calendar = {d: "工" for d in self.calendar if d <= end}
        for i in range(5):
            for offset, label in enumerate(("法1", "法1", "法")):
                calendar[end - (i * 14 + 2 - offset) * DAY] = label
        curves = {d: [1.] * 24 for d in calendar}
        plan = calendar_plan(calendar, next_label="工")
        result = describe(curves, calendar, plan, end, {})
        self.assertEqual(result["day_types"]["法"]["periods"], 5)
        self.assertEqual(result["recent"]["status"], "steady")
        del curves[end - 14 * DAY]
        self.assertEqual(describe(curves, calendar, plan, end, {})["recent"]["status"], "insufficient")

    def test_window_opening_inside_holiday_keeps_days_but_excludes_partial_block(self):
        first = date(2026, 10, 2)
        calendar = {d: label for d, label in self.calendar.items() if d >= first}
        days, pairs = calendar_plan(calendar, previous_label="法")
        self.assertEqual(len(days["法"]), 6)
        self.assertEqual(pairs["法"], [])

    def test_same_total_different_shape_and_weekend_not_a_shift(self):
        for day, kind in self.calendar.items():
            if kind == "一":
                self.curves[day] = [0.] * 12 + [2.] * 12
            if kind == "日":
                self.curves[day] = [0.2] * 24
        types = self.result()["day_types"]
        self.assertEqual(types["日"]["status"], "lower")
        self.assertEqual(types["一"]["status"], "shape_differs")
        self.assertEqual((types["一"]["ratio_pct"], types["一"]["shape_pct"]), (100, 50))
        self.end = date(2026, 12, 7)
        self.curves = {t: c for t, c in self.curves.items() if t <= self.end}
        self.assertEqual(self.result()["recent"]["status"], "steady")

    def test_persistence_threshold_night_shift_missing_and_observed_zero(self):
        days = [self.end - i * DAY for i in range(3)]
        self.curves[self.end] = [4.] * 24
        self.assertEqual(self.result()["recent"]["status"], "steady")
        for day in days:
            self.curves[day] = [1.] * 18 + [1.5] * 6
        recent = self.result()["recent"]
        self.assertEqual((recent["status"], recent["delta_mwh"]), ("evening_up", 3.0))
        self.assertEqual(recent["reference"], ["1.00000000"] * 24)
        for day in days:
            self.curves[day] = [0.] * 24
        self.assertEqual(self.result()["recent"]["status"], "zero")
        del self.curves[days[1]]
        self.assertEqual(self.result()["recent"]["status"], "missing")
        self.curves.clear()
        result = self.result()
        self.assertIsNone(result["daily_mwh"])
        self.assertFalse(result["day_types"]["工"]["hours"])

    def test_weather_screen_requires_history_temperature_range_and_separate_test_points(self):
        regular = sorted(t for t, k in self.calendar.items() if k == "工" and 1 <= t.weekday() <= 4)
        flat = {t: 25 for t in regular}
        self.assertEqual(self.result(flat)["temperature"]["tests"], 0)
        temps = {t: 20 + 10 * (i % 2) for i, t in enumerate(regular)}
        for t, temp in temps.items():
            self.curves[t] = [temp / 10] * 24
        result = self.result(temps)["temperature"]
        self.assertEqual(result["tests"], len(temps) - 16)
        self.assertEqual((result["status"], result["gain_pct"]), ("gain", 100))
        self.assertEqual(result["recent_mae"], 6)
        self.assertEqual(self.result({t: temps[t] for t in regular[:25]})["temperature"]["status"], "insufficient")

    def test_only_known_bad_measurement_is_isolated_until_corrected(self):
        failed = date(2026, 12, 9)
        row = {"record_status": "VALID", "amounts": [Decimal(1)] * 24}
        row["amounts"][15] = Decimal("-4949.62")
        rows = {failed: row, failed - DAY: row, failed - DAY * 2: {"record_status": "INVALID"}}
        curves, excluded, _ = _usable("guangdong", rows)
        self.assertEqual(set(curves), {failed - DAY})
        self.assertEqual(excluded, [failed])
        self.assertEqual(_usable("hainan", rows)[1], [])
        row["amounts"][15] = Decimal("-0.04")
        self.assertEqual(_usable("guangdong", rows)[0][failed][15], -0.04)
