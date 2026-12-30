from copy import deepcopy
from datetime import date
from decimal import Decimal
from unittest import TestCase

from src.modeling import similar_balance
from src.modeling import similar_redistribute as rr
from src.modeling.load_patterns import DAY


class RedistributionTests(TestCase):
    def setUp(self):
        self.end = date(2026, 11, 3)
        self.dates = [self.end-i*DAY for i in range(6)]
        self.calendar = dict.fromkeys(self.dates, "工")
        self.history = {u: {d: {"amounts": [Decimal(x)]*24} for d in self.dates}
                        for u, x in [("a", 80), ("b", 120), ("c", 120)]}
        self.valid = {u: set(self.dates) for u in self.history}
        self.anchor = {u: ["100"]*22+["0", "-1"] for u in self.history}
        self.proposal = {u: ["101"]*12+["99"]*6+["100"]*4+["0", "-1"] for u in self.history}
        self.base = {"reference_dates": self.dates[:2], "predictions": self.anchor, "sample_fallbacks": {}}
        self.users = {u: {"class": "thermal" if u != "c" else "periodic"} for u in self.history}

    def run_trial(self, gap=6):
        trial = {"status": "trial", "users": self.users,
                 "variants": {"kind_protected": {"anchor": self.dates[:2], "predictions": self.proposal},
                              "keep_alert": {"predictions": self.anchor}}}
        original = deepcopy(trial)
        rr.extend(trial, self.end+gap*DAY, self.end, "工", self.calendar, self.history, self.valid,
                  dict.fromkeys(self.users, 100), self.base)
        for k, v in original["variants"].items():
            self.assertEqual(trial["variants"][k], v)
        return trial

    def test_conserve_hourly_totals_and_cap(self):
        trial = self.run_trial()
        for k in rr.VARIANTS:
            p = trial["variants"][k]["predictions"]
            for h in range(24):
                self.assertEqual(sum(Decimal(v[h]) for v in p.values()),
                                 sum(Decimal(v[h]) for v in self.proposal.values()))
                for u, row in p.items():
                    x, y, z = map(Decimal, (self.anchor[u][h], self.proposal[u][h], row[h]))
                    self.assertLessEqual(abs(z-x), max(0, x)*Decimal(".03"))
                    if x == y:
                        self.assertEqual(z, x)
                    if k != "two_way_share":
                        self.assertGreaterEqual((z-x)*(y-x), 0)
        row = trial["variants"]["class_share"]["predictions"]
        self.assertEqual(row["c"], self.proposal["c"])
        self.assertEqual([Decimal(row[u][0]) for u in "ab"], [100, 102])
        self.assertEqual([Decimal(row[u][12]) for u in "ab"], [98, 100])
        self.assertNotEqual(trial["variants"]["pool_share"]["predictions"]["c"], row["c"])
        self.assertEqual(trial["variants"]["leader_share"]["predictions"], self.proposal)
        self.assertEqual(Decimal(trial["variants"]["two_way_share"]["predictions"]["a"][0]), 99)

    def test_future_edited_and_selected_days_cannot_supply_evidence(self):
        future = self.end+DAY
        self.history["a"][future] = {"amounts": [Decimal(80)]*24}
        self.calendar[future] = "工"
        self.valid["a"].add(future)
        self.history["a"][self.dates[-1]]["sample_changes"] = ["edited"]
        self.calendar[self.dates[-2]] = "六"
        trial = self.run_trial()
        self.assertEqual(trial["redistribution"]["eligible"], 2)
        self.assertEqual(trial["variants"]["class_share"]["predictions"], self.proposal)

    def test_indirect_and_stale_accounts_keep_the_input(self):
        self.base["sample_fallbacks"]["a"] = self.dates[-2:]
        for trial in (self.run_trial(), self.run_trial(8)):
            for key in rr.VARIANTS:
                self.assertEqual(trial["variants"][key]["predictions"], self.proposal)
        self.assertEqual(trial["redistribution"]["status"], "stale")

    def test_reject_bad_roster_reference_or_cap(self):
        self.proposal["a"][0] = "104"
        with self.assertRaisesRegex(ValueError, "上限"):
            self.run_trial()
        self.base["reference_dates"] = [self.end+DAY]
        with self.assertRaisesRegex(ValueError, "交付前"):
            self.run_trial()
        del self.proposal["a"]
        with self.assertRaisesRegex(ValueError, "名单"):
            self.run_trial()

    def test_weekly_band_contract_is_preserved_and_matching_is_order_independent(self):
        limits = {"b": [1]*24, "a": [1]*24, "c": [-1]*24}
        labels = dict.fromkeys(limits, "thermal")
        with self.assertRaisesRegex(ValueError, "周波动"):
            similar_balance.match(limits, labels)
        result = similar_balance.match_groups(limits, labels)
        self.assertEqual(result, similar_balance.match_groups(dict(reversed(limits.items())), labels))
        self.assertEqual(sum(row[0] for row in result.values()), 0)
