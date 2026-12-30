"""The allocation trial has its own immutable cohort, scores and review decision."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from src.markets import LOCAL
from src.modeling import forward_scores as scores
from src.modeling import guangdong_allocation as allocation
from src.modeling import guangdong_review as review
from tests.test_guangdong_review import _row

DAY = timedelta(days=1)
D = date(2026, 12, 20)
CUTOFF = datetime(2026, 12, 19, 11, tzinfo=LOCAL)
FROZEN = CUTOFF + timedelta(minutes=3)


def _arm(i, trial=9):
    row = _row(i, trial=trial, kind="allocation", hourly_conserved=True)
    for field in ("methods", "scores"):
        row[field]["allocation"] = row[field].pop("ml")
    for metric in row["scores"].values():
        for field in ("absolute", "energy", "over", "hours"):
            del metric[field]
    return row


class SeparateDecisions(TestCase):
    def test_each_layer_only_needs_its_own_metrics_and_threshold(self):
        daily = [_row(i, base=100, trial=98) for i in range(59)]
        users = [_arm(i, trial=9.8) for i in range(59)]
        for row in daily:
            for score in row["scores"].values():
                del score["gross"], score["user_energy"]
        all_rows = daily + users
        (first,) = review.compare(all_rows, layer="portfolio")
        (second,) = review.compare(all_rows, layer="allocation")
        self.assertEqual(first["reasons"], ["absolute_target"])
        self.assertEqual(first["improvements"]["absolute"]["target_pct"], 3)
        self.assertEqual(second["improvements"]["gross"]["target_pct"], 1)
        self.assertEqual(second["decision"], "manual_review")
        self.assertNotIn("user_wape_pct", first["metrics"]["workbench"])
        self.assertNotIn("portfolio_wape_pct", second["metrics"]["workbench"])
        self.assertNotIn("tail_risk", second["reasons"])
        self.assertNotIn("full_book_portfolio_delta_mwh", second)
        opposite = [_row(i) for i in range(59)] + [_arm(i, trial=11) for i in range(59)]
        self.assertEqual(review.compare(opposite, layer="portfolio")[0]["decision"], "manual_review")
        self.assertIn("gross_target", review.compare(opposite, layer="allocation")[0]["reasons"])

    def test_no_mixed_cohorts_research_slots_missing_forecasts_or_alternate_arms(self):
        rows = [
            _row(0),
            dict(_arm(0), fixed_cutoff=None),
            dict(_arm(1), lead=2),
            dict(_arm(2), scores={}),
            _arm(3),
            dict(_arm(4), cohort="different"),
            dict(_arm(5), methods={"workbench": "base", "allocation": "next"}),
        ]
        self.assertEqual([w["days"] for w in review.compare(rows, layer="allocation")], [1, 1, 1])
        with self.assertRaisesRegex(ValueError, "逐时守恒"):
            review.compare([dict(_arm(0), hourly_conserved=False)], layer="allocation")
        with self.assertRaisesRegex(ValueError, "多份主批"):
            review.compare([_arm(0), _arm(0)], layer="allocation")
        wrong = _arm(0)
        wrong["scores"]["allocation"]["user_energy"] = "300"
        with self.assertRaisesRegex(ValueError, "分母"):
            review.compare([wrong], layer="allocation")


class AllocationArchive(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.args = {
            "day": D,
            "cutoff": CUTOFF,
            "frozen_at": FROZEN,
            "revision": 8,
            "available_at": (CUTOFF - DAY).isoformat(),
            "through": D - 5 * DAY,
            "methods": {"workbench": "reference", "allocation": "shares"},
            "roster_rule": "known",
            "workbench": {"one": ["2"] * 24, "two": ["1"] * 24, "lock": ["0"] * 24},
            "allocation": {"one": ["1"] * 24, "two": ["2"] * 24, "lock": ["0"] * 24},
            "protected": ["lock"],
            "evidence": {"input": "abc"},
            "fixed": True,
            "now": FROZEN,
        }

    def retain(self, **changes):
        return allocation.retain(self.root, **(self.args | changes))

    def test_identical_retry_preserves_original_and_slot_cannot_be_overwritten(self):
        with self.assertRaisesRegex(ValueError, "不能补冻"):
            self.retain(now=FROZEN + DAY)
        self.assertTrue(self.retain())
        (path,) = self.root.rglob("*.json.gz")
        raw = path.read_bytes()
        self.assertFalse(self.retain())
        self.assertFalse(self.retain(now=FROZEN + DAY))
        with self.assertRaisesRegex(ValueError, "不能覆盖"):
            self.retain(allocation=self.args["workbench"])
        self.assertEqual(raw, path.read_bytes())
        self.assertTrue(self.retain(fixed=False))
        self.assertEqual(len(list(self.root.rglob("*.json.gz"))), 2)

    def test_hour_shift_changed_protected_user_invalid_amount_or_wrong_cohort_rejected(
        self,
    ):
        y = self.args["allocation"]
        cases = [
            (dict(y, one=["0", "2"] + ["1"] * 22), "逐时总量"),
            (dict(y, one=["0"] * 24, lock=["1"] * 24), "保护户"),
            (dict(y, one=["-1"] * 24, two=["4"] * 24), "负预测"),
            (dict(y, one=["0"] * 23), "不完整"),
            (dict(y, one=["NaN"] * 24), "不完整"),
            ({"one": y["one"], "other": y["two"], "lock": y["lock"]}, "名单"),
        ]
        for curves, message in cases:
            with (
                self.subTest(message=message),
                self.assertRaisesRegex(ValueError, message),
            ):
                self.retain(allocation=curves)
        self.assertFalse(list(self.root.rglob("*.json.gz")))

    def test_clocks_cannot_be_shifted_or_backfilled(self):
        for changes in [
            {"cutoff": CUTOFF.replace(hour=10)},
            {"cutoff": CUTOFF - DAY},
            {"available_at": FROZEN.isoformat()},
            {"frozen_at": CUTOFF - DAY},
            {"frozen_at": FROZEN + DAY, "now": FROZEN + DAY},
            {"now": CUTOFF},
            {"through": D - DAY},
            {"fixed": "false"},
            {"available_at": "2026-12-17T05:00:00"},
            {"cutoff": CUTOFF.replace(tzinfo=None)},
            {"evidence": {}},
        ]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.retain(**changes)
        self.assertFalse(list(self.root.rglob("*.json.gz")))

    def test_observations_never_enter_fixed_decision_even_after_actuals(self):
        self.retain(fixed=False, cutoff=CUTOFF.replace(hour=10))
        self.retain(fixed=False, day=D + DAY)
        source = {
            "snapshot_id": "s",
            "date_to": str(D + DAY),
            "revision": 9,
            "available_at": (FROZEN + 3 * DAY).isoformat(),
        }
        with (
            patch.object(allocation, "received_source", return_value=source),
            patch.object(scores, "receipt_times", return_value=[FROZEN + 3 * DAY]),
            patch.object(
                scores.similar_pairs,
                "received_labels",
                return_value=(source, self.args["allocation"], {}),
            ),
        ):
            result = allocation.assess(self.root, None, FROZEN + 3 * DAY)
        self.assertEqual([r["lead"] for r in result["pairs"]], [1, 2])
        self.assertTrue(all(r["status"] == "scored" for r in result["pairs"]))
        self.assertEqual(result["windows"], [])
        self.assertFalse((self.root / "scores").exists())

    def test_real_zero_negative_missing_and_corrected_labels_get_distinct_receipts(
        self,
    ):
        self.retain()
        source = {
            "snapshot_id": "r9",
            "revision": 9,
            "date_to": str(D),
            "available_at": (FROZEN + 2 * DAY).isoformat(),
        }
        latest = self.enterContext(patch.object(allocation, "received_source", return_value=source))
        times = self.enterContext(patch.object(scores, "receipt_times", return_value=[FROZEN + 2 * DAY]))
        labels = self.enterContext(patch.object(scores.similar_pairs, "received_labels"))

        def assess(now):
            return allocation.assess(self.root, None, now.astimezone(UTC))

        self.assertEqual(assess(FROZEN + DAY)["pairs"][0]["status"], "before_delivery_end")
        labels.assert_not_called()
        labels.return_value = (
            source,
            {},
            dict.fromkeys(self.args["workbench"], "未到件"),
        )
        self.assertEqual(assess(FROZEN + 2 * DAY)["pairs"][0]["status"], "waiting_for_actuals")
        labels.return_value = (
            source,
            {"one": ["1"] * 24, "lock": ["0"] * 24},
            {"two": "未到件"},
        )
        partial = assess(FROZEN + 2 * DAY)
        (pair,) = partial["pairs"]
        self.assertEqual((pair["status"], pair["covered"], pair["revisions"]), ("incomplete", 2, 1))
        self.assertEqual(pair["user_wape_pct"], {"workbench": 100, "allocation": 0})
        self.assertEqual(list(map(Decimal, pair["full_book_gross_delta_mwh"])), [-48, 0])
        self.assertIn("incomplete_coverage", partial["windows"][0]["reasons"])
        (receipt,) = self.root.glob("guangdong-allocation/scores/*/*/*.json.gz")
        first = receipt.read_bytes()
        self.assertEqual(assess(FROZEN + 2 * DAY), partial)
        later = FROZEN + 3 * DAY
        corrected = dict(source, revision=10, snapshot_id="r10", available_at=later.isoformat())
        latest.return_value = corrected
        times.return_value = [later]
        labels.return_value = (
            corrected,
            dict(self.args["allocation"], lock=["-1"] * 24),
            {},
        )
        result = assess(later)
        (pair,) = result["pairs"]
        self.assertEqual(
            (pair["status"], pair["covered"], pair["revisions"], pair["revision"]),
            ("scored", 3, 2, 10),
        )
        self.assertEqual(pair["user_wape_pct"], {"workbench": 75, "allocation": 25})
        self.assertEqual(Decimal(pair["user_savings_mwh"]), 48)
        self.assertNotIn("incomplete_coverage", result["windows"][0]["reasons"])
        self.assertEqual(result["windows"][0]["decision"], "hold")
        self.assertEqual(receipt.read_bytes(), first)
        self.assertEqual(assess(later), result)
