"""Public commands must not publish anything, change the control, or relabel a study as an adoption."""

from contextlib import nullcontext, redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from unittest import TestCase
from unittest.mock import Mock, patch

from src import cli, daily_archive, local_db
from src.forecast import algorithm_reports, candidates, comparison, daily_reports, periods, schedule
from src.hainan_readiness import SyncRequired
from src.markets import LOCAL, SettlementRevisionNotFound
from src.modeling import similar_base
from src.versions import fingerprint
from tests.hainan_models import hainan_forward


DAY = date(2025, 12, 30)
AT = datetime(2025, 12, 29, 11, tzinfo=LOCAL)
NOW = AT + timedelta(minutes=7)
PORTFOLIO = "海南零售"
ARGS = ["--market", "hainan", "--delivery-date", str(DAY)]
SETTINGS = dict(version=schedule.VERSION, cutoff="11:00", portfolios={"hainan": [PORTFOLIO]},
                cutoff_through={"2025-12-27": "10:00", "2025-12-28": "09:00"})


def pair(day=DAY, gaps=0):
    origin = dict(day=str(day), cutoff=AT.isoformat(), input_revision=5, snapshot_id="S", roster_version="R",
                  user_hourly_batches={"2025-12-24": 17})
    source = dict(unit="MWh", revision=5, snapshot_id="S", available_at=AT.isoformat())
    plan = dict(load_through="2025-12-24", zeroed=0, month_absent=[])
    control = {"A": ["1", "2"] * 12, "B": ["2", "1"] * 12}
    missing = {f"G{i}": "缺参考" for i in range(gaps)}
    curves = {"workbench": control, hainan_forward.PRIMARY: {**control, "A": ["1", "3"] * 12}}
    methods = {"workbench": candidates.SIMILAR_METHOD, hainan_forward.PRIMARY: "layered_test"}
    batch = dict(market="hainan", portfolio=PORTFOLIO, source=source, origin=origin, members=2 + gaps,
                 reference_source=dict(origin=deepcopy(origin), weather={"version": "v1"}), plan=plan,
                 missing=missing, baseline="workbench", methods=methods, curves=curves,
                 workbench_fingerprint=fingerprint([candidates.SIMILAR_METHOD, control]),
                 load_through=plan["load_through"], max_gap_days=7 if day == DAY else 14)
    utc = AT.astimezone(UTC).isoformat()
    reference = deepcopy(batch["reference_source"])
    reference["origin"]["cutoff"] = utc
    users = [dict(user_code=k, gap=None, values=v) for k, v in control.items()]
    users += [dict(user_code=k, gap=v, values=[None] * 24) for k, v in missing.items()]
    saved = dict(delivery_date=str(day), market="hainan", portfolio=PORTFOLIO, scope="roster", cutoff=utc,
                 unit="MWh", method=candidates.SIMILAR_METHOD, users=users, roster_version="R", settlement_revision=5,
                 input=source, reference_source=reference, similar_days=plan, observed_mwh="72",
                 total_mwh=None if gaps else "72", coverage=dict(covered=2, members=2 + gaps, missing=gaps),
                 hours=[dict(hour=i, covered=2, observed_mwh="3", total_mwh=None if gaps else "3") for i in range(24)])
    return deepcopy({**saved, "candidate_id": "FC_" + fingerprint(saved)}), batch


class ForecastCli(TestCase):
    def setUp(self):
        self.conn = Mock()
        self.conn.execute.return_value.fetchone.return_value = {"present": True}
        self.enterContext(patch.object(local_db, "local_connection", return_value="dbname=fixture"))
        self.enterContext(patch.object(schedule, "load_settings", return_value=SETTINGS))
        self.enterContext(patch.object(schedule, "saved_candidate", return_value=None))
        self.enterContext(patch.object(comparison, "read_snapshot", return_value=nullcontext(self.conn)))
        self.enterContext(patch.object(candidates, "generate", side_effect=AssertionError("试算不能发布")))
        self.enterContext(patch.object(periods, "generate", side_effect=AssertionError("试算不能保存期间")))
        self.gate = self.enterContext(patch.object(comparison, "require_synced"))
        self.build = self.enterContext(patch.object(hainan_forward, "build_primary"))

    def run_cli(self, *args, code=0, now=NOW):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = cli.main(list(args), now=now)
        self.assertEqual(err.getvalue(), "")
        self.assertNotIn("secret-value", out.getvalue())
        data = json.loads(out.getvalue())
        self.assertEqual(result, code, data.get("errors"))
        return data

    def test_one_build_same_clock_and_pinned_candidate_even_when_receive_is_down(self):
        old, self.build.return_value = pair()
        self.gate.side_effect = SyncRequired("离线")
        with (patch.object(schedule, "saved_candidate", return_value=old["candidate_id"]),
              patch.object(candidates, "read_in_snapshot", return_value=old)):
            data = self.run_cli("forecast", "compare", *ARGS)
        self.gate.assert_not_called()
        self.build.assert_called_once_with(self.conn, DAY, AT, paired=True)
        self.assertEqual((data["basis"], data["candidate_id"]), ("frozen_control", old["candidate_id"]))
        day, = data["days"]
        self.assertEqual((day["workbench"]["method"], day["workbench"]["source"]), (candidates.SIMILAR_METHOD, "frozen"))
        self.assertEqual((day["primary"]["method"], day["primary"]["source"]), ("layered_test", "research_preview"))
        self.assertEqual(day["delta_hours"], ["0", "1"] * 12)
        self.assertEqual(data["summary"]["delta_mwh"], "12")

    def test_equal_aggregate_cannot_hide_swapped_hours_late_input_or_roster_change(self):
        for field in ("swap", "cutoff", "weather", "receipt", "ledger", "roster", "wrong_id", "missing"):
            old, trial = pair(gaps=1)
            if field == "swap":
                control = trial["curves"]["workbench"]
                control["A"], control["B"] = control["B"], control["A"]
                trial["workbench_fingerprint"] = fingerprint([candidates.SIMILAR_METHOD, control])
            elif field == "weather":
                trial["reference_source"]["weather"]["version"] = "later"
            elif field == "receipt":
                trial["source"]["available_at"] = NOW.isoformat()
            elif field == "ledger":
                trial["origin"]["user_hourly_batches"]["2025-12-24"] = 18
            elif field == "roster":
                trial["origin"]["roster_version"] = "changed"
            elif field == "cutoff":
                trial["origin"]["cutoff"] = NOW.isoformat()
            elif field == "wrong_id":
                old["market"] = "guangdong"
            else:
                trial["missing"]["G0"] = "其他原因"
            self.build.return_value = trial
            with self.subTest(field=field), patch.object(candidates, "read_in_snapshot", return_value=old):
                data = self.run_cli("forecast", "compare", *ARGS, "--candidate-id", old["candidate_id"], code=2)
                self.assertEqual((data["errors"], data["days"]), (["frozen_control_mismatch"], []))

    def test_frozen_period_respects_original_limit_and_checks_derived_gap_index(self):
        end = DAY + timedelta(days=1)
        days, records = [], {}
        for day in (DAY, end):
            saved, _ = pair(day)
            days.append(dict(date=str(day), members=2, covered=2, expected_candidate_id=saved.pop("candidate_id")))
            records[str(day)] = saved
        header = dict(start_date=str(DAY), end_date=str(end), horizon="multi_day", market="hainan",
                      portfolio=PORTFOLIO, scope="roster", method=candidates.SIMILAR_METHOD, unit="MWh",
                      input=records[str(DAY)]["input"], cutoff=AT.isoformat())
        calendar = dict(days=days, coverage_gaps={"users": [], "empty_dates": []})
        evidence = {"daily": records}
        self.conn.execute.return_value.fetchone.return_value = dict(header=header, calendar=calendar, evidence=evidence)
        for params, expected in (({}, 7), ({"max_gap_days": 14}, 14)):
            header["params"] = params
            pid = periods._period_id(header, calendar, evidence)
            args = ["forecast", "multi-day", *ARGS, "--period-id", pid, "--period-end", str(end)]
            valid = self.run_cli(*args)
            self.assertEqual([d["workbench"]["max_gap_days"] for d in valid["days"]], [expected] * 2)
            with patch.dict(header, schedule_candidate_id="FC_" + "0"*64):
                wrong = periods._period_id(header, calendar, evidence)
                with self.assertRaises(candidates.ForecastInputsChanged):
                    periods.frozen_daily(self.conn, wrong)
            with patch.dict(calendar["coverage_gaps"], empty_dates=[str(end)]):
                self.assertEqual(self.run_cli(*args, code=2)["errors"], ["frozen_control_mismatch"])
            with patch.dict(records[str(DAY)], observed_mwh="0"):
                self.assertEqual(self.run_cli(*args, code=2)["errors"], ["frozen_control_mismatch"])
        self.gate.assert_not_called()
        self.build.assert_not_called()

    def test_month_end_in_each_later_slot_uses_same_preceding_curves_as_saved_period(self):
        end = date(2027, 1, 31)
        for offset in range(1, 7):
            start = end - timedelta(days=offset)
            finish = start + timedelta(days=6)
            calls = []

            def predict(conn, market, portfolio, day, cutoff, *, preceding, persist_roster, max_gap_days):
                calls.append((day, tuple(preceding), persist_roster, max_gap_days))
                payload, _ = pair(day)
                payload.pop("candidate_id")
                payload["market"] = market
                return payload, None

            with self.subTest(offset=offset), patch.object(candidates, "similar_candidate", predict):
                args = (start, finish, "guangdong", "广东零售", AT)
                periods.daily_candidates(self.conn, *args, persist_roster=True)
                expected = [(d, keys, False, limit) for d, keys, _, limit in calls]
                calls.clear()
                result = comparison.preview("dsn", market=args[2], portfolio=args[3], start=start,
                                            end=finish, cutoff=AT, method="workbench")
                self.assertEqual(calls, expected)
                self.assertEqual(calls[offset][1], tuple(str(start + timedelta(days=i)) for i in range(offset)))
                self.assertEqual(result["basis"], "as_of_preview")
                self.assertTrue(all(d["workbench"]["source"] == "preview" for d in result["days"]))

    def test_guangdong_link_is_only_used_for_a_full_original_week(self):
        with patch.object(schedule, "guangdong_period", return_value="period") as lookup:
            for offset in (2, 6):
                linked = schedule.linked_periods(self.conn, Path("."), "guangdong", "广东零售", DAY,
                                                 DAY + timedelta(days=offset), AT, "original")
                self.assertEqual(linked, ["period"] if offset == 6 else [])
            lookup.assert_called_once_with(self.conn, "original")

    def test_conflicting_or_damaged_scheduled_periods_never_trigger_a_new_trial(self):
        with (patch.object(schedule, "saved_candidate", return_value="FC_" + "b" * 64),
              patch("src.daily_archive.scheduled_periods") as lookup):
            lookup.return_value = ["PF_" + k * 64 for k in "ab"]
            data = self.run_cli("forecast", "multi-day", *ARGS, code=2)
            self.assertEqual((data["errors"], data["period_ids"]), (["ambiguous_period"], lookup.return_value))
            lookup.side_effect = daily_archive.DeliveryError("secret-value")
            self.assertEqual(self.run_cli("forecast", "multi-day", *ARGS, code=2)["errors"], ["archive_invalid"])
        self.gate.assert_not_called()
        self.build.assert_not_called()

    def test_seven_day_preview_keeps_missing_cells_out_of_portfolio_total(self):
        self.build.side_effect = lambda conn, day, at, paired: pair(day, gaps=11 if day.year == 2026 else 0)[1]
        end = DAY + timedelta(days=6)
        data = self.run_cli("forecast", "compare", *ARGS, "--period-end", str(end), code=2)
        self.gate.assert_called_once_with("dbname=fixture", cutoff=AT, through=end, snapshot=self.conn)
        self.assertEqual(self.build.call_count, 7)
        summary = data["summary"]["workbench"]
        self.assertEqual((summary["complete_days"], summary["covered_member_days"], summary["member_days"]), (2, 14, 69))
        self.assertEqual(summary["observed_mwh"], "504")
        self.assertIsNone(summary["total_mwh"])
        self.assertIsNone(data["days"][-1]["primary"]["total_mwh"])

    def test_cutoff_uses_the_business_date_and_never_falls_back_to_a_fresh_trial_after_receive_failure(self):
        self.gate.side_effect = SyncRequired("secret-value")
        with patch.object(schedule, "saved_candidate", return_value=None):
            for day, hour in [(28, 10), (29, 9), (30, 11)]:
                args = [*ARGS[:-1], f"2025-12-{day}"]
                data = self.run_cli("forecast", "day-ahead", *args, code=2)
                self.assertEqual(data["errors"], ["sync_required"])
                self.assertEqual(self.gate.call_args.kwargs["cutoff"], AT.replace(day=day-1, hour=hour))
            before = self.run_cli("forecast", "compare", *ARGS, code=2, now=AT-timedelta(seconds=1))
            self.assertEqual(before["status"], "pending")
        self.build.assert_not_called()

    def test_invalid_requests_stop_before_connecting_or_printing_values(self):
        fc, pf = "FC_" + "1" * 64, "PF_" + "a" * 64
        bad = [
            ["forecast", "day-ahead", *ARGS, "--cutoff", "2025-12-29T11:00"],
            ["forecast", "day-ahead", *ARGS, "--cutoff", "2025-12-29T12:00+08:00"],
            ["forecast", "compare", *ARGS, "--method", "primary"],
            ["forecast", "compare", "--market", "guangdong", "--portfolio", "甲", "--delivery-date", str(DAY)],
            ["forecast", "multi-day", *ARGS, "--candidate-id", fc],
            ["forecast", "compare", *ARGS, "--period-id", pf, "--period-end", "2026-01-06"],
            ["forecast", "day-ahead", *ARGS, "--portfolio", "secret-value", "--portfolio", "b"],
            ["forecast", "multi-day", *ARGS[:-1], "9999-12-31"], ["report"], ["review", "--candidate-id", fc],
            ["review", "--algorithm-id", "AF_hainan_" + "a" * 64, "--revision", "4"],
            ["report", "--adoption-id", "secret-value"]]
        for args in bad:
            with self.subTest(group=args[0]):
                self.run_cli(*args, code=64)
        self.run_cli("forecast", "day-ahead", *ARGS, code=64, now=NOW.replace(tzinfo=None))
        local_db.local_connection.assert_not_called()

    def test_trial_and_unscored_study_are_never_confirmed_or_complete(self):
        trial = "TR_" + "b" * 32
        with patch.object(daily_reports, "forecast_report", return_value=dict(
                mode="trial", adoption_id=trial, report_status="adopted", summary={"missing_cells": 0})) as build:
            result = self.run_cli("report", "--adoption-id", trial)
            self.assertEqual(result["report"]["report_status"], "trial")
            self.assertIn("default_transaction_read_only", build.call_args.args[0])
        with patch.object(daily_reports, "review_report", side_effect=SettlementRevisionNotFound("secret-value")):
            result = self.run_cli("review", "--adoption-id", trial, "--revision", "7", code=2)
            self.assertEqual(result["errors"], ["revision_not_found"])
        with patch.object(algorithm_reports, "daily", return_value=dict(coverage=4, roster=4, settled={"users": 3})):
            result = self.run_cli("review", "--algorithm-id", "AF_hainan_" + "c" * 64, code=2)
            self.assertEqual(result["status"], "gaps")

    def test_reused_inputs_must_belong_to_this_delivery_and_cutoff(self):
        source = dict(available_at=AT.isoformat())
        roster = dict(market="hainan", portfolio=PORTFOLIO, delivery_date=str(DAY), cutoff=AT.isoformat())
        for changes in (dict(market="guangdong"), dict(delivery_date="2026-01-01"), dict(cutoff=NOW.isoformat())):
            with self.assertRaisesRegex(ValueError, "截止不一致"):
                similar_base.operational(self.conn, "hainan", PORTFOLIO, DAY, AT, max_gap_days=7,
                                         inputs=(source, {**roster, **changes}))

    def test_help_does_not_load_database_or_models(self):
        for group in ("forecast", "report", "review"):
            result = subprocess.run([sys.executable, "-B", "-S", "-m", "src.cli", group, "--help"],
                                    cwd=Path(__file__).resolve().parents[1], capture_output=True)
            self.assertEqual((result.returncode, result.stderr), (0, b""))
