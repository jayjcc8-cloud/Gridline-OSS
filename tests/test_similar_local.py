from copy import deepcopy
from datetime import date
from decimal import Decimal
from unittest import TestCase

from src.modeling import similar_days, similar_local
from src.modeling.load_patterns import DAY


class LocalDistortion(TestCase):
    def setUp(self):
        self.day = date(2026, 12, 15)
        self.end = self.day-6*DAY
        self.refs = [self.end-10*DAY, self.end-11*DAY]
        self.recent = [self.end-i*DAY for i in range(3)]
        self.history = {u: {d: self.row(value) for d in self.refs+self.recent}
                        for u, value in (("A", 20), ("B", 20), ("C", 200))}
        for u in ("A", "B"):
            self.history[u][self.refs[1]] = self.row(0)

    @staticmethod
    def row(v):
        return {"record_status": "VALID", "amounts": [Decimal(v)]*24}

    def trial(self, users=("A",), *, excluded=(), gap=6):
        valid = {u: set(h) for u, h in self.history.items()}
        choice = similar_days.predict(self.history, valid, {}, self.refs, [])
        checks = [{"day": self.refs[0], "isolated_users": users}]
        before = deepcopy(choice)
        calendar = dict.fromkeys(self.refs+self.recent, "工")
        audit = {"candidates": [{"day": d, "score": i, "age": i}
                                for i, d in enumerate(self.refs+self.recent)]}
        result = similar_local.evaluate(choice, checks, self.history, valid, set(excluded),
                                        calendar, self.end+gap*DAY, self.end, audit)
        self.assertEqual(choice, before)
        for u in choice["predictions"].keys()-set(result["adjusted"]):
            self.assertEqual(choice["predictions"][u], result["predictions"][u])
        return result

    def test_only_the_flagged_user_moves_even_with_identical_profiles(self):
        result = self.trial()
        self.assertEqual(result["adjusted"], ["A"])
        self.assertEqual(result["marginal"]["fallback"], "insufficient_days")
        self.assertFalse(result["marginal"]["keep"])
        self.assertFalse(result["marginal"]["dates"])
        self.assertEqual(result["predictions"]["A"], ["12"]*24)
        self.assertEqual(result["predictions"]["B"], ["10"]*24)
        self.assertEqual(result["users"]["A"]["trial_weight_pct"], [60, 40])
        self.assertEqual(Decimal(result["users"]["A"]["trial_change_mwh"]), 48)

    def test_multiple_and_large_moves_are_held(self):
        result = self.trial(("A", "B"))
        self.assertFalse(result["adjusted"])
        self.assertEqual({r["reason"] for r in result["users"].values()}, {"collective_review"})
        del self.history["C"]
        result = self.trial()
        self.assertFalse(result["adjusted"])
        self.assertEqual(result["users"]["A"]["reason"], "impact_review")

    def test_incomplete_edited_old_and_conflicting_evidence_cannot_change_weights(self):
        self.assertEqual(self.trial(gap=8)["users"]["A"]["reason"], "stale")
        self.assertEqual(self.trial(excluded=self.recent[:1])["users"]["A"]["reason"], "sparse")
        self.history["A"][self.end]["sample_changes"] = ["changed"]
        self.assertEqual(self.trial()["users"]["A"]["reason"], "sparse")
        self.history["A"][self.end] = self.row(0)
        self.assertEqual(self.trial()["users"]["A"]["reason"], "mixed")
        self.history["A"][self.refs[0]]["source_record_status"] = "PARTIAL"
        self.assertEqual(self.trial()["users"]["A"]["reason"], "edited")

    def test_blocked_day_cannot_be_reintroduced_for_the_affected_account(self):
        for u in ("A", "B"):
            del self.history[u][self.refs[0]]
        result = similar_days.predict(self.history, {u: set(h) for u, h in self.history.items()}, {},
                                      self.refs, self.recent[:1], blocked={self.end: {"A"}})
        self.assertIn("A", result["missing"])
        self.assertEqual(result["sample_fallbacks"], {"B": [self.end]})

    def test_independent_portfolio_scenarios_can_override_account_evidence(self):
        for i in range(3, 7):
            d = self.end-i*DAY
            self.recent.append(d)
            for u, records in self.history.items():
                records[d] = self.row(200 if u == "C" else 0)
        result = self.trial()
        self.assertEqual(result["marginal"]["users"]["A"]["status"], "adverse")
        self.assertFalse(result["marginal"]["keep"])
        self.assertEqual(set(result["marginal"]["dates"]), set(map(str, self.recent[3:])))

    def test_daily_agreement_cannot_hide_a_shift_in_operating_hours(self):
        # The high reference and recent curves all total 480, on opposite half-days.
        self.history["A"][self.refs[0]]["amounts"] = [Decimal(40)]*12+[Decimal(0)]*12
        self.history["A"][self.end]["amounts"] = [Decimal(0)]*12+[Decimal(40)]*12
        result = self.trial()
        self.assertEqual(result["adjusted"], [])
        row = result["users"]["A"]
        self.assertEqual(row["reason"], "hourly_conflict")
        self.assertEqual(row["checks"][0]["hourly_absolute_mwh"],
                         {"first": "960", "second": "480", "equal": "720", "tilt": "768"})
        self.assertNotIn("marginal", result)

    def test_stale_comparisons_are_descriptive_and_do_not_propose_a_tilt(self):
        result = self.trial(gap=8)
        row = result["users"]["A"]
        self.assertEqual(row["reason"], "stale")
        self.assertFalse(result["adjusted"])
        for r in row["checks"]:
            self.assertEqual(r["hourly_absolute_mwh"], {"first": "0", "second": "480", "equal": "240"})
