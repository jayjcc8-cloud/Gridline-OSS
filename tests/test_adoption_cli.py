"""CLI decision gates, human review and report recovery without a real desktop."""

from datetime import datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from src import adoption as workflow, cli, daily_png, daily_receipt
from contextlib import redirect_stdout
from io import StringIO
from src.markets import LOCAL

START = datetime.now(LOCAL).date() + timedelta(days=1)
CID = "FC_" + "1" * 64
ADOPTION = "TR_" + "2" * 32
CUTOFF = f"{START - timedelta(days=1)}T09:00:00+08:00"


def slot():
    items = [dict(product=k, readiness="ready", verification="verified", status="verified",
                  reasons=[], blocking_dates=[]) for k in daily_receipt.PRODUCT_IDS]
    multi = next(i for i in items if i["product"] == "multi_day")
    multi.update(readiness="blocked", verification="incomplete", status="blocked",
                 reasons=["roster_missing"], blocking_dates=[str(START + timedelta(days=4))])
    return dict(archive="archive-a", delivery_date=str(START), candidate_id=CID, cutoff=CUTOFF, products=items,
                forecast_trial=True, status="incomplete", issues=["roster_missing"], portfolio="海南零售")


def draft():
    return dict(candidate_id=CID, market="hainan", portfolio="海南零售", delivery_date=str(START),
                cutoff=CUTOFF, mode="trial", total_mwh="48", current_adoption_id=None, revision=2,
                scope="roster", method="reference_pool_v1", generated_at=CUTOFF, missing_cells=0,
                hours=[dict(adopted_mwh="2", interval_start=f"{START}T{i:02}:00:00+08:00") for i in range(24)],
                users=[dict(estimate_allowed=True)], input={})


class Collection(TestCase):
    def test_only_known_skips_from_an_old_manifest_can_trigger_a_period_retry(self):
        day = dict(slot(), period_id=None, period_end=str(START + timedelta(days=6)), as_of=CUTOFF)
        multi = next(p for p in day["products"] if p["product"] == "multi_day")
        multi.update(readiness="ready", verification="incomplete", status="incomplete",
                     reasons=["archive_product_missing"], blocking_dates=[])
        day["issues"] = multi["reasons"]
        # Historical strings are deliberate fixtures, independent of the current writer.
        preflight = "预检发现多日资料不足，未保存整段试算。请核对"
        roster = "交割日名单不可用，未保存整包或填零，缺少 "
        cases = [(preflight + "整个区间", True), (preflight + str(START), True),
                 (roster + str(START) + "、" + day["period_end"], True),
                 (None, False), ("未知原因", False), (preflight + "人工保留", False),
                 (roster + str(START + timedelta(days=7)), False)]
        with patch.object(workflow.daily_archive, "read") as read:
            for reason, retry in cases:
                with self.subTest(reason=reason):
                    read.return_value = {"issues": {"multi_day.json": reason}}
                    self.assertEqual(workflow.daily.can_fill_period(day, Path("isolated")), retry)
            read.return_value = {"issues": {"multi_day.json": preflight + str(START)}}
            later = (datetime.fromisoformat(CUTOFF) + timedelta(seconds=1)).isoformat()
            self.assertFalse(workflow.daily.can_fill_period(dict(day, as_of=later), Path("isolated")))


class Confirmation(TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.day, self.state = slot(), draft()
        self.enterContext(patch.object(workflow.decisions, "draft", return_value=self.state))
        self.enterContext(patch.object(workflow.decisions, "trial_reasons", return_value=["仅试算"]))
        self.enterContext(patch.object(workflow.daily, "hainan_connection", return_value="dsn"))
        self.enterContext(patch.object(workflow.daily, "recheck_hainan", return_value=self.day))
        self.by_request = self.enterContext(patch.object(workflow.decisions, "by_request", return_value=None))
        self.dialog = self.enterContext(patch.object(workflow.subprocess, "run"))
        self.dialog.return_value.stdout = "true"
        self.save = self.enterContext(patch.object(workflow.decisions, "confirm",
                                                  return_value={"adoption_id": ADOPTION}))
        self.publish = self.enterContext(patch.object(workflow, "publish_report", return_value=self.dir/"test.csv"))
        self.original = self.command("adoption", "preview")
        self.file = self.dir / "preview.json"
        self.file.write_text(json.dumps(self.original))

    def command(self, *args, code=0):
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(list(args)), code)
        return json.loads(out.getvalue())

    def choose(self, code=0):
        return self.command("adoption", "confirm", "--preview-file", str(self.file), code=code)

    def test_other_product_missing_does_not_promote_or_block_trial(self):
        self.assertEqual(self.original["offer"]["mode"], "trial")
        self.dialog.assert_not_called()
        self.assertEqual(self.choose()["adoption_id"], ADOPTION)
        self.assertIn("保存试算", workflow.describe(self.original["offer"]))
        self.save.assert_called_once_with("dsn", CID, expected_revision=2, expected_current=None,
                                         actor=workflow.ACTOR, request_id="gridline-"+self.original["preview_id"],
                                         require_before_delivery=True)
        self.publish.assert_called_once()

    def test_json_preview_still_requires_the_same_local_confirmation(self):
        from src import __main__ as entry
        with redirect_stdout(StringIO()) as out, patch("os.umask"):
            self.assertEqual(entry._json(["adoption", "preview"]), 0)
        self.assertEqual(json.loads(out.getvalue())["data"], self.original)
        self.file.write_text(out.getvalue(), encoding="utf-8")
        self.dialog.return_value.stdout = "false"
        self.assertEqual(self.choose(2)["status"], "cancelled")
        self.dialog.assert_called_once()
        self.save.assert_not_called()

    def test_stale_draft_or_new_archive_invalidates_offer(self):
        self.state["revision"] = 3
        self.assertEqual(self.choose(2)["errors"], ["stale_preview"])
        self.state["revision"] = 2
        self.day["archive"] = "archive-b"
        self.choose(2)
        self.save.assert_not_called()
        self.dialog.assert_not_called()

    def test_same_total_different_hours_after_dialog_cannot_reuse_consent(self):
        def change(*args, **kwargs):
            self.state["hours"][0]["adopted_mwh"] = "1"
            self.state["hours"][1]["adopted_mwh"] = "3"
            return self.dialog.return_value
        self.dialog.side_effect = change
        self.assertEqual(self.choose(2)["errors"], ["stale_preview"])
        self.save.assert_not_called()

    def test_no_piped_approval_and_no_write_on_cancel_or_edited_preview(self):
        self.dialog.return_value.stdout = "false"
        with patch("sys.stdin", StringIO("approve")):
            self.assertEqual(self.choose(2)["status"], "cancelled")
        self.original["offer"]["mode"] = "official"
        self.file.write_text(json.dumps(self.original))
        self.assertEqual(self.choose(2)["errors"], ["invalid_preview"])
        self.dialog.assert_called_once()
        self.save.assert_not_called()

    def test_failed_or_wrong_market_or_trial_semantics_never_offers_official(self):
        self.state.update(mode="official")
        with patch.object(workflow.decisions, "confirmation_issues", return_value=[]):
            self.assertIsNone(workflow.proposal("dsn", self.day))
            self.day["forecast_trial"] = False
            self.assertEqual(workflow.proposal("dsn", self.day)["mode"], "official")
            self.day["status"] = "failed"
            self.assertIsNone(workflow.proposal("dsn", self.day))
            self.day["status"] = "verified"
            self.state["market"] = "guangdong"
            self.assertIsNone(workflow.proposal("dsn", self.day))

    def test_corrupt_candidate_or_missing_report_has_no_dialog(self):
        for key in ("forecast", "day_ahead"):
            day = slot()
            next(x for x in day["products"] if x["product"] == key)["verification"] = "failed"
            self.assertIsNone(workflow.proposal("dsn", day))

    def test_conflict_or_expired_in_lock_never_generates_report(self):
        for failure in (workflow.decisions.Conflict("changed"), workflow.decisions.ConfirmationExpired("late")):
            self.save.side_effect = failure
            self.choose(2)
        self.publish.assert_not_called()

    def test_report_failure_or_lost_response_recovers_without_second_write(self):
        self.publish.side_effect = OSError
        self.assertEqual(self.choose(2)["adoption_id"], ADOPTION)
        self.by_request.return_value = {"adoption_id": ADOPTION}
        self.publish.side_effect = None
        self.state["revision"] = 3
        self.assertEqual(self.choose()["status"], "recorded")
        self.dialog.assert_called_once()
        self.save.assert_called_once()

    def test_unknown_commit_returns_a_retryable_error(self):
        self.save.side_effect = OSError
        self.assertEqual(self.choose(1)["errors"], ["write_outcome_unknown"])
        self.publish.assert_not_called()

    def test_report_actions_use_private_stdin_and_never_adopt(self):
        with patch.object(daily_png, "run", return_value={"pending": []}) as run:
            for action in ("draft", "status", "preview", "confirm", "render"):
                with patch("sys.stdin", StringIO('{"forecast":"id"}')):
                    self.command("report", action, "bundle")
                expected = {"forecast":"id"} if action in ("draft", "confirm") else None
                run.assert_called_with(action, "bundle", expected)
            self.command("report", "draft", "bundle", "--candidate-id", CID, code=64)
        self.command("adoption", "confirm", code=64)
        self.save.assert_not_called()
