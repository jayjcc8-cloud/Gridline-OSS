from copy import deepcopy
from datetime import date
from decimal import Decimal
from unittest import TestCase

from src.modeling import similar_calendar, similar_days


class CalendarStressTests(TestCase):
    def setUp(self):
        self.origin = {"day": "2026-03-04", "cutoff": "2026-03-03T21:00:00+08:00"}
        self.through = date(2026, 2, 26)
        self.old = date(2026, 2, 6)
        self.before = date(2026, 2, 14)
        self.after = date(2026, 2, 25)
        self.pool = [self.old, self.before, self.after]
        self.valid = {"a": set(self.pool), "b": set(self.pool)}
        self.masses = {"a": 1., "b": 1.}
        self.history = {u: {d: {"record_status": "VALID", "amounts": [Decimal(i+1)]*24} for i, d in enumerate(self.pool)}
                        for u in self.masses}
        self.weather = False

    def forecast(self, picks, pool):
        return similar_days.predict(self.history, self.valid, {}, picks, pool)

    @staticmethod
    def rank(pool):
        return {"choices": {"similar": [max(pool)]} if pool else {}, "weather_used": False}

    def check_stress(self, ref):
        choice = self.forecast([ref], sorted(self.pool, reverse=True))
        saved = deepcopy(choice)
        report, trials = similar_calendar.stress(self.origin, self.through, self.pool, choice,
                                                {"weather_used": self.weather}, self.masses, self.rank, self.forecast)
        self.assertEqual(choice, saved)
        for k, value in trials.items():
            self.assertEqual(choice["predictions"].keys(), value["predictions"].keys())
            if report[k]["status"] != "compared":
                self.assertIs(choice, value)
        return report, trials

    def test_rejects_cross_break_when_only_old_ordinary_date_survives(self):
        report, trials = self.check_stress(self.before)
        self.assertEqual(report["last_break_end"], date(2026, 2, 23))
        self.assertEqual(report["crossing_references"], [self.before])
        self.assertEqual(report["ordinary"]["removed_references"], [self.before])
        self.assertEqual(trials["ordinary"]["reference_dates"], [self.old])
        self.assertEqual(report["post_break"]["status"], "no_reference")
        self.assertTrue(report["conflict"])
        self.assertEqual([e["event"] for e in report["events"]], ["weekend_work", "before_break"])

    def test_extended_warning_does_not_exclude_a_normal_reference(self):
        report, _ = self.check_stress(self.old)
        self.assertEqual(report["events"], [])
        self.assertEqual({e["distance_days"] for e in report["winter_events"]}, {9})
        self.assertEqual(report["ordinary"]["status"], "unchanged")
        self.assertEqual(report["post_break"]["status"], "no_reference")

    def test_fallback_only_exposure_and_missing_user_do_not_change_forecast(self):
        self.valid["b"] = {self.after}
        self.history["b"] = {self.after: self.history["b"][self.after]}
        report, _ = self.check_stress(self.old)
        ordinary = report["ordinary"]
        self.assertEqual(ordinary["removed_references"], [])
        self.assertEqual(ordinary["affected_fallbacks"], ["b"])
        self.assertEqual(ordinary["status"], "coverage_changed")
        self.assertEqual(ordinary["impact"]["lost"], ["b"])

    def test_comparison_never_loses_weather_or_uses_future_inputs(self):
        self.weather = True
        report, _ = self.check_stress(self.after)
        self.assertEqual(report["ordinary"]["status"], "weather_lost")
        self.through = date(2026, 3, 3)
        with self.assertRaisesRegex(ValueError, "截止"):
            self.check_stress(self.after)

    def test_post_break_alternative_has_same_coverage_and_detects_disagreement(self):
        self.origin = {"day": "2026-03-12", "cutoff": "2026-03-11T09:00:00+08:00"}
        self.through = date(2026, 3, 5)
        self.pool.append(self.through)
        for u in self.valid:
            self.valid[u].add(self.through)
            self.history[u][self.through] = {"record_status": "VALID", "amounts": [Decimal(4)]*24}
        report, trials = self.check_stress(self.old)
        self.assertEqual(report["ordinary"]["status"], "unchanged")
        self.assertEqual(report["post_break"]["status"], "compared")
        self.assertEqual(trials["post_break"]["reference_dates"], [self.through])
        self.assertTrue(report["conflict"])
        self.assertEqual(Decimal(report["post_break"]["impact"]["hourly_gap"]), Decimal("1.2"))

    def test_two_calendar_days_can_lose_the_second_week(self):
        first, second = date(2026, 11, 3), date(2026, 11, 4)
        removed = date(2026, 10, 8)
        pool = [first, second, removed]
        for u in self.masses:
            self.history[u] = {d: {"record_status": "VALID", "amounts": [Decimal(1)]*24} for d in pool}
            self.valid[u] = set(pool)
        base = self.forecast([removed, second], pool)
        origin = {"day": "2026-11-11", "cutoff": "2026-11-10T21:00:00+08:00"}

        def rerank(dates):
            self.assertEqual(dates, [second, first])
            return {"choices": {"similar": dates}, "weather_used": True}

        report, _ = similar_calendar.stress(origin, date(2026, 11, 5), pool, base, {"weather_used": True},
                                            self.masses, rerank, self.forecast)
        self.assertTrue(report["ordinary"]["lost_cross_week"])
        self.assertEqual(report["ordinary"]["status"], "compared")
        self.assertFalse(report["conflict"])

    def test_unknown_holiday_calendar_cannot_leak_into_the_stress(self):
        origin = {"day": "2026-02-13", "cutoff": "2025-11-04T21:00:00+08:00"}
        ref = date(2025, 10, 30)
        choice = {"reference_dates": [ref], "sample_fallbacks": {}}
        report, _ = similar_calendar.stress(origin, ref, [ref], choice, {}, self.masses, self.rank, self.forecast)
        self.assertIsNone(report["last_break_end"])
        self.assertEqual(report["events"], [])
        self.assertEqual(report["winter_events"], [])
