from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from src.modeling import similar_feedback as feedback
from src.modeling import similar_readiness as readiness
from src.modeling.load_patterns import DAY


def curves(*values):
    return {str(i): [str(x)]*24 for i, x in enumerate(values)}


class Signal(TestCase):
    def setUp(self):
        self.end = date(2026, 11, 23)
        self.days = feedback.window(self.end)
        self.p = curves(2, 2)
        self.history = {d: (self.p, curves(1, 1)) for d in self.days}

    def evaluate(self):
        return feedback.evaluate(self.p, self.end, self.history)

    def test_largest_contributor_and_sign_change(self):
        a = self.evaluate()
        self.assertEqual((a["direction"], a["survives_removal"], a["median_ratio"]), ("high", True, "0.5"))
        self.history[self.end] = (self.p, curves(0, 3))
        self.assertFalse(self.evaluate()["survives_removal"])
        for y in (curves(1, 3), curves(2, 3)):
            self.history[self.end] = (self.p, y)
            self.assertEqual(self.evaluate()["status"], "mixed")
        self.history = {d: (self.p, curves(1, 5)) for d in self.days}
        a = self.evaluate()
        self.assertEqual((a["direction"], a["survives_removal"]), ("low", False))
        self.assertEqual(Decimal(a["daily"][0]["without_largest_mwh"]), 24)

    def test_opposing_accounts_remain_visible_when_portfolio_errors_cancel(self):
        self.p = curves(4, 0, 2, 4)
        self.history = {d: (curves(4, 1, 3, 2), curves(2, 4, 2, 2)) for d in self.days}
        report = self.evaluate()
        self.assertEqual(report["status"], "mixed")
        self.assertTrue(all(Decimal(day["error_mwh"]) == 0 for day in report["daily"]))
        high, low = (report["account_runs"][side] for side in ("high", "low"))
        self.assertEqual((high["users"], high["outside_users"], high["run_error_mwh"]), (2, 1, "216"))
        self.assertEqual((high["current_abs_mwh"], high["outside_current_abs_mwh"]), ("144", "96"))
        self.assertAlmostEqual(float(high["largest_share"]), 2/3)
        self.assertEqual((low["users"], low["outside_users"], low["run_error_mwh"]), (1, 1, "-216"))
        self.assertEqual(low["largest_share"], "1")
        self.assertEqual(low["outside_current_abs_mwh"], "0")

    def test_fixed_users_only_and_no_access_after_load_cutoff(self):
        self.p = curves(*([2]*20))
        self.history = {d: (self.p, curves(*([1]*20))) for d in self.days}
        del self.history[self.end][1]["19"]
        self.history[self.days[0]][1]["1"] = ["2"]*24
        self.history[self.end+DAY] = (self.p, curves("NaN"))
        report = self.evaluate()
        high, low = (report["account_runs"][side] for side in ("high", "low"))
        self.assertEqual((report["common"], high["users"], high["outside_users"]), (19, 18, 18))
        self.assertIsNone(low["largest_share"])
        del self.history[self.end][1]["18"]
        self.assertNotIn("account_runs", self.evaluate())

    def test_streak_and_current_range_must_have_the_same_sign(self):
        self.assertEqual(feedback.account_direction([-1, -3, -2], [1, 2, 3], 4), (-1, 1))
        self.assertEqual(feedback.account_direction([1, 0, 1], [1, 3, 2], 3), (0, 0))
        with self.assertRaisesRegex(ValueError, "完整窗口"):
            feedback.account_direction([1, 2], [2, 3], 4)

    def test_days_and_zero_and_invalid_curve(self):
        self.history[self.end] = (curves(1, -1), self.p)
        self.assertEqual(self.evaluate()["status"], "zero_prediction")
        self.history[self.end] = (curves(1, 1), curves(1, "NaN"))
        with self.assertRaisesRegex(ValueError, "有限"):
            self.evaluate()
        self.history[self.end+DAY] = self.history.pop(self.end)
        self.assertEqual(self.evaluate()["missing"], [str(self.end)])

    def test_intersection_requires_volume_and_count(self):
        self.p = curves(*([1]*20))
        self.history = {d: (self.p, curves(*([2]*19))) for d in self.days}
        self.assertEqual(self.evaluate()["direction"], "low")
        self.p["19"] = ["-10"]*24
        self.assertEqual(self.evaluate()["status"], "coverage")
        self.p["19"] = ["0"]*24
        del self.history[self.end][1]["18"]
        self.assertEqual(self.evaluate()["status"], "coverage")


class Receipt(TestCase):
    def setUp(self):
        self.end = date(2026, 11, 23)
        self.dates = feedback.window(self.end)
        self.item = self.pair(date(2026, 11, 28))
        self.pack = {"version": "v", "load_through": str(self.end), "origin": self.item["origin"]}
        self.old = {d: ("v", self.pair(d)) for d in self.dates}

    def pair(self, d):
        cutoff = f"{d-DAY}T19:00:00+08:00"
        return {"portfolio": "test", "market": "guangdong", "meter_scope": "s", "candidate_id": str(d),
                "origin": {"cutoff": cutoff, "day": str(d), "last": str(d-5*DAY), "input_revision": 12},
                "predictions": {"similar": curves(3, 3), "manual": curves(1, 1)}, "members": 2,
                "version": readiness.similar_pairs.VERSION, "excluded": {}, "manual_generated_at": cutoff,
                "automatic_generated_at": cutoff, "frozen_at": cutoff}

    def check(self):
        return readiness._feedback(None, self.item, self.pack, self.old, None)

    def test_history_is_read_under_current_revision_only(self):
        with patch.object(readiness.persistence_score, "actuals", return_value=(curves(2, 2), {})) as fetch:
            r = self.check()
        self.assertEqual([pair["candidate_id"] for pair in r["pairs"]], list(map(str, self.dates)))
        self.assertEqual([c.args[2] for c in fetch.call_args_list], self.dates)
        self.assertTrue(all(c.args[-1] == {"revision": 12} for c in fetch.call_args_list))
        self.assertEqual((r["manual"]["direction"], r["similar"]["direction"]), ("low", "high"))
        with patch.object(readiness.persistence_score, "actuals", return_value=({}, {"1": "交易中心导出异常"})):
            self.assertEqual(self.check()["status"], "quarantined")

    def test_no_read_if_unverified_late_mismatched_or_quarantined(self):
        with patch.object(readiness.persistence_score, "actuals") as fetch:
            past = self.old[self.end][1]
            for v, p in [("old", past), ("v", dict(past, frozen_at="2026-11-27T20:00+08:00")),
                         ("v", dict(past, meter_scope="other")),
                         ("v", dict(past, origin=dict(past["origin"], cutoff="2026-11-21T16:00+08:00")))]:
                self.old[self.end] = v, p
                self.assertEqual(self.check()["excluded"][str(self.end)], "incompatible_pair")
            self.pack["quarantined_dates"] = [str(self.dates[0])]
            self.assertEqual(self.check()["excluded"][str(self.dates[0])], "quarantined")
            del self.pack["load_through"]
            self.assertEqual(self.check()["status"], "unverified_through")
            fetch.assert_not_called()

    def test_single_day_uses_verified_pairs_before_start_without_rescoring(self):
        record = {"candidate_id": str(self.end)}
        past = self.old.pop(self.end)[1]
        with (TemporaryDirectory() as tmp, patch.object(readiness.selection_replay, "_archive",
                                                        return_value={self.end: record}),
              patch.object(readiness.similar_pairs, "verify_pair") as verify,
              patch.object(readiness.similar_pairs, "assess") as score):
            name = readiness.similar_pairs.sample_name("guangdong", self.end, record)
            for folder, obj in [("auto", self.pack), ("pairs", past)]:
                readiness.persistence_forward.save(Path(tmp)/folder/name, obj)
            readiness._prior_pairs(None, self.item, self.dates, Path(tmp), self.old)
            self.assertEqual(self.old[self.end], ("v", past))
            verify.assert_called_once()
            score.assert_not_called()

    def test_window_does_not_impute_unknown_or_count_third_day(self):
        rows = [{"day": str(self.end+i*DAY), "load_through": str(self.end+(i-4)*DAY),
                 "load_date_verified": i != 6} for i in range(9)]
        self.assertEqual(readiness._time_window(rows), {"third_day": "2026-11-25", "first_possible_day": "2026-11-30",
                                                       "possible_days": 2, "unknown_days": 1})
