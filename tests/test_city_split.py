"""City attribution split by 户号 while user-level curves stay whole."""

from decimal import Decimal
import unittest

from src.markets.city_weights import observed_city_weights
from src.markets.hainan.profile_roster import _city_split_rows


def curve(amount):
    return {"record_status": "VALID", "amounts": [Decimal(amount)] * 24}


class CitySplitTests(unittest.TestCase):
    def test_user_row_gets_per_account_city_portions(self):
        profiles = {"U": {"city_id": "HN_460100", "account_cities": {"A1": "HN_460100", "A2": "HN_460200"}}}
        rows = [{"user_code": "U", **curve("10")}]
        accounts = [
            {"user_code": "U", "account": "A1", "amounts": [Decimal("6")] * 24, "record_status": "VALID"},
            {"user_code": "U", "account": "A2", "amounts": [Decimal("4")] * 24, "record_status": "VALID"},
        ]
        result = _city_split_rows(rows, profiles, accounts)
        self.assertEqual(result, [{"user_code": "U", **curve("10"),
                                   "city_splits": {"HN_460100": Decimal("144"), "HN_460200": Decimal("96")}}])

    def test_split_weights_count_each_city_share_and_unmapped_account(self):
        rows = [
            {"user_code": "U", **curve("10"),
             "city_splits": {"HN_460100": Decimal("144"), "HN_460200": Decimal("96")}},
            {"user_code": "V", **curve("5")},
            {"user_code": "W", **curve("2"), "city_splits": {"HN_460100": Decimal("36"), None: Decimal("12")}},
        ]
        cities = {"V": "HN_460100"}
        evidence = {"city_names": {"HN_460100": "东", "HN_460200": "西"}}
        weights = observed_city_weights(rows, cities, dict(evidence))
        self.assertEqual(weights["cities"], {"HN_460100": "300", "HN_460200": "96"})
        self.assertEqual(weights["city_users"], {"HN_460100": 3, "HN_460200": 1})
        self.assertEqual(weights["coverage"], {
            "expected_users": 3, "mapped_users": 3,
            "missing_actual_users": [], "missing_city_users": ["W"],
            "negative_users": {}, "negative_mwh": "0",
            "unmapped_mwh": "12", "mapped_mwh": "396"})

    def test_positive_total_cannot_create_a_negative_city_weight(self):
        profiles = {"U": {"account_cities": {"A": "HN_460100", "B": "HN_460200"}}}
        rows = [{"user_code": "U", **curve("2")}, {"user_code": "V", **curve("1")}]
        accounts = [{"user_code": "U", "account": "A", **curve("3")},
                    {"user_code": "U", "account": "B", **curve("-1")}]
        weights = observed_city_weights(_city_split_rows(rows, profiles, accounts), {"V": "HN_460100"},
                                        {"city_names": {"HN_460100": "东", "HN_460200": "西"}})
        self.assertEqual(weights["cities"], {"HN_460100": "24", "HN_460200": "0"})
        self.assertEqual(weights["coverage"]["missing_actual_users"], ["U"])

    def test_account_sum_mismatch_marks_user_partial(self):
        profiles = {"U": {"account_cities": {"A1": "HN_460100", "A2": "HN_460200"}}}
        rows = [{"user_code": "U", **curve("10")}]
        accounts = [
            {"user_code": "U", "account": "A1", "amounts": [Decimal("6")] * 24, "record_status": "VALID"},
            {"user_code": "U", "account": "A2", "amounts": [Decimal("3")] * 24, "record_status": "VALID"},
        ]
        result = _city_split_rows(rows, profiles, accounts)
        self.assertEqual(result[0]["record_status"], "PARTIAL")
