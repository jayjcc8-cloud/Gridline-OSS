from contextlib import nullcontext
from datetime import date, datetime
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

from src.markets import LOCAL, history
from src.modeling import similar_days as sd
from src.modeling.load_patterns import DAY
from src.portfolio import rosters
from tests import verify_similar_days as verifier


class SimilarDays(TestCase):
    def setUp(self):
        self.day = date(2026, 12, 15)
        self.end = self.day-6*DAY
        self.old = self.end-28*DAY
        self.dates = [self.end, self.old]
        self.issued = {"C": {self.day: {"blocks": [28]*4}}}
        self.observed = {"C": {self.end: [22]*4, self.old: [28]*4}}

    def rank(self):
        return sd.rank(self.day, self.end, self.dates, {"U": 1}, {"U": "C"}, {"U": self.dates},
                       self.observed, self.issued)

    def test_month_absence_needs_market_receipt_and_preserves_incomplete_and_conflicted_users(self):
        history = {"old": {self.old: {}}, "partial": {self.end: {"record_status": "PARTIAL"}},
                   "seen": {self.end.replace(day=1): {"record_status": "VALID"}}}
        users = ["new", "old", "partial", "seen", "conflict"]
        issues = {"conflict": "计量范围不符"}
        self.assertEqual(sd.month_absent(self.day, self.old, users, history, issues), [])
        absent = sd.month_absent(self.day, self.end, users, history, issues)
        self.assertEqual(absent, ["new", "old"])
        self.assertEqual(sd.with_absent({}, absent)["old"], ["0"] * 24)
        with self.assertRaisesRegex(ValueError, "无到件"):
            sd.with_absent({"old": ["9"] * 24}, absent)

    def test_nonlinearity_and_age(self):
        self.assertEqual(sd.distance([22]*4, [23]*4), 1)
        self.assertEqual(sd.distance([26]*4, [27]*4), 2)
        self.assertEqual(self.rank()["choices"]["similar"], [self.old])
        self.observed["C"][self.end] = [28]*4
        self.assertEqual(self.rank()["choices"]["similar"], [self.end])
        self.observed["C"][self.end] = [27.5]*4
        self.assertEqual(self.rank()["choices"]["similar"], [self.end, self.old])

    def test_preview_verifier_checks_month_receipts_and_exact_roster_even_at_equal_counts(self):
        cutoff = datetime(2026, 12, 14, 10, tzinfo=LOCAL)
        received = self.end + DAY  # Last receipt is quarantined, but still proves arrival.
        origin = dict(day=str(self.day), cutoff=cutoff.isoformat(), last=str(received),
                      input_revision=2, roster_version="r", target_kind="工")
        roster = dict(members=["zero", "partial", "conflict", "absent"], roster_version="r",
                      conflicts={"conflict": "计量冲突"}, scopes=dict.fromkeys(["zero", "partial", "absent"], "settlement_user"))
        choice = dict(predictions={"zero": ["0"]*24}, reference_dates=[str(self.end)],
                      sample_fallbacks={}, missing={"partial": "缺样", "conflict": "计量冲突"})
        pack = dict(origin=origin, market="guangdong", portfolio="test", version=sd.VERSION,
                    members=4, month_absent=["absent"], roster_rule="delivery_month_absence_v1",
                    prospective=False, forecasts={}, load_through=str(self.end), quarantined_dates=[str(received)],
                    audit={"candidates": []}, results={"similar": choice, "recent": choice})
        rows = {"zero": {self.end: {"record_status": "VALID", "amounts": [Decimal(0)]*24}}}
        with (patch.object(verifier, "local_connection"), patch.object(verifier, "read_snapshot", return_value=nullcontext()),
              patch.object(verifier, "known_day_type", return_value="工"),
              patch.object(verifier, "window_history", return_value=rows),
              patch.object(rosters, "resolve", return_value=roster),
              patch.object(history, "observed_users", return_value=["zero", "partial"]) as observed):
            self.assertEqual(verifier.verify(pack), choice["predictions"])
            observed.assert_called_once_with(None, "guangdong", self.day.replace(day=1), received, 2)
            for code in ("zero", "partial", "conflict", "unknown"):
                with self.subTest(code=code), self.assertRaises(AssertionError):
                    verifier.verify(dict(pack, month_absent=[code]))
            with patch.dict(choice, missing={"wrong": "缺样", "conflict": "计量冲突"}), self.assertRaises(AssertionError):
                verifier.verify(pack)
            with patch.dict(choice, missing={"absent": "缺样", "conflict": "计量冲突"}), self.assertRaises(AssertionError):
                verifier.verify(dict(pack, month_absent=["partial"]))
            with self.assertRaises(AssertionError):
                verifier.verify(dict(pack, month_absent=["absent", "absent"], members=5))
            observed.reset_mock()
            with (patch.dict(choice, reference_dates=[str(self.old)], missing={**choice["missing"], "absent": "缺样"}),
                  patch.dict(rows["zero"], {self.old: rows["zero"][self.end]})):
                prior = dict(pack, origin=dict(origin, last=str(self.old)), load_through=str(self.old),
                             month_absent=[], quarantined_dates=[])
                self.assertEqual(verifier.verify(prior), choice["predictions"])
                observed.assert_not_called()

    def test_previous_temperature_requires_a_forecast_and_matched_history(self):
        self.assertFalse(self.rank()["lag"])
        self.issued["C"][self.day-DAY] = {"blocks": [28]*4}
        self.observed["C"][self.end-DAY] = [28]*4
        self.assertEqual(self.rank()["choices"]["similar"], [self.end])
        self.issued.clear()
        self.assertFalse(self.rank()["weather_used"])
        self.assertEqual(self.rank()["choices"]["similar"], [self.end])

    def test_coverage_is_not_just_a_headcount(self):
        masses = {str(i): 1 for i in range(20)}
        masses["0"] = 100
        plan = sd.rank(self.day, self.end, self.dates, masses, dict.fromkeys(masses, "C"),
                       {u: self.dates if u != "0" else [self.end] for u in masses}, self.observed, self.issued)
        self.assertEqual(plan["choices"]["similar"], [self.end])

    def test_same_type_replacement_and_no_zero_filling(self):
        third = self.old-DAY
        def row(v):
            return {"record_status": "VALID", "amounts": [Decimal(v)]*24}
        history = {"a": {self.end: row(0), third: row(6)}, "b": {self.old: row(3)}}
        result = sd.predict(history, {u: set(x) for u, x in history.items()}, {}, self.dates, [*self.dates, third])
        self.assertEqual(result["sample_fallbacks"], {"a": [third]})
        self.assertEqual(result["predictions"], {"a": ["3"]*24})
        self.assertIn("b", result["missing"])
        self.assertEqual(sd.decision.user_dates(result, "a", {self.end, third}), [self.end, third])
        for invalid in (self.end, self.old):
            result["sample_fallbacks"]["a"] = [invalid]
            with self.assertRaisesRegex(ValueError, "补选来源"):
                sd.decision.user_dates(result, "a", {self.end, third})

    def test_eligible_dates_filter_before_ranking_and_preserve_newest_first_for_fills(self):
        excluded, other = self.old + DAY, self.end - DAY
        calendar = {self.old: "工", other: "六", self.day: "工", self.end: "工", excluded: "工"}
        self.assertEqual(sd.eligible_dates(calendar, "工", self.end, {excluded}), self.dates)

    def test_cutoff_must_precede_delivery(self):
        with self.assertRaisesRegex(ValueError, "截止"):
            sd.build(None, "hainan", "测试", self.end, datetime.combine(self.end, datetime.min.time(), LOCAL))

    def test_quarantine_applies_before_weights_and_does_not_depend_on_user_order(self):
        def row(n):
            return {"amounts": [Decimal(n)]*24, "record_status": "VALID"}
        yesterday = self.end-DAY
        history = {"A": {self.end: row(50), yesterday: row(1), self.old: row(3)},
                   "B": {self.end: row(7), yesterday: row(2)}}
        history["B"][self.end]["amounts"][15] = Decimal("-4949.62")
        for users in ("AB", "BA"):
            valid, masses, excluded, end = sd._load_window("guangdong", users, history, {}, self.end)
            self.assertEqual((end, excluded), (yesterday, {self.end}))
            self.assertEqual(valid, {"A": {yesterday, self.old}, "B": {yesterday}})
            self.assertEqual(masses, {"A": 24, "B": 48})
        _, masses, _, end = sd._load_window("guangdong", "AB", history, {}, self.end, legacy=True)
        self.assertEqual((end, masses["A"]), (self.end, 612))
        history["B"][self.end]["amounts"][15] = Decimal(7)
        _, masses, excluded, end = sd._load_window("guangdong", "AB", history, {}, self.end)
        self.assertEqual((end, masses["A"], excluded), (self.end, 612, set()))

    def test_no_measured_day_cannot_establish_a_fresh_load_window(self):
        partial = {"amounts": [Decimal(1)]*24, "record_status": "VALID", "source_record_status": "PARTIAL"}
        history = {"A": {self.end: partial, self.day: {**partial, "source_record_status": "VALID"}}}
        with self.assertRaisesRegex(sd.decision.NoReference, "完整实绩"):
            sd._load_window("hainan", "A", history, {}, self.end)
        history["A"][self.old] = {**partial, "source_record_status": "VALID"}
        valid, _, _, end = sd._load_window("hainan", "A", history, {}, self.end)
        self.assertEqual((end, valid["A"]), (self.old, {self.old}))
