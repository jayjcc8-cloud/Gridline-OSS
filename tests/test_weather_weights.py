"""Verify portfolio weights, publication cutoffs and holiday labels independently of weather ranking."""

import unittest
from datetime import date, datetime
from decimal import Decimal

from src.markets.guangdong.day_types import calendar_version, day_type, display_snapshot
from src.markets.guangdong.weather_weights import WeatherWeightGap, province_weights


def instant(day):
    return datetime.fromisoformat(day + "T10:00:00+08:00")


def record(value):
    return {"record_status": "VALID", "amounts": [Decimal(value)] * 24}


class WeightAndCalendarTest(unittest.TestCase):
    def setUp(self):
        self.recent = date(2026, 11, 22)
        self.prior = date(2026, 11, 21)
        self.roster = {"roster_version": "roster-a", "sources": [{"known_at": instant("2026-11-23").isoformat()}],
                       "relations": [{"user_code": u, "scope": "settlement_user", "valid_from": "2026-10-01",
                                      "weather_city_id": city, "weather_city_evidence": "计量点清册"}
                                     for u, city in [("甲", "GD_440100"), ("乙", "GD_440600"), ("丙", "GD_440600")]]}
        self.args = dict(cutoff=instant("2026-11-25"), members=["甲", "乙", "丙"], meter_scope="settlement_user",
                         delivery_date=date(2026, 11, 26), weight_basis="portfolio_actuals", roster=self.roster,
                         source={"revision": 3, "snapshot_id": "S3", "available_at": instant("2026-11-24").isoformat(),
                                 "semantics_available_at": instant("2026-11-20").isoformat()},
                         history={"甲": {self.prior: record(3), self.recent: record(12)}, "乙": {self.prior: record(1)},
                                  "丙": {self.prior: record(0), self.recent: record(0)}})

    def test_latest_common_day_preserves_zero_and_ignores_nonmembers(self):
        self.args["history"]["名单外"] = {self.prior: record(100)}
        weights = province_weights(**self.args)
        self.assertEqual(weights["observation_date"], self.prior.isoformat())
        self.assertEqual(weights["coverage"]["latest_missing_actual_users"], ["乙"])
        self.assertEqual((weights["cities"]["GD_440100"], weights["cities"]["GD_440600"]), ("72", "24"))
        self.assertEqual(weights["member_amounts"]["丙"]["mwh"], "0")
        self.assertEqual(weights["available_at"], self.args["source"]["available_at"])
        self.assertEqual(weights["version"], province_weights(**self.args)["version"])
        self.args["history"]["乙"][self.recent] = record(2)
        self.assertEqual(province_weights(**self.args)["observation_date"], self.recent.isoformat())

    def test_missing_city_incomplete_load_and_zero_total_remain_explainable(self):
        del self.roster["relations"][1]["weather_city_evidence"]
        self.args["history"]["乙"][self.prior]["amounts"][0] = None
        with self.assertRaises(WeatherWeightGap) as error:
            province_weights(**self.args)
        self.assertEqual(error.exception.evidence["coverage"]["missing_city_users"], ["乙"])
        self.assertEqual(error.exception.evidence["coverage"]["missing_actual_users"], ["乙"])
        self.roster["relations"][1]["weather_city_evidence"] = "电表关联"
        self.args["history"] = {u: {self.prior: record(0)} for u in self.args["members"]}
        with self.assertRaisesRegex(WeatherWeightGap, "合计为零"):
            province_weights(**self.args)

    def test_public_weights_must_have_been_published(self):
        public = {**self.args, "weight_basis": "published_city_consumption"}
        w = province_weights(**public)
        self.assertEqual(len(w["cities"]), 21)
        self.assertEqual(w["cities"]["GD_440100"], "1280.71")
        self.assertEqual(sum(map(Decimal, w["cities"].values())), Decimal("8731.07"))
        with self.assertRaises(WeatherWeightGap):
            province_weights(**{**public, "cutoff": instant("2025-12-09")})

    def test_announced_holidays_and_makeup_weekends(self):
        cutoff = instant("2026-11-25")
        for day, label in [("2023-12-30", "法1"), ("2024-01-01", "法"), ("2025-10-08", "法3"),
                           ("2026-02-14", "工"), ("2026-02-23", "法7"), ("2026-11-23", "一"),
                           ("2026-11-24", "工"), ("2026-11-28", "六"), ("2026-11-29", "日"),
                           ("2027-02-14", "工")]:
            self.assertEqual(day_type(date.fromisoformat(day), cutoff), label, day)
        self.assertEqual(calendar_version(date(2023, 12, 30), cutoff), calendar_version(date(2024, 1, 1), cutoff))
        with self.assertRaises(ValueError):
            day_type(date(2027, 1, 1), instant("2026-11-04"))

    def test_festival_dates_and_national_holiday_boundaries(self):
        cutoff = instant("2026-12-04")
        examples = {
            "2026-04-03":"工", "2026-04-04":"法1", "2026-04-05":"法", "2026-04-06":"法2", "2026-04-07":"工",
            "2026-04-30":"工", "2026-05-01":"法", "2026-05-02":"法2", "2026-05-05":"法5", "2026-05-06":"工",
            "2026-05-09":"工", "2026-02-15":"法1", "2026-02-16":"法1", "2026-02-17":"法", "2026-02-18":"法2",
            "2025-10-01":"法", "2025-10-06":"法", "2025-10-07":"法2", "2022-12-31":"法1", "2023-01-01":"法",
            "2027-04-05":"法", "2027-06-09":"法", "2027-06-10":"工",
        }
        for d, label in examples.items():
            self.assertEqual(day_type(date.fromisoformat(d), cutoff), label, d)

    def test_historical_candidate_display_preserves_frozen_evidence(self):
        day = "2026-04-05"
        snapshot = {"delivery_date": day, "cutoff":"2026-04-04T20:00:00+08:00", "day_type": "法2",
                    "calendar_versions":{day:"cn-office-2025-11-04-daytype-v1"},
                    "shared_reference_dates":["2026-01-02"], "calendar_basis":"按交付日和历史日的市场日型匹配：法2"}
        shown = display_snapshot(snapshot)
        self.assertEqual(shown["day_type"], "法")
        self.assertEqual(shown["calendar_basis"], "按交付日和历史日的市场日型匹配：法")
        self.assertEqual(shown["frozen_day_type"], snapshot["day_type"])
        self.assertEqual(snapshot["day_type"], "法2")
        for field in ("calendar_versions", "shared_reference_dates"):
            self.assertEqual(shown[field], snapshot[field])
        self.assertEqual(display_snapshot(shown), shown)
