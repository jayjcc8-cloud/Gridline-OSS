"""As-of Hainan event checks, independent of post-delivery labels and of private customer data."""

from collections import Counter
from copy import deepcopy
from datetime import UTC, date, datetime
from decimal import Decimal
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch

from src.markets import LOCAL
from tests.hainan_models import hainan_forward as forward

events = forward.hainan_events
DAY = forward.DAY
CUT = datetime(2026, 12, 29, 12, tzinfo=LOCAL)
END = CUT.date() - 4 * DAY
TARGET = CUT.date() + DAY
CITY = "HN_460100"


def forecast(day, level, cutoff=CUT):
    return dict(date=str(day), blocks=[level] * 4, issued_at=(cutoff - DAY).isoformat(),
                available_at=cutoff.isoformat(), source_version="one")


def hours(total):
    return [Decimal(str(total))] + [Decimal(0)] * 23


def window():
    days = {END - i * DAY for i in range(events.DAYS)}
    return SimpleNamespace(
        day=TARGET, cutoff=CUT, end=END, received=END, calendar=dict.fromkeys(days, "工"),
        cities={"a": CITY}, issued={CITY: {TARGET: forecast(TARGET, 20.), TARGET - DAY: forecast(TARGET - DAY, 20.)}},
        observed={CITY: {d: [20.] * 4 for d in days}}, valid={"a": days}, issues={},
        history={"a": {d: {"amounts": hours(20)} for d in days}},
    )


class EventBoundaries(TestCase):
    def test_incompatible_units_and_non_hourly_rain_are_not_judged_as_hourly_extremes(self):
        point = dict(units={"wind_speed_10m": "km/h", "precipitation": "mm"},
                     wind_speed_10m=50, precipitation=23, interval_hours=6)
        cells = events._measurements(point)
        self.assertIsNone(cells[events.RAIN_FIELD])
        self.assertIsNone(cells[events.FIELD["wind_speed_10m_ms"]])
        self.assertEqual(events._measurements(dict(point, interval_hours=1))[events.RAIN_FIELD], 23)

    def test_hourly_peaks_include_the_threshold_and_do_not_require_portfolio_alert(self):
        def point(h):
            return ({1: 35, 2: 12}.get(h, 20), None, None, None, 20 if h == 3 else 0,
                    Decimal("10.8") if h == 4 else None)

        points = [point(h) for h in range(24)]
        checks = events._extremes({CITY: points}, Counter({CITY: 1}), 10.)
        for hour, key in enumerate(("heat", "cold", "rain", "wind"), start=1):
            check = checks[key]
            self.assertEqual((check["share"], check["coverage"]), (.1, .1))
            self.assertEqual(check["places"][0]["hour"], hour)
        self.assertEqual(checks["wind"]["places"][0]["hours"], 1)
        checks = events._extremes({CITY: [point(0)] * 24}, Counter({CITY: 10}), 10.)
        self.assertEqual(checks["wind"]["coverage"], 0.)
        self.assertIsNone(checks["wind"]["share"])
        self.assertEqual(checks["heat"]["share"], 0.)

    def test_published_calendar_includes_overlapping_tags_and_dates_of_visible_holidays(self):
        tags = lambda d: events.calendar(date.fromisoformat(d), CUT)["tags"]
        self.assertEqual(tags("2026-12-31"), ["节前一日"])
        self.assertEqual(tags("2027-01-03"), ["假期"])
        self.assertEqual(tags("2027-01-04"), ["节后首日"])
        self.assertEqual(tags("2026-01-04"), ["调休上班", "节后首日"])
        self.assertEqual(tags("2026-02-14"), ["调休上班", "节前一日"])
        self.assertEqual(tags("2026-02-28"), ["调休上班"])
        self.assertEqual(events.calendar(date(2027, 1, 1), CUT.replace(month=11, day=5))["tags"], ["日历待核"])
        self.assertEqual(events.calendar(date(2026, 2, 25), CUT.replace(month=2, day=24),
                                         date(2026, 2, 20))["recent_holidays"],
                         ["2026-02-18", "2026-02-19", "2026-02-20"])

    def test_full_portfolio_denominator_unknown_and_inclusive_boundary(self):
        for yes, no, value in ((25, 0, True), (24, 76, False), (20, 75, None),
                               (20, 76, False), (0, 0, None), (100, 0, True)):
            with self.subTest(yes=yes, no=no):
                test = events._exposure({"a": yes, "b": no}, 100., {"a": True, "b": False})
                self.assertIs(test["trigger"], value)
                self.assertEqual(test["coverage"], (yes + no) / 100)
        self.assertIsNone(events._exposure({}, 0, {})["trigger"])


@skipUnless(find_spec("numpy"), "使用本机负荷研究环境运行")
class EventReview(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        (self.root / "weather_forecasts.csv.gz").touch()
        self.enterContext(patch.object(events, "weather_directory", return_value=self.root))
        self.batches = self.enterContext(patch.object(events.weather, "batches", return_value=[]))
        self.previous = self.enterContext(patch.object(events.pattern_inputs, "_temperatures", return_value=({}, {})))
        self.w = window()
        self.profiles = {"a": {"source_names": ["仅本机查看"], "industry": "建筑业"}}
        self.curves = {"a": ["1"] * 24}

    def screen(self):
        return events.screen(self.w, self.profiles, self.curves, {})

    def recent(self, *totals):
        for i, value in enumerate(reversed(totals)):
            self.w.history["a"][END - i * DAY] = {"amounts": hours(value)}

    def test_all_hours_raw_uninterrupted_strict_low_and_inclusive_exit(self):
        self.recent(0, 0, 14)
        self.assertEqual(self.screen()["operating"]["alerts"], [])
        self.recent(0, 0, 13.99)
        op = self.screen()["operating"]
        self.assertEqual((op["large"], op["complete"]), (1, 1))
        self.assertEqual(op["alerts"][0]["kinds"], ["连续低位"])
        self.assertEqual(op["alerts"][0]["low_line_mwh"], 14)
        self.recent(1, 1, 1, 10, 12, 17.99)
        self.assertEqual(self.screen()["operating"]["alerts"], [])
        self.recent(1, 1, 1, 10, 12, 18)
        self.assertEqual(self.screen()["operating"]["alerts"][0]["kinds"], ["低位后回升"])
        self.recent(15, 19, 0)
        self.assertEqual(self.screen()["operating"]["alerts"][0]["kinds"], ["最新日归零"])

    def test_incomplete_histories_are_not_patched_with_zero_or_scored_as_a_shutdown(self):
        self.recent(2, 2, 2)
        for bad in ({"amounts": hours(-1)}, {"amounts": hours(5)[:23]}, {"amounts": hours("NaN")},
                    {"amounts": [None] * 24}, {"sample_changes": ["估补"]}, {"source_record_status": "ESTIMATE"}):
            with self.subTest(bad=list(bad)), patch.dict(self.w.history["a"][END - 25 * DAY], bad):
                op = self.screen()["operating"]
                self.assertEqual((op["complete"], op["alerts"]), (0, []))
        with patch.dict(self.profiles["a"], history_review=True):
            self.assertEqual(self.screen()["operating"]["complete"], 0)
        with patch.dict(self.w.issues, a="范围待核"):
            self.assertEqual(self.screen()["operating"]["complete"], 0)
        self.w.valid["a"].remove(END - 6 * DAY)
        self.assertEqual(self.screen()["operating"]["alerts"], [])

    def test_low_and_rebound_can_coexist_for_one_account_and_keep_the_reference(self):
        self.recent(0, 0, 0, 0.04)
        before = deepcopy((self.w, self.curves, self.profiles))
        data = events.screen(self.w, self.profiles, self.curves, {"a": {"mode": "holiday"}})
        self.assertEqual((self.w, self.curves, self.profiles), before)
        alert, = data["operating"]["alerts"]
        self.assertEqual(alert["kinds"], ["连续低位", "连续全零后转正"])
        self.assertEqual(alert["forecast_mwh"], 24)
        self.assertNotIn("proposed", alert)
        self.assertNotIn("actual", alert)
        self.assertIn("仅本机查看", str(events.details(data)))
        brief = events.summary(data)
        self.assertNotIn("仅本机查看", str(brief))
        self.assertIn("工况待核 1 户", brief["title"])
        self.assertIn("同户多项信号合并后共 1 户", str(brief))
        self.assertIn("避免重复调整", str(brief))

    def test_zero_baseline_and_small_customer_return_require_measured_consecutive_zeros(self):
        self.recent(*([0] * events.DAYS))
        op = self.screen()["operating"]
        self.assertEqual((op["three_zero_days"], op["large"], op["alerts"]), (1, 0, []))
        self.recent(0, 0, 0, 1)
        self.assertEqual(self.screen()["operating"]["alerts"][0]["kinds"], ["连续全零后转正"])
        self.w.valid["a"].remove(END - 3 * DAY)
        self.assertEqual(self.screen()["operating"]["alerts"], [])
        self.w.valid["a"].clear()
        self.assertEqual(self.screen()["operating"]["three_zero_days"], 0)

    def test_overlapping_daily_signals_count_each_customer_once_and_keep_private_reference_scope(self):
        other = "HN_460200"
        self.w.cities.update(b=CITY, c=other, multi=CITY, d=other)
        self.profiles.update(b={"industry": "仅本机行业"}, multi={"account_cities": {"1": CITY, "2": other}})
        self.curves = {u: hours(n) for u, n in (("a", 25), ("b", 5), ("c", 10), ("multi", 60), ("d", 0))}
        self.w.issued[CITY][TARGET] = forecast(TARGET, 16.)
        self.w.issued[other] = {TARGET: forecast(TARGET, 19.), TARGET - DAY: forecast(TARGET - DAY, 20.)}
        self.w.observed[other] = deepcopy(self.w.observed[CITY])
        refs = {u: {"mode": "holiday"} for u in ("a", "c", "multi", "d")}
        review = events.screen(self.w, self.profiles, self.curves, refs)
        weather = review["weather"]
        self.assertEqual(weather["checks"]["cold"]["share"], .4)
        self.assertEqual(weather["checks"]["drop"]["share"], .3)
        self.assertEqual(weather["daily_scope"], dict(
            users=3, mwh=40., share=.4, reference_users=2, reference_mwh=35.,
            industries={"建筑业": 25., "仅本机行业": 5., "行业未标明": 10.},
        ))
        brief = str(events.summary(review))
        self.assertIn("已知涉及预测电量 40.0%", brief)
        self.assertNotIn("仅本机行业", brief)
        detail = str(events.details(review))
        self.assertIn("其中 2 户、35.000 MWh", detail)
        self.assertIn("仅本机行业", detail)
        self.curves["multi"] = hours(200)
        self.assertIsNone(self.screen()["weather"]["daily_scope"])

    def test_weather_uses_pinned_city_rain_vintage_and_24_hours(self):
        chosen = self.w.issued[CITY][TARGET]
        source = {k: v for k, v in chosen.items() if k != "blocks"}
        def cells(rain):
            return {(CITY, h): (20., None, None, None, rain if h == 0 else 0.) for h in range(24)}

        self.batches.return_value = [(TARGET, dict(source, source_version="different"), cells(100)),
                                     (TARGET, source, cells(None))]
        wet = self.screen()["weather"]["checks"]["wet"]
        self.assertEqual(wet, dict(share=None, coverage=0., trigger=None))
        self.batches.return_value = [(TARGET, source, cells(25.))]
        wx = self.screen()["weather"]
        self.assertTrue(wx["checks"]["wet"]["trigger"])
        self.assertEqual(wx["extremes"]["rain"]["places"][0]["hour"], 0)
        self.assertIsNone(wx["extremes"]["wind"]["share"])
        self.assertFalse(wx["checks"]["cold"]["trigger"])
        self.assertFalse(wx["checks"]["hot"]["trigger"])
        self.assertEqual(wx["cities"][0]["rain_mm"], 25)
        chosen["blocks"][0] = 18.
        with self.assertRaisesRegex(ValueError, "原气温批次"):
            self.screen()

    def test_optional_archive_outage_keeps_operating_alerts_and_known_daily_weather(self):
        self.batches.side_effect = OSError
        self.previous.side_effect = EOFError
        self.recent(0, 0, 0, 1)
        self.w.issued[CITY][TARGET] = forecast(TARGET, 16)
        with self.assertLogs(events.logger, "WARNING"):
            data = self.screen()
        wx = data["weather"]
        self.assertIsNone(wx["checks"]["wet"]["trigger"])
        self.assertTrue(wx["checks"]["drop"]["trigger"])
        self.assertIn("降温 ≥3℃", events.summary(data)["title"])
        self.assertEqual(len(wx["unassessed_days"]), 4)
        self.assertIn("连续全零后转正", str(events.details(data)))
        self.assertNotIn("仅本机查看", str(events.summary(data)))

    def test_quarantined_tail_and_beijing_clock_are_explicit(self):
        self.w.received = END + DAY
        self.w.calendar[END + DAY] = "工"
        self.w.cutoff = CUT.replace(hour=1).astimezone(UTC)
        for rec in self.w.issued[CITY].values():
            rec["available_at"] = self.w.cutoff.isoformat()
        data = self.screen()
        self.assertEqual(max(self.previous.call_args.kwargs["day_cutoffs"]), CUT.date())
        self.assertIn("最新可用负荷只到 " + str(END), str(events.summary(data)))

    def test_cross_city_missing_history_and_unknown_previous_forecast_are_per_indicator(self):
        self.w.issued[CITY][TARGET] = forecast(TARGET, 17.)
        self.w.observed[CITY].pop(END - 21 * DAY)
        checks = self.screen()["weather"]["checks"]
        self.assertIsNone(checks["cold"]["trigger"])
        self.assertTrue(checks["drop"]["trigger"])
        self.w.issued[CITY][TARGET] = forecast(TARGET, 23.)
        self.assertTrue(self.screen()["weather"]["checks"]["rise"]["trigger"])
        self.w.issued[CITY].pop(TARGET - DAY)
        self.assertIsNone(self.screen()["weather"]["checks"]["rise"]["trigger"])
        self.profiles["a"]["account_cities"] = {"first": CITY, "second": "HN_460200"}
        self.assertTrue(all(t["trigger"] is None for t in self.screen()["weather"]["checks"].values()))
        self.curves["a"] = ["0"] * 24
        self.assertEqual(self.screen()["weather"]["status"], "资料不足")

    def test_previously_cold_forecast_is_context_until_load_visible_not_todays_alert(self):
        cold = END + DAY
        noon = datetime.combine(END, forward.NOON, LOCAL)
        self.previous.return_value = ({}, {CITY: {cold: forecast(cold, 15, noon)}})
        self.w.issued[CITY][TARGET] = forecast(TARGET, 20.)
        wx = self.screen()["weather"]
        self.assertEqual(wx["cold_days"], [str(cold)])
        self.assertFalse(wx["checks"]["cold"]["trigger"])
        limits = self.previous.call_args.kwargs["day_cutoffs"]
        self.assertEqual(limits[cold], noon)
        self.assertEqual(max(limits), CUT.date())
        self.previous.return_value = ({}, {CITY: {cold: forecast(cold, 15, noon + DAY)}})
        with self.assertRaisesRegex(ValueError, "截止"):
            self.screen()

    def test_no_future_load_weather_or_estimate_crosses_cutoff(self):
        for mapping in (self.w.history["a"], self.w.observed[CITY], self.w.calendar):
            with patch.dict(mapping, {END + DAY: []}), self.assertRaisesRegex(ValueError, "越界"):
                self.screen()
        entry = self.w.issued[CITY][TARGET]
        for change in (dict(issued_at=(CUT + DAY).isoformat()), dict(available_at=(CUT + DAY).isoformat()),
                       dict(available_at=CUT.replace(tzinfo=None).isoformat()), dict(date=str(END))):
            with patch.dict(entry, change), self.assertRaises(ValueError):
                self.screen()
        with patch.dict(entry, available_at=(CUT + DAY).isoformat()), self.assertLogs(events.logger, "WARNING"):
            data = events.review(self.w, self.profiles, self.curves, {})
        self.assertTrue(data["unavailable"])
        self.assertNotIn("未触发", str(events.summary(data)))
