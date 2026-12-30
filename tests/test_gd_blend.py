from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from src.forecast import gd_blend, gd_metering, schedule
from src.markets import LOCAL
from src.modeling import similar_base


class ProductionBlend(TestCase):
    def setUp(self):
        self.day = date(2026, 12, 31)
        self.cut = datetime(2026, 12, 30, 11, tzinfo=LOCAL)
        self.settings = dict(version=schedule.VERSION, cutoff="11:00",
                             portfolios={"guangdong": ["广东零售"], "hainan": ["海南零售"]},
                             guangdong_hour_blend_from="2026-12-30")

    def test_clock_and_market_boundary(self):
        s = schedule.validate_settings(self.settings)
        self.assertTrue(gd_blend.enabled(s, "guangdong", "广东零售", self.cut.astimezone(timezone.utc)))
        self.assertFalse(gd_blend.enabled(s, "guangdong", "广东零售", self.cut-timedelta(days=1)))
        self.assertFalse(gd_blend.enabled(s, "hainan", "海南零售", self.cut))
        self.assertFalse(gd_blend.enabled({}, "guangdong", "广东零售", self.cut))
        with self.assertRaises(ValueError):
            schedule.validate_settings(dict(s, guangdong_hour_blend_from="2026-12-01"))

    def test_shared_settlement_cap_is_exclusive_for_entire_week(self):
        source = dict(unit="MWh", revision=4)
        roster = dict(members=["a"], market="guangdong")
        with (patch.object(similar_base.pattern_inputs, "_inputs", return_value=(source, roster)),
              patch.object(similar_base, "known_day_type", return_value="工"),
              patch.object(similar_base, "observed_bounds", return_value={"last": None}) as bounds):
            for offset in range(7):
                with self.assertRaisesRegex(ValueError, "没有可用"):
                    similar_base.prepare(None, "guangdong", "广东零售", self.day+timedelta(days=offset),
                                         self.cut, operational=True, version=similar_base.VERSION, gd_metering=object())
                bounds.assert_called_with(None, "guangdong", date(2026, 12, 27), 4)

    def test_period_failure_does_not_remove_first_or_interrupt_hainan(self):
        first = {"candidate_id": "kept", "coverage": {}, "similar_days": {"guangdong": {}}}
        with (patch.object(schedule.candidates, "generate", return_value=first),
              patch.object(gd_blend, "scheduled_week", side_effect=[ValueError("stop"), "week"])):
            failed = schedule.run_due(None, self.settings, now=self.cut)
            self.assertEqual(failed["status"], "partial")
            self.assertEqual(failed["results"][0]["candidate_id"], "kept")
            self.assertEqual(failed["results"][1]["status"], "completed")
            retry = schedule.run_due(None, self.settings, now=self.cut)
            self.assertEqual(retry["results"][0]["period_id"], "week")
            self.assertNotIn("period_id", retry["results"][1])

    def test_month_end_rolls_forward_and_does_not_repeat(self):
        m = object.__new__(gd_metering.Metering)
        m.codes = {"a", "b", "c"}
        m.increments = {u: dict(zip("1234", ["-1", "6", "8", "10"])) for u in m.codes}
        values = list(map(str, range(1, 25)))
        users = [dict(user_code="a", values=values, gap=None), dict(user_code="b", gap="missing", values=[None]*24),
                 dict(user_code="c", values=["0"]*24, zeroed=True, gap=None)]
        for day in (date(2027, 2, 28), date(2028, 2, 29), date(2027, 4, 30)):
            users[0] = dict(user_code="a", values=values, gap=None)
            w = SimpleNamespace(day=day-timedelta(days=1))
            self.assertEqual(m.apply(users, w, {}), {})
            w.day = day
            w.history = {"a": {day.replace(day=i): {"amounts": list(map(Decimal, values))}
                               for i in range(1, day.day)}}
            w.valid = {"a": set(w.history["a"])}
            info = m.apply(users, w, {})
            self.assertEqual(info["a"]["added"], "7")
            self.assertEqual(info["b"]["added"], info["c"]["added"])
            self.assertEqual(users[1]["values"], [None]*24)
            self.assertEqual(users[2]["values"], ["0"]*24)
            self.assertAlmostEqual(sum(map(Decimal, users[0]["values"])), Decimal(307))
            self.assertEqual(Decimal(users[0]["values"][23]), 24+Decimal(7)*24/300)
            with self.assertRaisesRegex(ValueError, "重复"):
                m.apply(users, w, {})
