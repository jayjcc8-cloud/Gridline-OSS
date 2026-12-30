"""Isolation and recovery at the CLI boundary, without a workstation or a database."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import current_thread
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import psycopg

from src import cli, daily, daily_archive, daily_readiness
from src.daily_readiness import inspect_day
from src.runtime import runtime
from tests.test_cli import SECRET, result


PILOT = "gridline_daily_pilot_20261227_0332"
DAY = date(2026, 12, 28)
NOW = datetime.fromisoformat("2026-12-27T10:01:00+08:00")
DSN = f"host=127.0.0.1 port={runtime.db_port} dbname={PILOT}"
BASE = ["--market", "hainan", "--pilot-db", PILOT, "--delivery-date", str(DAY)]


class DailyPilot(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.output = self.root / ".local/daily-pilot/deliveries"
        self.enterContext(patch.object(daily, "ROOT", self.root))
        self.enterContext(patch.object(daily_readiness, "ROOT", self.root))
        self.enterContext(patch.dict("os.environ", {"PGHOSTADDR": "", "PGSERVICE": ""}))
        self.enterContext(patch.object(daily.schedule, "load_settings", return_value={
            "cutoff": "10:00", "portfolios": {"hainan": ["海南零售"]}}))
        self.connect = self.enterContext(patch.object(daily_readiness, "connection", return_value=DSN))
        self.conn = Mock()
        cursor = Mock()
        self.conn.cursor.return_value = nullcontext(cursor)
        self.identity = cursor.execute.return_value.fetchone
        self.identity.return_value = PILOT, False
        self.snapshot = self.enterContext(patch.object(daily, "read_snapshot", return_value=nullcontext(self.conn)))
        self.enterContext(patch.object(daily_readiness, "read_snapshot", self.snapshot))
        self.source = self.enterContext(patch.object(daily.store, "imported_source", return_value={"revision": 2}))
        self.check = self.enterContext(patch.object(daily_readiness, "inspect_day", side_effect=self.inspect))
        self.write = self.enterContext(patch.object(daily, "run", side_effect=self.generate))
        self.enterContext(patch.object(psycopg, "connect", side_effect=AssertionError("unexpected connection")))
        self.saved = set()

    def inspect(self, action, **kw):
        self.assertEqual((action, kw["pilot_db"]), ("status", PILOT))
        start = kw["delivery_date"]
        stored = (start, kw["revision"] or 3) in self.saved
        request = dict(review_date=None, review_candidate=None, review_adoption=None)
        day = result("verified" if stored else "ready", request | kw)
        day.update(forecast_revision=kw["revision"] or 3,
                   cutoff=f"{start - timedelta(days=1)}T10:00:00+08:00",
                   as_of=f"{start - timedelta(days=1)}T10:00:00+08:00")
        if not stored:
            items = {p["product"]: p for p in day["products"]}
            daily_readiness._unverified_archive(day, items, "archive_missing")
            day = daily_readiness._finish(day, items)
        return day

    def generate(self, dsn, args, output, **kwargs):
        self.assertEqual((dsn, args.pilot_db, output), (DSN, PILOT, self.output))
        self.assertEqual(args.period_end - args.delivery_date, timedelta(days=6))
        self.assertTrue(args.generate_period)
        self.saved.add((args.delivery_date, args.revision))
        return output / (str(args.delivery_date) + "-" + "a" * 16), {"status": "verified"}

    def invoke(self, *options, args=BASE, action="pilot", now=NOW):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["daily", action, *args, *options], now=now)
        self.assertNotIn(SECRET, out.getvalue())
        self.assertEqual(err.getvalue(), "")
        return code, json.loads(out.getvalue())

    def test_pilot_requires_an_explicit_database_and_date_and_excludes_manual_review(self):
        for args in (BASE[:2] + BASE[4:], BASE[:4], BASE + ["--lookback-days", "8"],
                     BASE + ["--period-end", "2026-12-31"], BASE + ["--review-date", "2026-12-15"],
                     BASE + ["--review-candidate", "FC_" + "1" * 64],
                     BASE + ["--revision", "2", "--settlement-at-cutoff"],
                     BASE + ["--revision", "2", "--lookback-days", "2"],
                     BASE[:3] + ["gridline_business"] + BASE[4:]):
            with self.subTest(args=args):
                self.assertEqual(self.invoke(args=args)[0], 64)
        for action in ("plan", "status"):
            for flag in ("--refresh", "--settlement-at-cutoff"):
                self.assertEqual(self.invoke(flag, action=action)[0], 64)
        self.connect.assert_not_called()
        self.write.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_rejects_misdirected_connections_and_wrong_server_identity_before_any_write(self):
        for dsn in (DSN.replace("127.0.0.1", "192.0.2.1"), DSN.replace(PILOT, "gridline_business"),
                    DSN.replace(str(runtime.db_port), "1", 1), DSN + " hostaddr=192.0.2.1"):
            self.connect.return_value = dsn
            self.assertEqual(self.invoke()[0], 1)
        self.connect.return_value = DSN
        for key in ("PGHOSTADDR", "PGSERVICE"):
            with patch.dict("os.environ", {key: SECRET}):
                self.assertEqual(self.invoke()[0], 1)
        self.snapshot.assert_not_called()
        for identity in (("gridline_business", False), (PILOT, True)):
            self.identity.return_value = identity
            self.assertEqual(self.invoke()[0], 1)
        self.check.assert_not_called()
        self.write.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_not_due_and_unconfirmed_cutoff_do_not_publish_or_fall_back_to_latest(self):
        code, report = self.invoke(now=NOW - timedelta(minutes=2))
        self.assertEqual((code, report["status"]), (2, "pending"))
        self.assertFalse(self.output.exists())
        self.source.return_value = None
        code, report = self.invoke("--settlement-at-cutoff")
        self.assertEqual((code, report["status"]), (2, "blocked"))
        self.assertIsNone(report["days"][0]["settlement_revision"])
        self.assertEqual(len(report["days"][0]["products"]), 6)
        self.check.assert_not_called()
        self.write.assert_not_called()

    def test_seven_dates_keep_42_slots_and_continue_after_a_single_day_failure(self):
        def generate(dsn, args, output, **kwargs):
            if args.delivery_date == DAY - timedelta(days=2):
                raise ValueError(SECRET)
            return self.generate(dsn, args, output, **kwargs)

        self.write.side_effect = generate
        self.source.side_effect = [{"revision": n} for n in range(2, 9)]
        code, report = self.invoke("--lookback-days", "7", "--settlement-at-cutoff")
        self.assertEqual((code, report["mode"], report["settlement_selection"]), (1, "isolated_replay", "cutoff"))
        self.assertEqual(sum(len(day["products"]) for day in report["days"]), 42)
        self.assertEqual([day["delivery_date"] for day in report["days"]],
                         [str(DAY - timedelta(days=i)) for i in reversed(range(7))])
        self.assertEqual([call.args[1].revision for call in self.write.call_args_list], list(range(2, 9)))
        self.assertEqual([row["attempts"][0]["result"] for row in report["executions"]],
                         ["generated"] * 4 + ["failed"] + ["generated"] * 2)
        self.assertEqual([day["status"] for day in report["days"]], ["verified"] * 4 + ["failed"] + ["verified"] * 2)
        self.assertTrue(all(d["adoption"] == d["delivery"] == "unverified" for d in report["days"]))
        self.assertEqual(report["started_at"], NOW.isoformat())
        self.assertLessEqual(max(a["finished_at"] for row in report["executions"] for a in row["attempts"]),
                             report["checked_at"])

    def test_transient_recovery_is_bounded_and_pins_the_selected_revision(self):
        self.write.side_effect = [psycopg.errors.DeadlockDetected(SECRET), TimeoutError(SECRET)]
        code, report = self.invoke("--settlement-at-cutoff")
        self.assertEqual((code, report["status"]), (1, "failed"))
        attempts = report["executions"][0]["attempts"]
        self.assertEqual([a["result"] for a in attempts], ["failed", "failed"])
        self.assertTrue(all(a["started_at"] <= a["finished_at"] for a in attempts))
        self.assertEqual([call.args[1].revision for call in self.write.call_args_list], [2, 2])
        self.source.assert_called_once()

    def test_read_timeouts_do_not_turn_into_missing_products_or_damage_status_calls(self):
        self.conn.transaction.return_value = nullcontext()
        self.conn.execute.return_value.fetchall.return_value = [dict(batch_id="B")]
        roster = dict(sources=[dict(batch_id="B", known_at="2026-12-26T10:00:00+08:00")])
        self.check.side_effect = inspect_day
        with (patch.object(daily_readiness, "_forecast_history", return_value=({}, DAY, {})) as history,
              patch.object(daily_readiness, "_forecast_rosters", return_value=[(DAY, roster, None)]),
              patch.object(daily_readiness, "_roster_issue", return_value=None),
              patch.object(daily_readiness, "_weather", return_value=None) as weather,
              patch.object(daily_readiness, "_candidate"), patch.object(daily_readiness, "_review", return_value={}),
              patch.object(daily_archive, "latest", return_value=None) as latest):
            for reader, error, ordinary in ((weather, TimeoutError, "forecast_inputs_unavailable"),
                                            (history, psycopg.errors.SerializationFailure, "database_unavailable"),
                                            (latest, ConnectionError, "archive_invalid")):
                with self.subTest(boundary=ordinary):
                    reader.side_effect = error(SECRET)
                    code, report = self.invoke()
                    normal = inspect_day("status", **self.check.call_args.kwargs)
                    reader.side_effect = None
                    self.assertEqual((code, report["status"]), (1, "failed"))
                    self.assertEqual([a["reason"] for a in report["executions"][0]["attempts"]],
                                     ["transient_error"] * 2)
                    self.assertNotIn(ordinary, report["days"][0]["issues"])
                    self.assertIn(ordinary, normal["issues"])
        self.write.assert_not_called()

    def test_pilot_schedule_failure_does_not_change_concurrent_or_subsequent_plans(self):
        args = dict(market="hainan", portfolio="海南零售", delivery_date=DAY, period_end=DAY + timedelta(days=6),
                    now=NOW, pilot_db=PILOT)
        owner = current_thread()
        parallel = []

        def unavailable():
            if current_thread() is owner:
                parallel.append(pool.submit(inspect_day, "plan", **args).result()["issues"])
            raise TimeoutError(SECRET)

        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(daily.schedule, "load_settings",
                                                                    side_effect=unavailable) as settings:
            code, report = self.invoke()
            self.assertEqual((code, report["status"]), (1, "failed"))
            self.assertEqual(parallel, [["schedule_unavailable"]] * 2)
            settings.side_effect = TimeoutError(SECRET)
            for action in ("plan", "status"):
                self.assertEqual(inspect_day(action, **args)["issues"], ["schedule_unavailable"])
        self.write.assert_not_called()

    def test_original_timeout_retries_without_reclassifying_an_invalid_workbook(self):
        point = dict(sha256="A", source_row=1, source_file="file", archive_path="file", primary_sheet="page")

        def read(*args):
            return daily.daily_verify._originals(DAY, [point])

        def check(*args, **kwargs):
            return daily.daily_verify.verify(DSN, self.root, portfolio="海南零售", delivery_date=DAY, cutoff=NOW,
                                             period_id="P", period_start=DAY, period_end=DAY + timedelta(days=6),
                                             period_cutoff=NOW, review_date=DAY - timedelta(days=1), settlement_revision=2)

        self.check.side_effect = check
        with (patch.object(daily.daily_verify, "_files", side_effect=read),
              patch.object(daily.store, "_workbook_bytes", side_effect=TimeoutError(SECRET)) as workbook):
            for error, reasons in ((TimeoutError, ["transient_error"] * 2), (ValueError, ["inspect_failed"])):
                with self.subTest(error=error):
                    workbook.side_effect = error(SECRET)
                    code, report = self.invoke()
                    self.assertEqual((code, report["status"]), (1, "failed"))
                    self.assertEqual([a["reason"] for a in report["executions"][0]["attempts"]], reasons)
                    self.assertEqual(check()["errors"], ["结算原件缺失、指纹不符或工作表无法读取"])
        self.write.assert_not_called()

    def test_refresh_cannot_publish_fewer_products_than_the_latest_locked_archive(self):
        self.saved.add((DAY, 3))
        original = self.output / (str(DAY) + "-" + "a" * 16)
        previous = SimpleNamespace(folder=original, manifest={"issues": {}}, sequence=1)

        def publish(*args, **kwargs):
            content = dict(target={}, pilot_db=PILOT, issues={"multi_day.json": "missing"})
            return daily_archive.publish(self.output, self.root, content, preserve_products=True)

        self.write.side_effect = publish
        with (patch("src.daily_pilot._history", return_value={original}),
              patch.object(daily_archive, "_history", return_value=[previous]),
              patch.object(daily_archive, "read", return_value={}),
              patch.object(daily_archive, "_check_record"),
              patch.object(daily_archive, "validate", return_value=previous.manifest) as inspected):
            code, report = self.invoke("--refresh")
        self.assertEqual((code, report["status"]), (1, "failed"))
        self.assertEqual(report["executions"][0]["attempts"][0]["reason"], "archive_product_regression")
        self.assertEqual(report["days"][0]["archive"], original.name)
        inspected.assert_called_once_with(original, PILOT)
        self.assertFalse((self.root / "manifest.json").exists())

    def test_failed_post_publication_read_cannot_report_success(self):
        self.check.side_effect = lambda action, **kw: self.inspect(action, **kw) if not self.saved else result(
            "failed", dict(kw, review_date=None))
        code, report = self.invoke()
        self.assertEqual((code, report["status"]), (1, "failed"))
        self.assertEqual(self.write.call_count, 1)
        self.assertEqual(report["executions"][0]["attempts"][0]["result"], "failed")

    def test_refresh_before_publish_retries_the_write_even_when_an_older_archive_exists(self):
        self.saved.add((DAY, 3))
        old = self.output / (str(DAY) + "-" + "a" * 16)
        self.write.side_effect = [TimeoutError(SECRET), (old, {"status": "verified"})]
        with (patch.object(daily_archive, "read", return_value={"target": {}}),
              patch.object(daily_archive, "_history", return_value=[SimpleNamespace(folder=old)])):
            code, report = self.invoke("--refresh")
        self.assertEqual((code, report["status"]), (0, "verified"))
        self.assertEqual(self.write.call_count, 2)
        self.assertEqual([a["result"] for a in report["executions"][0]["attempts"]], ["failed", "reused"])

    def test_transient_failure_cannot_switch_candidates_on_retry(self):
        def check(action, **kw):
            day = self.inspect(action, **kw)
            if self.write.called:
                day["candidate_id"] = "FC_" + "b" * 64
            return day

        self.check.side_effect = check
        self.write.side_effect = TimeoutError(SECRET)
        code, report = self.invoke()
        self.assertEqual((code, report["status"]), (1, "failed"))
        self.assertEqual(self.write.call_count, 1)

    def test_post_check_rejects_an_updated_forecast_revision_for_the_same_delivery(self):
        def inspect(action, **kw):
            day = self.inspect(action, **kw)
            if self.write.called:
                day["forecast_revision"] += 1
            return day

        self.check.side_effect = inspect
        code, report = self.invoke("--settlement-at-cutoff")
        self.assertEqual((code, report["status"]), (1, "failed"))

    def test_an_earlier_damaged_archive_blocks_refresh_and_reuse(self):
        self.saved.add((DAY, 3))
        current = self.output / (str(DAY) + "-" + "a" * 16)
        earlier = self.output / (str(DAY) + "-" + "b" * 16)
        with (patch.object(daily_archive, "read", return_value={"target": {}}),
              patch.object(daily_archive, "_history", return_value=[SimpleNamespace(folder=p) for p in (earlier, current)]),
              patch.object(daily_archive, "validate", side_effect=ValueError(SECRET)) as check):
            self.assertEqual(self.invoke("--refresh")[0], 1)
            self.assertEqual(self.invoke()[0], 1)
        self.assertEqual(check.call_count, 2)
        check.assert_called_with(earlier, PILOT)
        self.write.assert_not_called()

    def test_an_old_exact_refresh_match_is_not_reported_as_the_latest_archive(self):
        self.saved.add((DAY, 3))
        current = self.output / (str(DAY) + "-" + "a" * 16)
        earlier = self.output / (str(DAY) + "-" + "b" * 16)
        self.write.side_effect = [(earlier, {"status": "verified"})]
        with (patch.object(daily_archive, "read", return_value={"target": {}}),
              patch.object(daily_archive, "_history", return_value=[SimpleNamespace(folder=p) for p in (earlier, current)]),
              patch.object(daily_archive, "validate")):
            code, report = self.invoke("--refresh")
        self.assertEqual((code, report["status"]), (1, "failed"))
        self.assertEqual(report["days"][0]["archive"], current.name)

    def test_late_roster_blocks_new_period_even_if_effective_dates_appear_complete(self):
        settings = {"cutoff": (NOW - timedelta(minutes=1)).strftime("%H:%M")}
        target = daily_readiness.archive_target("海南零售", DAY, DAY + timedelta(days=6), settings, None, DAY - timedelta(days=2), 3)
        preflight = {**target, "review_algorithm_id": None,
                     "products": [dict(product="multi_day", readiness="blocked", blocking_dates=[str(DAY)])]}
        with (patch.object(daily_readiness, "review_source", return_value=(None, "no review")),
              patch.object(daily.daily_actuals, "build_actuals", return_value=({}, {})),
              patch.object(daily, "_missing_rosters", return_value=[]),
              patch.object(daily.periods, "generate", side_effect=AssertionError) as save):
            with self.assertRaises(daily.DeliveryError):
                daily._generate(DSN, "read", target, self.root, preflight=preflight | {"settlement_revision": 4})
            self.assertFalse(any(self.root.iterdir()))
            issues, _ = daily._generate(DSN, "read", target, self.root, preflight=preflight)
        self.assertIn(str(DAY), issues["multi_day.json"])
        self.assertEqual({p.name for p in self.root.iterdir()}, {"arrival.json", "anomalies.json"})
        save.assert_not_called()

    def test_malformed_receipt_or_wrong_candidate_is_never_used_for_generation(self):
        for damage in ({"issues": ["candidate_inputs_mismatch"]}, {"private": SECRET}):
            self.check.side_effect = lambda action, **kw: self.inspect(action, **kw) | damage
            self.assertEqual(self.invoke()[0], 1)
        self.write.assert_not_called()

    def test_symlinked_delivery_root_fails_closed(self):
        self.output.parent.mkdir(parents=True)
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        self.output.symlink_to(elsewhere)
        self.assertEqual(self.invoke()[0], 1)
        self.write.assert_not_called()
        self.assertEqual(list(elsewhere.iterdir()), [])
