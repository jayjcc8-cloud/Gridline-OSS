from datetime import date, datetime
from decimal import Decimal
import unittest

from src.forecast.reference_weather import default_manual_basis
from src.markets.city_weights import WeatherWeightGap, observed_city_weights
from src.markets.profiles import complete_usage, ranked_profiles, typical_curves


def reading(code, day, amounts):
    return {"user_code": code, "reading_date": date.fromisoformat(day), "record_status": "VALID",
            "amounts": [Decimal(v) if v is not None else None for v in amounts]}


class UserProfileTests(unittest.TestCase):
    def test_usage_order_includes_the_directory_and_uses_only_complete_original_days(self):
        rows = [
            reading("A", "2026-12-01", ["1.00000000000000000000000000001"]+[0]*23),
            reading("B", "2026-12-01", [1]+[0]*23),
            reading("C", "2026-12-01", [0]*24),
            reading("D", "2026-12-01", [-1]+[0]*23),
            reading("B", "2026-12-02", [3]+[0]*23),
            reading("E", "2026-12-02", [None]+[9]*23),
            reading("F", "2026-12-01", [1]+[0]*23),
            {**reading("A", "2026-12-02", [99]*24), "record_status":"PARTIAL"},
        ]
        users = [{"user_code": code} for code in "GFEDCBA"]
        ranked = ranked_profiles(users, complete_usage(rows))
        self.assertEqual([u["user_code"] for u in ranked], list("BAFCDEG"))
        self.assertEqual([(u["rank_mwh"],u["complete_days"]) for u in ranked],
                         [("2",2),("1.00000000000000000000000000001",1),("1",1),("0",1),("-1",1),(None,0),(None,0)])
        tied = ranked_profiles(users,complete_usage([r for r in rows if r["reading_date"]==date(2026,12,1)]))
        self.assertEqual([u["user_code"] for u in tied],list("ABFCDEG"))

    def test_day_type_means_include_makeup_work_and_keep_signed_readings(self):
        hours = list(range(-2, 22))
        rows = [reading("A", "2026-10-10", hours), reading("A", "2026-10-13", [0]*24),
                reading("A", "2026-10-01", [3]*24), reading("A", "2026-10-02", [2]*24),
                reading("A", "2026-10-12", [1]*24), reading("A", "2026-10-17", [2]*24),
                reading("A", "2026-10-18", [2]*24), reading("A", "2026-10-14", [None]+[0]*23)]
        result = typical_curves(rows, datetime.fromisoformat("2026-12-04T10:00:00+08:00"))
        curves = {c["day_type"]: c for c in result["curves"]}
        self.assertEqual(set(curves), {"工", "一", "六", "日", "法", "法2"})
        self.assertEqual(curves["工"]["count"], 2)
        self.assertEqual(curves["工"]["dates"], [rows[0]["reading_date"], rows[1]["reading_date"]])
        self.assertEqual(list(map(Decimal, curves["工"]["hours"])), [Decimal(v)/2 for v in hours])
        self.assertEqual(Decimal(curves["工"]["daily_mean"]), Decimal(sum(hours))/2)
        self.assertEqual(result["excluded"], {"incomplete": 1})

    def test_weight_denominator_and_unallocated_energy(self):
        values = {"A": [5]*24, "B": [0]*24, "C": [-1]+[3]*23, "D": [2]*24,
                  "E": [-1]*24, "F": ["NaN"]+[1]*23}
        rows = [reading(k, "2026-11-30", v) for k, v in values.items()]
        cities = {"A":"east", "B":"east", "C":"west", "E":"west", "F":"east"}
        evidence = {"city_names": {"east":"东", "west":"西"}}
        weights = observed_city_weights(rows, cities, dict(evidence))
        self.assertEqual(weights["cities"], {"east":"120", "west":"68"})
        self.assertEqual(weights["city_users"], {"east":2, "west":1})
        self.assertEqual(weights["coverage"], {
            "expected_users":6, "mapped_users":3, "missing_actual_users":["F"], "missing_city_users":["D"],
            "negative_users":{"E":"-24"}, "negative_mwh":"-24", "unmapped_mwh":"48", "mapped_mwh":"188"})
        self.assertEqual(weights, observed_city_weights(list(reversed(rows)), cities, dict(evidence)))
        with self.assertRaises(WeatherWeightGap):
            observed_city_weights(rows, {}, dict(evidence))

    def test_hainan_retail_default_and_original_candidate_replay(self):
        self.assertEqual(default_manual_basis("hainan", "海南零售", "roster"), "roster_city_actuals")
        self.assertEqual(default_manual_basis("hainan", "海南零售", "roster", {"params":{}}), "portfolio_actuals")
        self.assertEqual(default_manual_basis("hainan", "历史样本", "sample"), "portfolio_actuals")
