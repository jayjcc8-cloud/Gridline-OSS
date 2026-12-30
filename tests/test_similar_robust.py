from datetime import date
from unittest import TestCase

from src.modeling import (
    similar_decision,
    similar_robust,
)


class RobustTests(TestCase):
    def setUp(self):
        self.dates = [date(2026, 12, i) for i in (8, 3, 1)]

    def audit(self, *scores):
        rows = [{"day": d, "age": 15-d.day, "score": v} for d, v in zip(self.dates, scores)]
        return {"choices": {"similar": similar_decision.selected(similar_decision.ordered(rows)) if rows else []},
                "candidates": rows}

    def test_one_winner_can_be_hedged_by_a_second_day(self):
        audits = [self.audit(0, 4), self.audit(1, 2), self.audit(4, 0)]
        result = similar_robust.choose(audits)
        self.assertEqual(result["base"]["reference_dates"], self.dates[:1])
        self.assertEqual(result["proposal"]["reference_dates"], self.dates[:2])
        self.assertEqual(result["proposal"]["gaps"], [2, .5, 2])
        self.assertEqual(result["proposal"]["worst"], 2)
        self.assertEqual(result["base"]["worst"], 4)

    def test_compromise_can_be_outside_original_top_two(self):
        audits = [self.audit(1, 6, 2), self.audit(1, 1.5, 2), self.audit(6, 1, 2)]
        self.assertEqual(similar_robust.choose(audits)["proposal"]["reference_dates"], self.dates[2:])

    def test_constant_offsets_and_ties(self):
        audits = [self.audit(0, 0), self.audit(3, 3), self.audit(7, 7)]
        for a in audits:
            a["candidates"].reverse()
        result = similar_robust.choose(audits)
        self.assertEqual(result["proposal"]["reference_dates"], self.dates[:1])
        self.assertEqual(result["proposal"]["worst"], 0)

    def test_missing_weather_sparse_pool_or_unmatched_candidates(self):
        for a in [self.audit(), self.audit(1), self.audit(1, 2, 3)]:
            self.assertIsNone(similar_robust.choose([a, self.audit(1, 2), self.audit(1, 2)]))
        self.assertIsNone(similar_robust.choose([self.audit(1)]*3))
