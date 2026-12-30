from datetime import datetime
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

from src.markets import LOCAL
from tests.hainan_models import hainan_cold_trial as trial


class ColdTrial(TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 29, 12, tzinfo=LOCAL)
        self.frozen = "2026-12-23T21:35:00+08:00"
        self.latest = {"date_to": "2026-12-28", "revision": 42}
        self.batch = {
            "origin": {"day": "2026-12-26", "cutoff": "2026-12-23T21:00:00+08:00"},
            "source": {"meter_scope": "all", "available_at": "2026-12-23T10:00:00+08:00"},
            "baseline": trial.METHOD, "evidence": {"a": {}}, "focus": ["a", "b"],
            "names": {"a": "试验户", "b": "观察户"}, "members": 2, "missing": {},
            "curves": {m: {"a": [value] * 24, "b": ["2"] * 24}
                       for m, value in [(trial.METHOD, "4"), ("recent", "3"), ("january", "2.5")]},
        }
        self.labels = self.enterContext(patch.object(trial.similar_pairs, "received_labels"))

    def score(self):
        return trial._day(None, self.batch, self.frozen, self.now, self.latest)

    def test_pending_partial_and_revised_settlement_keep_common_hours(self):
        self.latest["date_to"] = "2026-12-19"
        self.assertEqual(self.score()["scores"], {})
        self.labels.assert_not_called()
        self.latest["date_to"] = "2026-12-26"
        actual = {"a": [Decimal("3")] * 24}
        self.labels.return_value = self.latest, actual, {"b": "缺小时"}
        partial = self.score()
        self.assertEqual(partial["status"], "partial")
        self.assertEqual(partial["focus"]["b"]["issue"], "缺小时")
        self.assertEqual(Decimal(partial["scores"]["recent"]["absolute"]), 0)
        self.labels.return_value = self.latest, {**actual, "b": [Decimal("3")] * 24}, {}
        full = self.score()
        self.assertEqual(full["status"], "scored")
        # Equal and opposite errors cancel in the portfolio only.
        base = full["scores"][trial.METHOD]
        self.assertEqual(Decimal(base["absolute"]), 0)
        self.assertEqual(base["panel_absolute"], Decimal(24))
        self.assertEqual(full["scores"]["recent"]["panel_absolute"], 0)
        self.assertEqual(Decimal(full["scores"]["january"]["absolute"]), 36)
        self.assertEqual(trial._rates([partial, full], "absolute", "energy"),
                         "11.1111% / 11.1111% / 22.2222%")

    def test_out_of_panel_change_and_late_freeze_are_rejected(self):
        self.batch["curves"]["recent"]["b"][0] = "3"
        with self.assertRaisesRegex(ValueError, "试验范围"):
            self.score()
        self.frozen = "2026-12-26T00:00:00+08:00"
        with self.assertRaisesRegex(ValueError, "交付前"):
            self.score()
        self.labels.assert_not_called()
