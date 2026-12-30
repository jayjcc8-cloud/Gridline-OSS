from datetime import UTC, date, datetime
from decimal import Decimal
from unittest import TestCase

from src.markets import (
    LOCAL,
    SettlementRevisionNotFound,
    SettlementSemanticsUnavailable,
)
from src.modeling import similar_direction as model
from src.modeling.load_patterns import DAY
from src.portfolio.rosters import NoRosterBaseline


def curve(n):
    return [Decimal(n)]*24


class DirectionTests(TestCase):
    def setUp(self):
        self.end = date(2026, 12, 8)
        self.day = self.end+7*DAY
        self.cutoff = datetime(2026, 12, 13, 11, 35, tzinfo=LOCAL)
        self.dates = [self.end-i*DAY for i in range(10)]
        self.calendar = dict.fromkeys(self.dates, "工")
        self.calendar[self.dates[-1]] = "六"
        self.origin = {"day": str(self.day), "last": str(self.end), "target_kind": "工",
                       "cutoff": self.cutoff.astimezone(UTC).isoformat()}
        self.choice = {"reference_dates": self.dates[-3:-1], "sample_fallbacks": {"C": []},
                       "predictions": {"A": curve(50), "B": curve(20), "C": curve(50)}}
        self.pack = {"market": "hainan", "portfolio": "组", "origin": self.origin, "version": "local",
                     "local_distortion": {"users": {"A": {}}, "adjusted": []}, "results": {"similar": self.choice}}
        self.history = {u: {d: {"amounts": curve(10)} for d in self.dates} for u in "ABC"}
        self.seen = []

    def past(self, d, cutoff):
        self.seen.append(d)
        self.assertEqual(cutoff, self.cutoff-(self.day-d))
        self.assertEqual(cutoff.tzinfo, LOCAL)
        origin = {**self.origin, "cutoff": cutoff.isoformat(), "day": str(d), "last": str(d-7*DAY),
                  "input_revision": 1, "roster_version": "frozen"}
        return {**self.pack, "origin": origin, "results": {"similar": {
            "reference_dates": [d-10*DAY], "predictions": {"A": curve(100), "B": curve(9), "C": curve(100)}, "sample_fallbacks": {}}}}

    def run_model(self, replay=None):
        valid = {u: set(rows) for u, rows in self.history.items()}
        return model.evaluate(self.pack, self.history, valid, {self.dates[6]}, self.calendar, replay or self.past)

    def test_matched_replay_is_distinct_from_recent_comparison(self):
        self.history["B"][self.dates[5]]["sample_changes"] = ["modified"]
        self.history["B"][self.dates[4]]["source_record_status"] = "PARTIAL"
        r = self.run_model()
        self.assertEqual(self.seen, self.dates[:4])
        self.assertEqual((r["lead_days"], r["settlement_lag_days"], r["remaining_users"]), (2, 5, 1))
        self.assertEqual(r["replayed"]["hours"][0]["direction"], "low")
        self.assertEqual(r["recent_comparison"]["hours"][0]["direction"], "high")
        self.assertEqual(r["replayed"]["hours"][0]["median_mwh"], "-1")

    def test_missing_knowledge_or_bad_lag_does_not_create_history(self):
        def replay(d, cutoff):
            i = self.dates.index(d)
            if i < 3:
                raise [NoRosterBaseline, SettlementRevisionNotFound, SettlementSemanticsUnavailable][i]()
            old = self.past(d, cutoff)
            if i == 3:
                old["origin"]["last"] = str(d-9*DAY)
            if i == 4:
                old["results"]["similar"]["sample_fallbacks"]["B"] = [d-10*DAY]
            return old
        r = self.run_model(replay)
        self.assertEqual(r["replayed"]["fallback"], "insufficient_days")
        self.assertEqual(r["replayed"]["dates"], [str(self.dates[5])])
        self.assertFalse(r["replayed"]["hours"])
        self.assertEqual([i["skip"] for i in r["history"][:5]],
                         ["no_roster", "no_receipt", "unconfirmed_semantics", "lag_mismatch", "thin_pairs"])

    def test_bad_clock_is_not_silently_skipped(self):
        def replay(d, cutoff):
            old = self.past(d, cutoff)
            old["origin"]["cutoff"] = self.origin["cutoff"]
            return old
        with self.assertRaisesRegex(ValueError, "时点"):
            self.run_model(replay)

    def test_frequency_without_robust_net_direction_abstains(self):
        self.assertEqual(model._hour([1, 1, 100, -3])["direction"], "unknown")
        self.assertEqual(model._hour([-1, -1, -3, 1])["direction"], "low")
        self.assertEqual(model._hour([0, 0, 0, 0])["direction"], "unknown")

    def test_unknown_hours_can_reverse_apparent_gain(self):
        recent = [{"day": str(d)} for d in self.dates[:3]]
        local = {"adjusted": ["A"], "users": {"A": {"direction": 1, "checks": recent}},
                 "predictions": {"A": curve(51)}}
        signal = self.run_model()["replayed"]
        self.assertEqual(model._impact(signal, self.choice, local, self.history)["tilt"]["signal"], "hurts")
        for h in signal["hours"][:13]:
            h["direction"] = "unknown"
        result = model._impact(signal, self.choice, local, self.history)["tilt"]
        self.assertEqual(result["signal"], "unknown")
        self.assertEqual(Decimal(result["unknown_bound_mwh"]), 13)

    def test_common_coverage_weights_matter(self):
        base = {str(i): curve(1) for i in range(20)}
        base["0"] = curve(100)
        pairs = {str(d): {u: (curve(5), curve(4)) for u in base if u != "0"} for d in range(5)}
        self.assertEqual(model.summarize(base, pairs)["fallback"], "insufficient_coverage")

    def test_reference_reuse_does_not_create_four_votes(self):
        def replay(d, cutoff):
            old = self.past(d, cutoff)
            old["results"]["similar"].update(reference_dates=self.refs, predictions={"B": curve(15)})
            return old
        self.refs = [self.end-18*DAY]
        r = self.run_model(replay)
        self.assertEqual(r["replayed"]["reference_sets"], 1)
        self.assertEqual(r["consensus"]["supported_hours"], 0)
        self.assertEqual(self.run_model()["consensus"]["conflict_hours"], list(range(24)))

    def test_agreement_requires_a_recent_settlement(self):
        def replay(d, cutoff):
            old = self.past(d, cutoff)
            old["results"]["similar"]["predictions"]["B"] = curve(11)
            return old
        r = self.run_model(replay)
        self.assertEqual(r["consensus"]["supported_hours"], 24)
        self.assertEqual(model.consensus(r["replayed"], r["recent_comparison"], 8)["supported_hours"], 0)
