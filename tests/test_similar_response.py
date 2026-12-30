from datetime import date
from decimal import Decimal
from unittest import TestCase

from src.modeling import similar_response
from src.modeling.load_patterns import DAY


class CollectiveResponse(TestCase):
    def setUp(self):
        self.end = date(2026, 12, 7)
        self.days = [self.end-7*i*DAY for i in range(4)]
        self.calendar = dict.fromkeys(self.days, "一")
        self.temps = {d: [24-2*(i % 2)]*4 for i, d in enumerate(self.days)}
        self.cities = dict.fromkeys("ABCDEF", "C")
        self.history = {u: {d: {"amounts": [Decimal(self.temps[d][0])]*24} for d in self.days}
                        for u in self.cities}
        self.users = {u: {"reason": "thermal", "reference_c": [22], "target_c": 24, "delta_mwh": ["1"]*6}
                      for u in self.cities}
        self.step = {"start": 6, "scale": "0.5"}
        self.trial = {"graded": {"status": "trial", "blocks": [self.step], "target_kind": "一"},
                      "last": self.end, "original_dates": [self.end-35*DAY],
                      "blocks": [{"start": 6, "users": self.users}]}

    def check_block(self, quarantine=()):
        return similar_response.evaluate(
            self.trial, self.history, {u: set(data) for u, data in self.history.items()}, set(quarantine),
            self.calendar, self.cities, {"C": self.temps})["blocks"][0]

    def test_no_date_reuse_and_either_temperature_direction(self):
        row = self.check_block()
        self.assertEqual(row["status"], "supported")
        pairs = row["same_kind"]["pairs"]
        self.assertEqual(len(pairs), 2)
        self.assertEqual({p[k] for p in pairs for k in ("from_day", "to_day")}, set(map(str, self.days)))
        self.assertEqual(Decimal(pairs[0]["without_largest_mwh"]), 60)
        for user in self.users.values():
            user.update(reference_c=[24], target_c=22, delta_mwh=["-1"]*6)
        cold = self.check_block()
        self.assertEqual(cold["status"], "supported")
        self.assertEqual(Decimal(cold["same_kind"]["pairs"][0]["net_mwh"]), -72)

    def test_other_day_types_cannot_supply_missing_monday(self):
        self.calendar = dict.fromkeys(self.days, "工")
        row = self.check_block()
        self.assertEqual(row["other_kinds"]["status"], "supported")
        self.assertEqual(row["status"], "insufficient")
        self.calendar[self.end] = "法1"
        self.assertEqual(self.check_block()["other_kinds"]["status"], "insufficient")

    def test_exclude_quarantine_reference_level_days_and_future(self):
        self.assertEqual(self.check_block([self.end])["status"], "insufficient")
        self.trial["original_dates"] = [self.days[1]]
        self.assertEqual(self.check_block()["status"], "insufficient")
        self.trial["original_dates"] = []
        self.users["A"]["days"] = [self.days[2]]
        self.assertEqual(self.check_block()["status"], "insufficient")
        self.users["A"].pop("days")
        self.trial["last"] = self.end-DAY
        self.assertEqual(self.check_block()["status"], "insufficient")

    def test_one_dominant_user_does_not_prove_direction(self):
        for rows in self.history.values():
            for d in self.days:
                rows[d]["amounts"] = [Decimal(10)]*24
        for d in self.days[::2]:
            for u, v in zip(self.cities, (60, 11, 11, 11, 4, 4), strict=True):
                self.history[u][d]["amounts"] = [Decimal(v)]*24
        row = self.check_block()
        self.assertEqual(row["status"], "mixed")
        pair = row["same_kind"]["pairs"][0]
        self.assertEqual(pair["agree"], 4)
        self.assertLess(Decimal(pair["without_largest_mwh"]), 0)
        for d in self.days[::2]:
            for rows in self.history.values():
                rows[d]["amounts"] = [Decimal(8)]*24
        self.assertEqual(self.check_block()["status"], "adverse")

    def test_core_fixed_and_dirty_or_nonthermal_mass_excluded(self):
        self.history["A"][self.end]["sample_changes"] = [1]
        row = self.check_block()
        self.assertEqual(row["same_kind"]["core_users"], 5)
        self.assertEqual([p["agree"] for p in row["same_kind"]["pairs"]], [5, 5])
        self.history["B"][self.days[-1]]["source_record_status"] = "INVALID"
        self.assertEqual(self.check_block()["status"], "insufficient")
        self.users["C"].update(reason="level", delta_mwh=["100"]*6)
        self.assertEqual(self.check_block()["same_kind"]["pairs"], [])

    def test_wrong_temperature_region_and_prior_hold(self):
        self.temps.update({d: [v[0]+8]*4 for d, v in self.temps.items()})
        self.assertEqual(self.check_block()["status"], "insufficient")
        self.step["scale"] = "0"
        self.assertEqual(self.check_block()["status"], "not_collective")
        self.step["start"] = 12
        with self.assertRaisesRegex(ValueError, "时段不一致"):
            self.check_block()
