"""The read-only JSON boundary must also work outside a configured workstation."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, date, datetime, timedelta
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from src import cli, daily_receipt


ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 30, 16, 1, tzinfo=UTC)
PRODUCTS = ["arrival", "anomalies", "day_ahead", "multi_day", "forecast", "review"]
SECRET = "sensitive-input-do-not-report"
COMPLETE = dict(expected_users=1, received_users=1, complete_users=1, missing_users=0, scope_users=0,
                missing_hours=0, excluded_users=0, zero_users=1, status="complete")


def result(status, request):
    start = request["delivery_date"]
    day, items = daily_receipt.new_day(request["market"], start, request["period_end"], request["review_date"])
    readiness = status if status in ("ready", "pending", "blocked") else "ready"
    verification = "unverified" if status == readiness else status
    day.update(portfolio=request["portfolio"], cutoff=f"{start - timedelta(days=1)}T00:00:00+08:00", status=status,
               issues=[], readiness=readiness, verification=verification, products=list(items.values()))
    if status in ("ready", "verified"):
        review = request["review_date"] or start - timedelta(days=2)
        candidate, adoption = request["review_candidate"], request["review_adoption"]
        day.update(as_of=day["cutoff"], forecast_revision=2, forecast_trial=False, candidate_id="FC_" + "1" * 64,
                   latest_load_date=str(review), latest_arrival_date=str(review), arrival_date=str(review),
                   review_date=str(review), review_cutoff=f"{review - timedelta(days=1)}T10:00:00+08:00",
                   review_candidate_id=candidate, review_adoption_id=adoption, coverage=COMPLETE.copy(),
                   review_algorithm_id=None if candidate or adoption else "AF_hainan_" + "2" * 64,
                   settlement_revision=request["revision"] or 3)
    if verification != "unverified":
        day["archive"] = day["delivery_date"] + "-" + "a" * 16
        day["period_id"] = "PF_" + "3" * 64
    for item in items.values():
        item.update(status=status, readiness=readiness, verification=verification)
    return day


class DailyCli(TestCase):
    def setUp(self):
        self.inspect = Mock(side_effect=lambda action, **kw: result("ready", kw))
        module = SimpleNamespace(inspect_day=self.inspect)
        # The CLI imports the function lazily. Stub the import itself so module
        # cache restoration between cases can never reconnect to the real collector.
        self.update_data = SimpleNamespace(run_hainan_daily=Mock(side_effect=AssertionError))
        self.enterContext(patch.dict(sys.modules, {"src.daily_readiness": module, "src.update_data": self.update_data}))

    def invoke(self, *args, now=NOW, action="plan"):
        output, log = StringIO(), StringIO()
        with redirect_stdout(output), redirect_stderr(log):
            code = cli.main(["daily", action, "--market", "hainan", *args], now=now)
        self.assertNotIn(SECRET, output.getvalue() + log.getvalue())
        self.assertNotIn("Traceback", log.getvalue())
        return code, json.loads(output.getvalue())

    def test_beijing_defaults_and_json_alias(self):
        code, receipt = self.invoke()
        self.assertEqual((code, receipt["schema_version"], receipt["command"], receipt["status"]),
                         (0, 1, "daily plan", "ready"))
        self.assertEqual((receipt["market"], receipt["portfolio"], receipt["errors"]), ("hainan", "海南零售", []))
        self.assertEqual((receipt["checked_at"], receipt["pilot_db"]), (NOW.isoformat(), None))
        self.assertEqual(self.invoke("--json"), (code, receipt))
        self.assertEqual(self.inspect.call_args.kwargs["delivery_date"], date(2027, 1, 1))
        self.assertEqual(self.inspect.call_args.kwargs["period_end"], date(2027, 1, 7))
        self.assertEqual(self.inspect.call_args.kwargs["now"], NOW)

    def test_run_preserves_one_local_window_and_does_not_disclose_failure_details(self):
        start = date(2027, 1, 1)
        day = result("verified", dict(delivery_date=start, period_end=start + timedelta(days=6),
                                      market="hainan", portfolio="海南零售", review_date=None, revision=None,
                                      review_candidate=None, review_adoption=None))
        proof = dict(status="verified")
        with patch.object(self.update_data, "run_hainan_daily", return_value=(day, proof)) as collect:
            code, report = self.invoke(action="run")
            collect.assert_called_once_with(start, NOW, latest=False, period_end=start + timedelta(days=6))
            self.assertEqual((code, report["command"], report["mode"]), (0, "daily run", "sync_and_forecast"))
            self.assertEqual(report["days"], [day])
            self.assertEqual(report["report_copy"]["required"], ["forecast", "review"])
            self.assertEqual(report["report_copy"]["archive"], day["archive"])
            collect.return_value = day, dict(status="blocked", failed_steps=["cloud-sync"])
            code, report = self.invoke(action="run")
            self.assertEqual((code, report["status"], report["errors"]), (2, "blocked", ["inputs_unavailable"]))
            self.assertNotIn("report_copy", report)
            self.assertEqual(report["days"], [day])
            for altered in (dict(day, private=SECRET), dict(day, delivery_date="2027-01-02"),
                            dict(day, archive=None)):
                collect.return_value = altered, proof
                self.assertEqual(self.invoke(action="run")[0], 1)
            collect.side_effect = RuntimeError(SECRET)
            code, report = self.invoke(action="run")
            self.assertEqual((code, report["status"], len(report["days"][0]["products"])), (1, "failed", 6))
        self.inspect.assert_not_called()

    def test_latest_rejects_a_scheduled_or_mistimed_receipt_even_after_a_successful_sync(self):
        start = date(2027, 1, 1)
        day = result("verified", dict(delivery_date=start, period_end=start + timedelta(days=6),
                                      market="hainan", portfolio="海南零售", review_date=None, revision=None,
                                      review_candidate=None, review_adoption=None))
        proof = dict(status="verified", checked_at=NOW.isoformat())
        with patch.object(self.update_data, "run_hainan_daily", return_value=(day, proof)) as collect:
            self.assertEqual(self.invoke("--latest", action="run")[0], 1)
            collect.assert_called_once_with(start, NOW, latest=True, period_end=start + timedelta(days=6))
            day["forecast_basis"] = "latest_candidate"
            self.assertEqual(self.invoke("--latest", action="run")[0], 1)
            day.update(cutoff=NOW.isoformat(), as_of=NOW.isoformat())
            code, report = self.invoke("--latest", action="run")
            self.assertEqual(code, 0)
            self.assertEqual(report["report_copy"]["archive"], day["archive"])
            for failures, expected, code in ((dict(status="blocked", failed_steps=["cloud-sync"]), "blocked", 2),
                                             (dict(proof, failed_steps=["hainan-daily"]), "failed", 1)):
                collect.return_value = None, failures
                actual, report = self.invoke("--latest", action="run")
                self.assertEqual((actual, report["status"], report["sync"]), (code, expected, failures))
                slot, = report["days"]
                self.assertEqual((slot["status"], slot["forecast_basis"], slot["archive"], slot["candidate_id"]),
                                 (expected, "latest_candidate", None, None))

    def test_latest_requires_an_explicit_matching_end_to_shorten_the_week(self):
        start = date(2027, 1, 1)
        day = result("verified", dict(delivery_date=start, period_end=start + timedelta(days=2),
                                      market="hainan", portfolio="海南零售", review_date=None, revision=None,
                                      review_candidate=None, review_adoption=None))
        day.update(forecast_basis="latest_candidate", cutoff=NOW.isoformat(), as_of=NOW.isoformat())
        proof = dict(status="verified", checked_at=NOW.isoformat())
        with patch.object(self.update_data, "run_hainan_daily", return_value=(day, proof)) as collect:
            for end in ("2026-12-31", "2027-01-01", "2027-01-08"):
                self.assertEqual(self.invoke("--latest", "--period-end", end, action="run")[0], 64)
            collect.assert_not_called()
            self.assertEqual(self.invoke("--latest", action="run")[0], 1)
            self.assertEqual(self.invoke("--latest", "--period-end", "2027-01-02", action="run")[0], 1)
            code, report = self.invoke("--latest", "--period-end", "2027-01-03", action="run")
            self.assertEqual((code, report["days"]), (0, [day]))
            self.assertEqual(collect.call_args.kwargs["period_end"], start + timedelta(days=2))

    def test_run_rejects_overrides_before_opening_the_business_database(self):
        from src import daily

        with patch.object(daily, "hainan_connection") as connect:
            for options in (("--portfolio", SECRET), ("--pilot-db", "gridline_daily_pilot_20261228_1200"),
                            ("--lookback-days", "2"), ("--period-end", "2027-01-03"), ("--revision", "4"),
                            ("--review-date", "2026-12-15"), ("--expect-arrival-date", "2026-12-21"),
                            ("--review-candidate", "FC_" + "a" * 64), ("--review-adoption", "TR_" + "b" * 32),
                            ("--refresh",), ("--settlement-at-cutoff",)):
                with self.subTest(options=options):
                    code, report = self.invoke(*options, action="run")
                    self.assertEqual((code, report["errors"]), (64, ["invalid_run_options"]))
            connect.assert_not_called()

    def test_each_missed_day_keeps_its_full_span_and_the_worst_result_wins(self):
        self.inspect.side_effect = lambda action, **kw: result(
            {30: "incomplete", 31: "pending", 1: "verified"}[kw["delivery_date"].day], kw)
        code, report = self.invoke("--lookback-days", "3", "--period-end", "2027-01-04", action="status")
        self.assertEqual((code, report["status"]), (1, "incomplete"))
        self.assertEqual([(d["delivery_date"], d["period_end"]) for d in report["days"]], [
            ("2026-12-30", "2027-01-02"), ("2026-12-31", "2027-01-03"), ("2027-01-01", "2027-01-04")])
        self.assertEqual({call.kwargs["now"] for call in self.inspect.call_args_list}, {NOW})

    def test_pending_blocked_and_gaps_are_distinct_from_success_and_invocation_errors(self):
        for action, status, expected in (("plan", "pending", 2), ("plan", "blocked", 2),
                                         ("status", "gaps", 2), ("status", "verified", 0)):
            with self.subTest(status=status):
                self.inspect.side_effect = lambda action, **kw: result(status, kw)
                code, report = self.invoke(action=action)
                self.assertEqual((code, report["status"]), (expected, status))

    def test_fixed_review_identity_passes_through_for_one_day_only(self):
        for key, identifier in (("review-candidate", "FC_" + "a" * 64), ("review-adoption", "TR_" + "0" * 32),
                                ("review-adoption", "AD_" + "f" * 32)):
            with self.subTest(key=key):
                code, report = self.invoke("--" + key, identifier, "--review-date", "2026-12-29", "--revision", "3",
                                           "--pilot-db", "gridline_daily_pilot_20261231_0930")
                self.assertEqual(code, 0)
                self.assertEqual(report["pilot_db"], "gridline_daily_pilot_20261231_0930")
                kw = self.inspect.call_args.kwargs
                self.assertEqual((kw[key.replace("-", "_")], kw["review_date"], kw["revision"]),
                                 (identifier, date(2026, 12, 29), 3))

    def test_expected_batch_and_historical_review_keep_distinct_dates_and_outcomes(self):
        def inspect(action, **kw):
            day = result("gaps", kw)
            day.update(review_date=str(kw["review_date"]), expected_arrival_date=str(kw["expected_arrival_date"]),
                       expected_arrival_status="missing", readiness="blocked", issues=["expected_arrival_missing"])
            day["products"][0].update(readiness="blocked", reasons=["expected_arrival_missing"])
            return day

        self.inspect.side_effect = inspect
        code, report = self.invoke("--review-date", "2026-12-20", "--expect-arrival-date", "2026-12-21",
                                   action="status")
        self.assertEqual((code, report["status"]), (2, "gaps"))
        day = report["days"][0]
        self.assertEqual((day["review_date"], day["expected_arrival_date"]), ("2026-12-20", "2026-12-21"))
        self.assertEqual((day["readiness"], day["verification"], day["expected_arrival_status"]),
                         ("blocked", "gaps", "missing"))

    def test_invalid_requests_never_open_a_business_connection_or_echo_values(self):
        candidate, adoption = "FC_" + "3" * 64, "AD_" + "b" * 32
        for args in (("--portfolio", " "), ("--portfolio", " " + SECRET), ("--market", SECRET),
                     ("--revision", "0"), ("--revision", "2147483648"), ("--pilot-db", SECRET),
                     ("--review-candidate", SECRET), ("--review-adoption", SECRET),
                     ("--review-candidate", candidate, "--review-adoption", adoption),
                     ("--review-date", "2027-01-01"), ("--delivery-date", "0001-01-01"),
                     ("--delivery-date", "9999-12-31"), ("--delivery-date", "2026-05-01T12:00:00"),
                     ("--delivery-date", "2026-12-01", "--delivery-date", "2027-01-01"),
                     ("--period-end", "2027-01-01"), ("--period-end", "2028-01-02"),
                     ("--lookback-days", "0"), ("--lookback-days", "32"),
                     ("--lookback-days", "2", "--delivery-date", "0001-01-02"),
                     ("--lookback-days", "2", "--review-date", "2026-12-25"),
                     ("--lookback-days", "2", "--expect-arrival-date", "2026-12-25"),
                     ("--expect-arrival-date", "2027-01-01"), ("--expect-arrival-date", SECRET),
                     ("--lookback-days", "2", "--revision", "2"),
                     ("--lookback-days", "2", "--review-adoption", adoption), ("--gen", SECRET)):
            with self.subTest(args=args):
                code, report = self.invoke(*args)
                self.assertEqual((code, report["days"]), (64, []))
                self.assertTrue(report["errors"])
        self.assertEqual(self.invoke(now=NOW.replace(tzinfo=None))[0], 64)
        self.inspect.assert_not_called()

    def test_internal_failure_preserves_remaining_days_without_leaking_diagnostics(self):
        def flaky(action, **kw):
            if kw["delivery_date"].day == 31:
                raise RuntimeError(SECRET)
            return result("ready", kw)

        self.inspect.side_effect = flaky
        code, report = self.invoke("--lookback-days", "2")
        self.assertEqual((code, report["status"]), (1, "failed"))
        self.assertEqual([d["status"] for d in report["days"]], ["failed", "ready"])
        self.assertEqual(len(report["days"][0]["products"]), 6)
        self.assertTrue(report["errors"])

    def test_no_green_result_for_empty_wrong_or_missing_receipts(self):
        for response in (None, {"status": "ready"}, {"status": "ready", "products": []}):
            self.inspect.side_effect = None
            self.inspect.return_value = response
            code, report = self.invoke()
            self.assertEqual((code, report["status"]), (1, "failed"))

    def test_green_flags_alone_cannot_replace_evidence(self):
        for action, state in (("plan", "ready"), ("status", "verified")):
            fields = ["as_of", "forecast_revision", "settlement_revision", "candidate_id", "review_date",
                      "review_cutoff", "arrival_date", "review_algorithm_id", "coverage"]
            if action == "status":
                fields += ["archive", "period_id"]
            for field in fields:
                with self.subTest(action=action, missing=field):
                    self.inspect.side_effect = lambda action, **kw: result(state, kw) | {field: None}
                    code, report = self.invoke(action=action)
                    self.assertEqual((code, report["status"], report["errors"]), (1, "failed", ["inspection_failed"]))

    def test_green_flags_with_ambiguous_or_incomplete_evidence_fail(self):
        for change in ({"review_candidate_id": "FC_" + "a" * 64}, {"arrival_date": "2026-12-24"},
                       {"as_of": "2026-12-31T00:01:00+08:00"},
                       {"review_date": "2027-01-01", "arrival_date": "2027-01-01"},
                       {"coverage": COMPLETE | {"status": "partial"}}, {"coverage": COMPLETE | {"missing_hours": 1}},
                       {"coverage": COMPLETE | {"expected_users": 0}}, {"coverage": COMPLETE | {"complete_users": 0}}):
            with self.subTest(change=change):
                self.inspect.side_effect = lambda action, **kw: result("ready", kw) | change
                self.assertEqual(self.invoke()[0], 1)

    def test_partial_plan_requires_consistent_counts_and_explicit_warnings_and_never_verifies(self):
        def partial(action, **kw):
            day = result("ready" if action == "plan" else "verified", kw)
            day["coverage"].update(status="partial", expected_users=2, missing_users=1, missing_hours=24)
            day["issues"] = ["settlement_partial"]
            for item in day["products"]:
                if item["product"] in ("arrival", "anomalies", "review"):
                    item["reasons"] = ["settlement_partial"]
            return day

        self.inspect.side_effect = partial
        self.assertEqual(self.invoke()[0], 0)
        self.assertEqual(self.invoke(action="status")[0], 1)
        for change in ({"complete_users": 0}, {"received_users": 2}, {"missing_hours": 23},
                       {"missing_hours": 25}, {"scope_users": 1}, {"zero_users": 2}):
            def inconsistent(action, **kw):
                day = partial(action, **kw)
                day["coverage"].update(change)
                return day

            self.inspect.side_effect = inconsistent
            self.assertEqual(self.invoke()[0], 1, change)
        self.inspect.side_effect = lambda action, **kw: partial(action, **kw) | {"issues": []}
        self.assertEqual(self.invoke()[0], 1)

    def test_fixed_review_cannot_be_substituted_but_may_be_unavailable(self):
        candidate, adoption = "FC_" + "a" * 64, "AD_" + "b" * 32
        for args, change in (
                (("--revision", "3"), {"settlement_revision": 4}),
                (("--review-date", "2026-12-15"), {"review_date": "2026-12-14", "arrival_date": "2026-12-14"}),
                (("--review-candidate", candidate), {"review_candidate_id": "FC_" + "c" * 64}),
                (("--review-adoption", adoption), {"review_adoption_id": "TR_" + "b" * 32}),
                (("--review-adoption", adoption), {"review_adoption_id": None, "review_algorithm_id": "AF_hainan_" + "b" * 64})):
            for state in ("ready", "blocked"):
                with self.subTest(option=args[0], state=state):
                    self.inspect.side_effect = lambda action, **kw: result(state, kw) | change
                    self.assertEqual(self.invoke(*args)[0], 1)
        self.inspect.side_effect = lambda action, **kw: result("blocked", kw)
        code, report = self.invoke("--revision", "3", "--review-adoption", adoption, "--review-date", "2026-12-15")
        self.assertEqual((code, report["status"]), (2, "blocked"))
        self.assertIsNone(report["days"][0]["review_adoption_id"])

    def test_bad_product_or_private_or_non_json_fields_fail_only_the_affected_day(self):
        for change in ({"customers": [SECRET]}, {"status": "blocked"}, {"reasons": [SECRET]},
                       {"verification": float("nan")}, {"verification": object()}):
            with self.subTest(field=next(iter(change))):
                def inspect(action, **kw):
                    day = result("ready", kw)
                    if kw["delivery_date"].day == 31:
                        day["products"][0].update(change)
                    return day

                self.inspect.side_effect = inspect
                code, report = self.invoke("--lookback-days", "2")
                self.assertEqual(code, 1)
                self.assertEqual([day["status"] for day in report["days"]], ["failed", "ready"])

    def test_only_public_nonnegative_coverage_counts_can_reach_stdout(self):
        self.assertEqual(daily_receipt.public_coverage({**COMPLETE, "observed_mwh": 0, "total_mwh": 0}), COMPLETE)
        for change in ({"customers": [SECRET]}, {"total_mwh": 5}, {"missing_hours": -1}, {"zero_users": True},
                       {"scope_users": SECRET}, {"status": SECRET}):
            with self.subTest(field=next(iter(change))):
                self.inspect.side_effect = lambda action, **kw: dict(result("ready", kw), coverage=COMPLETE | change)
                code, report = self.invoke()
                self.assertEqual((code, report["status"]), (1, "failed"))


class EntryPoints(TestCase):
    def test_module_help_and_usage_errors_need_only_the_standard_library(self):
        command = [sys.executable, "-B", "-S", "-m", "src.cli", "daily", "status"]
        help_text = subprocess.run([*command, "--help"], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(help_text.returncode, 0, help_text.stderr)
        self.assertIn("--lookback-days", help_text.stdout)
        usage = subprocess.run([*command, "--market", SECRET], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(usage.returncode, 64)
        self.assertNotIn(SECRET, usage.stdout + usage.stderr)
        self.assertTrue(json.loads(usage.stdout)["errors"])

    def test_executable_from_another_directory(self):
        result = subprocess.run([ROOT / "scripts/gridline", "daily", "plan", "--help"],
                                cwd=ROOT.parent, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--delivery-date", result.stdout)

    def test_missing_or_broken_project_python_returns_only_a_safe_failure(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        script = root / "scripts/gridline"
        script.parent.mkdir()
        script.symlink_to(ROOT / "scripts/gridline")
        python = root / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        for state in ("absent", "broken"):
            with self.subTest(state=state):
                if state == "broken":
                    python.symlink_to(root / "missing-runtime")
                files = list(root.rglob("*"))
                run = subprocess.run([script, "daily", "status", "--market", SECRET],
                                     cwd=ROOT, capture_output=True, text=True)
                self.assertEqual(run.returncode, 1)
                self.assertEqual(run.stderr, "")
                self.assertNotIn(SECRET, run.stdout)
                report = json.loads(run.stdout)
                self.assertEqual((report["errors"], report["days"]), (["interpreter_unavailable"], []))
                self.assertEqual((report["checked_at"], report["pilot_db"]), (None, None))
                self.assertCountEqual(files, list(root.rglob("*")))

    def test_isolated_process_without_settings_or_credentials_never_writes_or_starts_services(self):
        script = """
import os, runpy, sys
from src import runtime
runtime.ROOT = runtime.ROOT / 'tests' / 'absent-business-root'
def guard(event, args):
    if event == 'import' and args[0].split('.')[0] in {'fastapi', 'starlette', 'uvicorn'}:
        os._exit(93)
    if event == 'open' and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT):
        os._exit(91)
    if event in {'os.mkdir', 'os.remove', 'os.rename', 'socket.connect', 'subprocess.Popen'}:
        os._exit(92)
sys.addaudithook(guard)
runpy.run_module('src.cli', run_name='__main__')
"""
        for action in ("plan", "status"):
            with self.subTest(action=action):
                pilot = "gridline_daily_pilot_20261231_0930"
                run = subprocess.run([sys.executable, "-B", "-c", script, "daily", action, "--market", "hainan",
                                      "--pilot-db", pilot, "--portfolio", SECRET], cwd=ROOT, capture_output=True, text=True)
                self.assertEqual(run.returncode, 2, run.stderr)
                self.assertNotIn(SECRET, run.stdout + run.stderr)
                report = json.loads(run.stdout)
                self.assertEqual(report["pilot_db"], pilot)
                self.assertIsNotNone(datetime.fromisoformat(report["checked_at"]).utcoffset())
                self.assertIsNone(report["portfolio"])
                self.assertIn("schedule_unavailable", report["days"][0]["issues"])
                self.assertCountEqual([p["product"] for p in report["days"][0]["products"]], PRODUCTS)
        for command in (["context"], ["upstream"], ["positions", "--portfolio", SECRET, "--date", "2026-12-30"]):
            with self.subTest(action=command[0]):
                run = subprocess.run([sys.executable, "-B", "-c", script, *command, "--market", "hainan"],
                                     cwd=ROOT, capture_output=True, text=True)
                self.assertEqual(run.returncode, 2, run.stderr)
                self.assertEqual(run.stderr, "")
                self.assertEqual(json.loads(run.stdout), {"status": "blocked", "errors": ["local_inputs_unavailable"]})
