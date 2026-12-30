from datetime import date
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

from src.modeling import adaptive
from src.modeling import similar_correction as model
from src.modeling.load_patterns import DAY


class ReferenceCorrection(TestCase):
    def setUp(self):
        self.end = date(2026, 12, 9)
        self.day = self.end+6*DAY
        self.days = [self.end-i*DAY for i in range(50)]
        self.refs = [self.days[20]]
        self.calendar = dict.fromkeys(self.days, "工")
        self.obs = {d: [20+i % 9]*4 for i, d in enumerate(self.days)}
        self.forecast = {self.day: {"blocks": [26]*4}}
        self.history = {"A": {d: {"amounts": [Decimal(y[0])]*24} for d, y in self.obs.items()}}
        self.base = {"A": ["22"]*24}
        self.choice = {"reference_dates": self.refs, "predictions": self.base, "missing": {}, "sample_fallbacks": {}}
        self.quarantine = set()

    def trial(self, disputed=()):
        return model.evaluate(self.choice, self.history, {u: set(rows) for u, rows in self.history.items()},
                              self.quarantine, self.calendar, self.day, self.end, {"A": "C"},
                              {"C": self.obs}, {"C": self.forecast}, disputed)

    def test_supported_response_preserves_original_and_both_limits(self):
        r = self.trial()
        self.assertEqual(r["block_counts"], {"thermal": 4})
        row = r["blocks"][0]["users"]["A"]
        self.assertEqual(row["pairs"], 41)
        self.assertEqual(Decimal(row["ratio"]), model.USER_LIMIT)
        self.assertTrue(all(0 < Decimal(x) <= Decimal(".22") for x in row["delta_mwh"]))
        self.assertEqual(self.base["A"], ["22"]*24)
        self.assertEqual(r["action"], "manual_review")

    def test_validation_honors_settlement_gap_and_excludes_reference(self):
        with patch.object(adaptive, "_slope", wraps=adaptive._slope) as slope:
            self.trial()
        dates = adaptive.weekly_dates({d: [] for d in self.days if d not in self.refs}, self.calendar, self.obs)
        for (a, d), call in zip(dates[-10:], slope.call_args_list[:10], strict=True):
            self.assertEqual(len(call.args[0]), sum(b <= d-6*DAY for _, b in dates))
            self.assertNotIn(self.refs[0], (a, d))
        self.assertEqual(len(slope.call_args_list[10].args[0]), len(dates))

    def test_no_extrapolation_or_stale_update(self):
        self.forecast[self.day]["blocks"] = [31]*4
        self.assertEqual(self.trial()["block_counts"], {"outside_support": 4})
        self.day = self.end+8*DAY
        self.assertEqual(self.trial()["status"], "unavailable")

    def test_no_edit_no_fallback_no_double_count(self):
        self.history["A"][self.refs[0]]["sample_changes"] = [1]
        self.assertEqual(self.trial()["skipped_users"], {"invalid_reference": 1})
        self.assertEqual(self.trial({"A"})["skipped_users"], {"disputed": 1})
        self.choice["sample_fallbacks"] = {"A": [self.days[3]]}
        self.assertEqual(self.trial()["skipped_users"], {"fallback": 1})
        self.quarantine.add(self.refs[0])
        with self.assertRaisesRegex(ValueError, "隔离"):
            self.trial()

    def test_level_requires_newer_same_kind_nearby_weather_and_agreement(self):
        self.forecast[self.day]["blocks"] = [22]*4
        for d in self.days:
            self.obs[d] = [28]*4
        self.obs[self.refs[0]] = [22]*4
        for d in self.days[:3]:
            self.obs[d] = [22]*4
            self.history["A"][d]["amounts"] = [Decimal(23)]*24
        r = self.trial()
        self.assertEqual(r["block_counts"], {"level": 4})
        self.assertEqual(r["blocks"][0]["users"]["A"]["days"], self.days[:3])
        self.history["A"][self.end]["amounts"][0] = Decimal(10)
        self.assertEqual(self.trial()["block_counts"]["mixed_level"], 1)
        self.calendar[self.end] = "日"
        self.assertEqual(self.trial()["block_counts"], {"no_recent_match": 4})
        self.calendar[self.end] = "工"
        self.quarantine.add(self.days[1])
        self.assertEqual(self.trial()["block_counts"], {"no_recent_match": 4})

    def test_gross_limit_even_when_moves_cancel(self):
        base = {u: [Decimal(10)]*24 for u in "AB"}
        rows = {u: {"ratio": ratio, "reason": "level", "base_mwh": "60"}
                for u, ratio in zip(base, (".1", "-.1"), strict=True)}
        block = model._limit(base, rows, 0)
        self.assertEqual(Decimal(block["scale"]), Decimal(".1"))
        self.assertEqual(sum(abs(Decimal(r["delta_mwh"][0])) for r in rows.values()), Decimal(".20"))

    def test_majority_vote_halves_before_portfolio_limit(self):
        base = {str(i): [Decimal(10)]*24 for i in range(5)}
        rows = {u: {"ratio": ".01", "reason": "thermal", "base_mwh": "60"} for u in base}
        block = model._limit(base, rows, 0)
        self.assertTrue(block["votes"]["thermal"]["vote"])
        self.assertEqual(Decimal(rows["0"]["delta_mwh"][0]), Decimal(".05"))

    def test_one_hour_flip_or_loss_of_support_holds_the_entire_block(self):
        def block(values):
            return {"start": 6, "users": {"A": {"delta_mwh": values}}}
        mid = block(["1"]*6)
        for v in ("0", "-1"):
            cold = block(["1", v, "1", "1", "1", "1"])
            check = model._sensitivity(mid, cold, mid)
            self.assertEqual((check["status"], check["conflict_hours"]), ("hold", [7]))
        self.assertEqual(model._sensitivity(mid, mid, mid)["status"], "review")
        self.assertEqual(model._sensitivity(block(["0"]*6), mid, mid)["status"], "unchanged")

    def test_perturbation_extrapolation_does_not_clear_review(self):
        self.forecast[self.day]["blocks"] = [28]*4
        trial = self.trial()
        self.assertEqual(trial["blocks"][0]["sensitivity"]["status"], "hold")
        self.assertEqual(self.forecast[self.day]["blocks"], [28]*4)
