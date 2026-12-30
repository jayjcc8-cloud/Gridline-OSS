"""A day is owed even when there is no process, no database, or no archive."""

from contextlib import nullcontext, redirect_stdout
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import psycopg
from psycopg.conninfo import conninfo_to_dict

from src import cli, daily, daily_archive, daily_readiness as readiness


DAY = date(2026, 12, 28)
REVIEW = date(2026, 12, 21)
CUTOFF = datetime.fromisoformat("2026-12-27T10:00:00+08:00")
NOW = CUTOFF + timedelta(minutes=7)
BEFORE = CUTOFF - timedelta(minutes=1)
CANDIDATE = "FC_" + "a" * 64
ALGORITHM = "AF_hainan_" + "b" * 64
PERIOD = "PF_" + "c" * 64
ROSTER = dict(roster_version="R1", members=["private-row"], conflicts={}, scopes={"private-row": daily.store.METER_SCOPE},
              sources=[{"batch_id": "baseline", "known_at": "2026-11-01T00:00:00Z"}])
SOURCE = dict(revision=123, snapshot_id="S123", received_dates=[REVIEW], available_at="2026-12-23T00:00:00Z", unit="MWh",
              meter_scope=daily.store.METER_SCOPE, interval_semantics="HOUR_STARTING", trial=True)
RESOLVE_SPAN = daily.rosters.resolve_span
PRIMARY = readiness.primary_review
ARCHIVE = {"target": {"period_id": PERIOD}, "created_at": NOW.isoformat()}


def products(day):
    return {p["product"]: p for p in day["products"]}


class Readiness(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.hook(readiness, "ROOT", self.root)
        self.hook(readiness, "check_write_paths")
        self.connect = self.hook(readiness, "connection", "dbname=local")
        self.settings = self.hook(daily.schedule, "load_settings", {
            "version": daily.schedule.VERSION, "portfolios": {"hainan": ["H"]}, "cutoff": "10:00"})
        self.conn = Mock()
        self.conn.transaction.return_value = nullcontext()
        self.conn.execute.return_value.fetchone.return_value = {"candidate_id": CANDIDATE, "received": True}
        self.conn.execute.return_value.fetchall.return_value = [{"batch_id": "baseline"}]
        self.snapshot = self.hook(readiness, "read_snapshot", nullcontext(self.conn))
        self.span = self.hook(daily.rosters, "resolve_span", {DAY: ROSTER})
        self.roster = self.hook(daily.rosters, "delivery_roster", ROSTER)
        self.actuals = self.hook(daily.store, "monitor_source", (SOURCE, REVIEW, REVIEW))
        self.imported = self.hook(daily.store, "imported_source", SOURCE)
        self.rows = self.hook(readiness, "day_facts", [
            {"user_code": "private-row", "record_status": "VALID", "amounts": [Decimal(0)] * 24}])
        self.candidate = self.hook(daily.schedule.candidates, "read", dict(
            market="hainan", portfolio="H", scope="roster", unit="MWh", delivery_date=str(DAY), roster_version="R1",
            method=daily.schedule.candidates.SIMILAR_METHOD, candidate_id=CANDIDATE, generated_at=NOW.isoformat(),
            cutoff=CUTOFF.isoformat()))
        self.primary = self.hook(readiness, "primary_review", dict(cutoff="2026-12-20T10:00:00+08:00", revision=123,
                                 covered=1, scores={"workbench": True}, algorithm_ids={"workbench": ALGORITHM}))
        batch = dict(origin=dict(cutoff=self.primary.return_value["cutoff"], roster_version="R1"),
                     members=1, curves={"workbench": {"private-row": []}}, missing={})
        score = dict(kind="daily", snapshot_id="S123", as_of=SOURCE["available_at"], checked_at=NOW.isoformat())
        self.frozen = self.hook(daily.daily_verify, "_frozen_workbench", (batch, [], score))
        self.history = self.hook(readiness, "observed_bounds", {"last": date(2026, 12, 26)})
        self.batches = self.hook(readiness.forecast_load, "batches", {})
        self.hook(readiness, "known_day_type", "工")
        self.hook(readiness, "active_profiles", {"private-row": {"city_id": "C"}})
        self.weather = self.hook(readiness.pattern_inputs, "weather_window")
        self.weather.side_effect = lambda m, cities, d, cutoff, calendar, *a, **k: (
            {"C": dict.fromkeys(calendar, [28] * 4)}, {"C": {d: {}}})
        for obj, name in ((daily, "run"), (daily, "_generate"), (daily.periods, "generate"),
                          (daily.schedule.candidates, "generate"), (daily_archive, "publish"),
                          (psycopg, "connect"), (Path, "mkdir"), (Path, "write_text"), (Path, "write_bytes")):
            self.hook(obj, name).side_effect = AssertionError(name)

    def hook(self, owner, attr, result=None):
        if attr == "ROOT":
            return self.enterContext(patch.object(owner, attr, result))
        return self.enterContext(patch.object(owner, attr, return_value=result))

    def inspect(self, action="plan", **changes):
        args = dict(market="hainan", portfolio="H", delivery_date=DAY, period_end=DAY + timedelta(days=6), now=NOW)
        result = readiness.inspect_day(action, **{**args, **changes})
        self.assertEqual(list(products(result)), [Path(name).stem for name in daily_archive.PRODUCTS])
        self.assertEqual(len(result["products"]), 6)
        self.assertEqual(result["delivery"], "unverified")
        self.assertNotIn("private-row", json.dumps(result, allow_nan=False))
        for statement in self.conn.execute.call_args_list:
            self.assertTrue(statement.args[0].lstrip().startswith("SELECT"))
        return result

    def test_pre_cutoff_expiry_blocks_all_three_dates_without_shortening(self):
        self.span.return_value[date(2027, 1, 1)] = {**ROSTER, "members": []}
        result = self.inspect(now=BEFORE)
        items = products(result)
        self.assertEqual(items["multi_day"]["status"], "blocked")
        self.assertIn("roster_missing", items["multi_day"]["reasons"])
        self.assertEqual(items["multi_day"]["blocking_dates"], ["2027-01-01", "2027-01-02", "2027-01-03"])
        self.assertEqual([items[k]["status"] for k in ("day_ahead", "forecast")], ["pending"] * 2)
        self.assertEqual(result["as_of"], BEFORE.isoformat())
        self.assertEqual(result["cutoff"], CUTOFF.isoformat())
        self.span.assert_called_once_with(self.conn, "hainan", "H", DAY, date(2027, 1, 3), BEFORE, persist=False)
        self.assertTrue(all(c.args[3] == BEFORE and c.kwargs["require_receipts"] for c in self.weather.call_args_list))
        self.assertIsNone(result["candidate_id"])

    def test_actuals_distinguish_measured_zero_partial_and_missing_batch(self):
        members = ["private-row", "partial", "absent"]
        self.roster.return_value = {**ROSTER, "members": members, "scopes": dict.fromkeys(members, daily.store.METER_SCOPE)}
        self.frozen.return_value[0].update(members=3, missing={"partial": [], "absent": []})
        self.rows.return_value.append(dict(user_code="partial", amounts=[Decimal(1)] * 23 + [None],
                                           record_status="PARTIAL"))
        result = self.inspect()
        self.assertEqual(result["coverage"], dict(expected_users=3, received_users=2, complete_users=1,
                         missing_users=1, scope_users=0, missing_hours=25, excluded_users=0,
                         status="partial", zero_users=1))
        self.assertEqual((result["status"], result["readiness"], result["issues"]),
                         ("ready", "ready", ["settlement_partial"]))
        for key, item in products(result).items():
            self.assertEqual((item["readiness"], item["blocking_dates"]), ("ready", []))
            self.assertEqual(item["reasons"], ["settlement_partial"] if key in ("arrival", "anomalies", "review") else [])
        self.conn.execute.return_value.fetchone.return_value["received"] = False
        supplement = self.inspect()
        self.assertIn("settlement_batch_missing", supplement["issues"])
        self.assertEqual(products(supplement)["arrival"]["readiness"], "blocked")
        self.conn.execute.return_value.fetchone.return_value["received"] = True
        self.rows.return_value.pop(0)
        self.assertEqual(products(self.inspect())["review"]["readiness"], "blocked")
        self.rows.return_value = []
        result = self.inspect(review_date=REVIEW + timedelta(days=1), revision=123)
        self.assertEqual(result["latest_arrival_date"], str(REVIEW))
        self.assertEqual(result["arrival_date"], str(REVIEW + timedelta(days=1)))
        self.assertEqual(result["coverage"]["status"], "no_data")
        self.assertEqual(result["coverage"]["zero_users"], 0)
        self.assertIn("settlement_batch_missing", result["issues"])
        self.actuals.assert_called_with(self.conn, 123, include_received_dates=True)

    def test_partial_receipt_preserves_hard_blocks_and_file_verification(self):
        self.roster.return_value = {**ROSTER, "members": ["private-row", "absent"],
                                    "scopes": {**ROSTER["scopes"], "absent": daily.store.METER_SCOPE}}
        self.frozen.return_value[0].update(members=2, missing={"absent": []})
        directory = self.root / f"{DAY}-{'a' * 16}-{'b' * 16}"
        checked = dict(status="verified", checks=dict.fromkeys(daily_archive.PRODUCTS, {}))
        with (patch.object(daily_archive, "latest", return_value=directory),
              patch.object(daily_archive, "read", return_value=ARCHIVE),
              patch.object(readiness.daily_verify, "recheck", return_value=checked)):
            day = self.inspect("status")
            self.assertEqual((day["status"], day["verification"], day["readiness"]), ("gaps", "verified", "ready"))
            self.assertEqual(products(day)["anomalies"]["status"], "gaps")
            self.assertEqual(products(day)["forecast"]["status"], "verified")
        self.frozen.side_effect = ValueError("invalid review")
        day = self.inspect()
        self.assertEqual([p["product"] for p in day["products"] if p["readiness"] == "blocked"], ["review"])
        self.assertIn("review_version_unavailable", day["issues"])

    def test_missing_raw_review_batch_preserves_the_other_five(self):
        self.frozen.side_effect = ValueError("private-row")
        result = self.inspect()
        self.assertEqual(result["coverage"]["complete_users"], 1)
        self.assertEqual([p["product"] for p in result["products"] if p["status"] != "ready"], ["review"])
        self.assertIsNone(result["review_algorithm_id"])
        self.assertIn("review_version_unavailable", result["issues"])

    def test_missing_forecast_tables_are_not_database_outages(self):
        for owner, function, affected in ((readiness.schedule, "saved_candidate", {"day_ahead", "forecast"}),
                                          (readiness.forecast_load, "batches", {"day_ahead", "multi_day", "forecast"})):
            with self.subTest(function=function), patch.object(owner, function,
                                                             side_effect=psycopg.errors.UndefinedTable("private-row")):
                result = self.inspect()
                self.assertNotIn("database_unavailable", result["issues"])
                self.assertEqual({p["product"] for p in result["products"] if p["status"] != "ready"}, affected)

    def test_captured_forecast_uses_the_earlier_clock_and_receipt(self):
        self.imported.side_effect = lambda conn, stamp, revision=None: SOURCE if stamp > CUTOFF else None
        result = self.inspect()
        self.assertIn("forecast_settlement_missing", result["issues"])
        self.assertEqual(result["settlement_revision"], 123)
        self.assertIsNone(result["forecast_revision"])
        self.assertEqual(products(result)["review"]["status"], "ready")

    def test_bad_candidate_does_not_select_an_older_bundle_without_one(self):
        self.candidate.return_value["portfolio"] = "private-row"
        with patch.object(daily_archive, "latest", return_value=None) as latest:
            result = self.inspect("status")
        latest.assert_not_called()
        self.assertIn("candidate_invalid", result["issues"])
        self.assertIsNone(result["candidate_id"])

    def test_weather_floor_of_the_operational_pool_is_not_a_forecast(self):
        self.weather.side_effect = lambda m, cities, d, cutoff, calendar, *a, **k: (
            {"C": {max(calendar): [28] * 4}}, {"C": {d: {}}})
        result = self.inspect(now=BEFORE)
        self.assertIn("reference_weather_insufficient", result["issues"])
        self.assertEqual(result["model_coverage"], "unverified")
        self.weather.side_effect = None
        self.weather.return_value = {}, {}
        self.assertIn("forecast_weather_missing", self.inspect()["issues"])

    def test_candidate_is_visible_without_a_review_or_bundle(self):
        self.actuals.return_value = ({**SOURCE, "received_dates": []}, None, None)
        result = self.inspect("status")
        self.assertEqual(result["candidate_id"], CANDIDATE)
        self.assertIsNone(result["review_date"])
        self.assertIsNone(result["archive"])
        for key, row in products(result).items():
            self.assertIn("archive_missing", row["reasons"])
            if key in ("arrival", "anomalies", "review"):
                self.assertEqual(row["status"], "blocked")
                self.assertIn("review_date_unavailable", row["reasons"])
            else:
                self.assertEqual(row["status"], "incomplete")
        self.assertFalse((self.root / ".local").exists())

    def test_complete_plan_never_issues_verification_or_checks_an_archive(self):
        with patch.object(daily_archive, "latest", side_effect=AssertionError("archive")):
            result = self.inspect()
        self.assertEqual(result["status"], "ready")
        self.assertEqual({p["status"] for p in result["products"]}, {"ready"})
        self.assertEqual(result["as_of"], CUTOFF.isoformat())
        self.assertEqual(result["review_date"], str(REVIEW))
        self.assertEqual(result["review_algorithm_id"], ALGORITHM)
        self.assertIsNone(result["expected_arrival_date"])
        self.assertFalse(self.roster.call_args.kwargs["persist"])
        self.assertIn("default_transaction_read_only=on", conninfo_to_dict(self.snapshot.call_args.args[0])["options"])

    def test_cli_accepts_complete_inspection_with_or_without_archive_verification(self):
        directory = self.root / f"{DAY}-{'a' * 16}-{'b' * 16}"
        checked = dict(status="verified", checks=dict.fromkeys(daily_archive.PRODUCTS, {}))
        with (patch.object(daily_archive, "latest", return_value=directory),
              patch.object(daily_archive, "read", return_value=ARCHIVE),
              patch.object(readiness.daily_verify, "recheck", return_value=checked) as recheck):
            for action, status in (("plan", "ready"), ("status", "verified")):
                with self.subTest(action=action), redirect_stdout(StringIO()) as output:
                    code = cli.main(["daily", action, "--market", "hainan", "--portfolio", "H",
                                     "--delivery-date", str(DAY), "--review-date", str(REVIEW),
                                     "--revision", "123"], now=NOW)
                    report = json.loads(output.getvalue())
                    self.assertEqual((code, report["status"]), (0, status))
                    day = report["days"][0]
                    self.assertEqual((day["candidate_id"], day["review_algorithm_id"]), (CANDIDATE, ALGORITHM))
                    self.assertEqual(day["coverage"]["complete_users"], 1)
                    self.assertEqual(day["period_id"], PERIOD if action == "status" else None)
                    self.assertNotIn("private-row", output.getvalue())
            recheck.assert_called_once()

    def test_unavailable_settings_disabled_portfolio_and_db_never_erase_the_day(self):
        for cause in (FileNotFoundError("private-row"), ValueError("private-row")):
            self.settings.side_effect = cause
            result = self.inspect("status")
            self.assertEqual(result["issues"], ["schedule_unavailable"])
            self.assertIsNone(result["cutoff"])
            self.assertIsNone(result["portfolio"])
        self.settings.side_effect = None
        self.assertEqual(self.inspect(portfolio="private-row")["issues"], ["portfolio_disabled"])
        self.connect.assert_not_called()
        self.snapshot.side_effect = psycopg.OperationalError("private-row")
        result = self.inspect("status")
        self.assertEqual({p["status"] for p in result["products"]}, {"blocked"})
        self.assertIn("database_unavailable", result["issues"])
        self.assertEqual(result["cutoff"], CUTOFF.isoformat())

    def test_reverification_distinguishes_blocked_inputs_from_partial_and_incomplete_archives(self):
        self.span.side_effect = daily.rosters.NoRosterBaseline("private-row")
        checks = dict.fromkeys(daily_archive.PRODUCTS, {})
        checks["arrival.json"] = {"trial": True}
        directory = self.root / f"{DAY}-{'a' * 16}-{'b' * 16}"
        with (patch.object(daily_archive, "latest", return_value=directory) as latest,
              patch.object(daily_archive, "read", return_value=ARCHIVE),
              patch.object(readiness.daily_verify, "recheck", return_value=dict(status="gaps", checks=checks)) as recheck):
            result = self.inspect("status")
            self.assertEqual((result["status"], result["verification"], result["readiness"]),
                             ("gaps", "gaps", "blocked"))
            self.assertEqual(products(result)["arrival"]["verification"], "gaps")
            target = latest.call_args.args[1]
            self.assertEqual((target["settlement_revision"], target["candidate_id"], target["review_algorithm_id"]),
                             (123, CANDIDATE, ALGORITHM))
            self.assertNotIn("source_root", recheck.call_args.kwargs)
            del checks["multi_day.json"]
            recheck.return_value = dict(status="incomplete", unavailable=["multi_day.json"], checks=checks)
            result = self.inspect("status")
            self.assertEqual((result["status"], products(result)["multi_day"]["verification"]),
                             ("incomplete", "incomplete"))
            recheck.side_effect = daily.DeliveryError("private-row")
            result = self.inspect("status")
            self.assertEqual({row["status"] for row in result["products"]}, {"failed"})
            self.assertEqual(result["verification"], "failed")

    def test_explicit_adoption_never_falls_back_to_a_candidate_or_primary(self):
        chosen = "AD_" + "a" * 32
        with patch.object(daily.daily_forecasts.decisions, "read_adoption", side_effect=ValueError("private-row")):
            result = self.inspect(review_adoption=chosen)
        self.primary.assert_not_called()
        self.assertIsNone(result["review_adoption_id"])
        self.assertIsNone(result["review_algorithm_id"])
        self.assertIn("review_version_unavailable", products(result)["review"]["reasons"])

    def test_conflict_and_late_roster_receipt_are_date_specific(self):
        self.span.return_value.update({
            DAY + timedelta(days=1): {**ROSTER, "conflicts": {"private-row": "private-row"}},
            DAY + timedelta(days=2): {**ROSTER, "sources": [{"batch_id": "late"}]},
            DAY + timedelta(days=3): ROSTER,
        })
        items = products(self.inspect())
        self.assertEqual(items["day_ahead"]["status"], "ready")
        self.assertEqual(items["multi_day"]["blocking_dates"], ["2026-12-29", "2026-12-30"])
        self.assertEqual(items["multi_day"]["reasons"], ["roster_conflict", "roster_receipt_unverified"])

    def test_later_expected_arrival_is_separate_from_a_verified_earlier_review(self):
        expected = REVIEW + timedelta(days=1)
        self.conn.execute.return_value.fetchone.return_value = {"received": False, "candidate_id": CANDIDATE}
        directory = self.root / f"{DAY}-{'a' * 16}-{'b' * 16}"
        checked = dict(status="verified", checks=dict.fromkeys(daily_archive.PRODUCTS, {}))
        with (patch.object(daily_archive, "latest", return_value=directory) as latest,
              patch.object(daily_archive, "read", return_value=ARCHIVE),
              patch.object(readiness.daily_verify, "recheck", return_value=checked)):
            result = self.inspect("status", review_date=REVIEW, revision=123, expected_arrival_date=expected)
            target = latest.call_args.args[1]
            self.assertEqual(target["review_date"], str(REVIEW))
            self.assertNotIn("expected_arrival_date", target)
            self.assertEqual(result["coverage"]["complete_users"], 1)
            self.assertEqual((result["status"], result["verification"]), ("blocked", "verified"))
            self.assertEqual(result["expected_arrival_status"], "missing")
            self.assertEqual(products(result)["arrival"]["blocking_dates"], [str(expected)])
            self.assertEqual(products(result)["review"]["status"], "verified")
            self.conn.execute.return_value.fetchone.return_value["received"] = True
            result = self.inspect("status", review_date=REVIEW, revision=123, expected_arrival_date=expected)
            self.assertEqual(result["expected_arrival_status"], "received")
            self.assertEqual(result["status"], "verified")
            self.assertEqual(target, latest.call_args.args[1])

    def test_missing_revision_keeps_requested_arrival_unverified(self):
        self.actuals.side_effect = ValueError("private-row")
        result = self.inspect(revision=101, expected_arrival_date=REVIEW)
        self.assertEqual(result["expected_arrival_status"], "unverified")
        self.assertEqual(products(result)["arrival"]["blocking_dates"], [str(REVIEW)])
        self.assertIn("expected_arrival_unverified", result["issues"])
        self.assertIsNone(result["settlement_revision"])

    def test_duplicate_new_year_baselines_do_not_block_december(self):
        def baseline(name, start):
            record = dict(relation_id="r", version=1, valid_from=str(start), valid_to=None, cancelled=False,
                          user_code="private-row", scope=daily.store.METER_SCOPE, source_row=1)
            return dict(batch_id=name, kind="baseline", baseline_id=name, baseline_date=start,
                        normalized_source_sha256="a" * 64, document=dict(known_at="2026-11-01T00:00:00Z",
                        known_at_evidence="fixture", evidence="fixture", records=[record]))

        batches = [baseline("baseline", date(2026, 1, 1)), baseline("future1", date(2027, 1, 1)),
                   baseline("future2", date(2027, 1, 1))]
        self.span.side_effect = RESOLVE_SPAN
        with patch.object(daily.rosters, "_known_batches", return_value=batches):
            start = daily.rosters.resolve(self.conn, "hainan", "H", DAY, CUTOFF, persist=False)
            self.candidate.return_value["roster_version"] = start["roster_version"]
            items = products(self.inspect())
        self.assertEqual([items[k]["status"] for k in ("day_ahead", "forecast")], ["ready", "ready"])
        self.assertEqual(items["multi_day"]["blocking_dates"], ["2027-01-01", "2027-01-02", "2027-01-03"])
        self.assertEqual(items["multi_day"]["reasons"], ["roster_conflict"])

    def test_inconsistent_frozen_origin_cannot_approve_or_change_the_selected_candidate(self):
        later = (CUTOFF + timedelta(seconds=1)).isoformat()
        for delta in ({"settlement_revision": 124}, {"input": {"revision": 124}},
                      {"input": {"snapshot_id": "another"}}, {"input": {"available_at": later}},
                      {"input": {"meter_scope": "other"}}, {"input": {"unit": "kWh"}},
                      {"input": {"interval_semantics": "HOUR_ENDING"}},
                      {"reference_source": {"origin": {"roster_version": "R2"}}},
                      {"reference_source": {"origin": {"day": str(REVIEW)}}},
                      {"reference_source": {"origin": {"cutoff": later}}},
                      {"reference_source": {"origin": {"input_revision": 124}}},
                      {"reference_source": {"origin": {"snapshot_id": "another"}}}):
            with self.subTest(delta=delta), patch.dict(self.candidate.return_value, delta):
                result = self.inspect()
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(result["candidate_id"], CANDIDATE)
                self.assertEqual([k for k, item in products(result).items() if item["status"] == "blocked"],
                                 ["day_ahead", "forecast"])
                with patch.object(daily_archive, "latest", return_value=None) as latest:
                    self.inspect("status")
                self.assertEqual(latest.call_args.args[1]["candidate_id"], CANDIDATE)
        self.candidate.return_value["input"] = {"snapshot_id": "S123", "revision": 123,
                                               "available_at": CUTOFF.isoformat()}
        self.assertEqual(self.inspect()["status"], "ready")

    def test_candidate_membership_must_match_the_delivery_roster_at_cutoff(self):
        users = [dict(user_code="private-row", meter_scope=daily.store.METER_SCOPE)]
        self.candidate.return_value.update(users=users, coverage={"members": 1})
        self.assertEqual(self.inspect()["status"], "ready")
        members = ["private-row", "added"]
        amended = dict(ROSTER, roster_version="R2", members=members, scopes=dict.fromkeys(members, daily.store.METER_SCOPE))
        for roster in (amended, dict(ROSTER, roster_version="R2"), dict(amended, roster_version="R1")):
            self.span.return_value = {DAY: roster}
            result = self.inspect()
            self.assertEqual(result["candidate_id"], CANDIDATE)
            self.assertEqual([p["product"] for p in result["products"] if p["status"] != "ready"],
                             ["day_ahead", "forecast"])
            self.assertEqual(result["issues"], ["candidate_inputs_mismatch"])

    def test_unavailable_roster_never_hides_an_independently_known_candidate_conflict(self):
        late = (CUTOFF + timedelta(seconds=1)).isoformat()
        for issue, roster, error in (
                ("roster_receipt_unverified", dict(ROSTER, sources=[dict(batch_id="late")]), None),
                ("roster_missing", dict(ROSTER, members=[]), None),
                ("roster_unavailable", ROSTER, psycopg.errors.UndefinedTable("private-row"))):
            self.span.return_value = {DAY: roster}
            self.span.side_effect = error
            with self.subTest(issue=issue):
                self.assertEqual(self.inspect()["issues"], [issue])
            for delta in ({"settlement_revision": 122}, {"input": {"snapshot_id": "S122"}},
                          {"input": {"unit": "kWh"}}, {"input": {"available_at": late}},
                          {"reference_source": {"origin": {"cutoff": late}}}):
                with self.subTest(issue=issue, delta=delta), patch.dict(self.candidate.return_value, delta):
                    row = self.inspect()
                    self.assertEqual((row["forecast_revision"], row["candidate_id"]), (123, CANDIDATE))
                    self.assertCountEqual(row["issues"], [issue, "candidate_inputs_mismatch"])
                    self.assertNotIn("candidate_inputs_mismatch", products(row)["multi_day"]["reasons"])

    def test_missing_settlement_still_checks_roster_and_the_candidates_own_frozen_evidence(self):
        self.imported.side_effect = lambda conn, stamp, revision=None: SOURCE if stamp > CUTOFF else None
        self.candidate.return_value.update(settlement_revision=122, input=dict(snapshot_id="S122"))
        self.assertEqual(self.inspect()["issues"], ["forecast_settlement_missing"])
        for delta in ({"roster_version": "R2"}, {"users": []}, {"input": {"revision": 121}},
                      {"reference_source": {"origin": {"snapshot_id": "S121"}}},
                      {"input": {"semantics_available_at": NOW.isoformat()}}):
            with self.subTest(delta=delta), patch.dict(self.candidate.return_value, delta):
                self.assertCountEqual(self.inspect()["issues"],
                                      ["forecast_settlement_missing", "candidate_inputs_mismatch"])

    def test_auxiliary_input_failures_do_not_erase_settlement_or_roster_evidence(self):
        for reader, error in ((self.batches, psycopg.errors.UndefinedTable), (self.history, ValueError),
                              (self.weather, OSError)):
            initial = reader.side_effect
            reader.side_effect = error("private-row")
            with self.subTest(source=reader):
                self.assertEqual(self.inspect()["issues"], ["forecast_inputs_unavailable"])
                for delta in ({"roster_version": "R2"}, {"input": {"snapshot_id": "S122"}}):
                    with patch.dict(self.candidate.return_value, delta):
                        self.assertCountEqual(self.inspect()["issues"],
                                              ["forecast_inputs_unavailable", "candidate_inputs_mismatch"])
            reader.side_effect = initial

    def test_ledger_check_distinguishes_unavailable_selection_from_an_empty_selection(self):
        prior = CUTOFF.date() - timedelta(days=1)
        unknown = "forecast_inputs_unavailable"
        late = "roster_receipt_unverified"
        mismatch = "candidate_inputs_mismatch"
        self.span.return_value = {DAY: dict(ROSTER, sources=[])}
        origin = dict(user_hourly_batches={str(prior): 17})
        self.candidate.return_value.update(reference_source={"origin": origin})
        ledger = Mock()
        ledger.fetchall.return_value = [dict(day=prior, batch_id=17, fetched_at=CUTOFF, summary_time=CUTOFF)]
        self.conn.execute.side_effect = lambda sql, params: (
            ledger if "upstream_data.sync_batches" in sql else self.conn.execute.return_value)
        self.batches.return_value = {str(prior): 17}
        self.assertEqual(self.inspect()["issues"], [late])
        for known in ({}, {str(prior): 18}):
            self.batches.return_value = known
            self.assertCountEqual(self.inspect()["issues"], [late, mismatch])
        self.batches.side_effect = psycopg.errors.UndefinedTable("private-row")
        self.assertCountEqual(self.inspect()["issues"], [late, unknown])
        ledger.fetchall.return_value = []
        self.assertCountEqual(self.inspect()["issues"], [late, unknown, mismatch])
        ledger.fetchall.side_effect = psycopg.errors.UndefinedTable("private-row")
        self.assertCountEqual(self.inspect()["issues"], [late, unknown])
        self.candidate.return_value.update(settlement_revision=122)
        self.assertCountEqual(self.inspect()["issues"], [late, unknown, mismatch])

    def test_candidate_ledger_must_be_visible_at_cutoff_for_a_completed_local_day(self):
        prior = str(CUTOFF.date() - timedelta(days=1))
        self.batches.return_value = {prior: 17}
        origin = dict(cutoff="2026-12-27T02:00:00Z", day=str(DAY), roster_version="R1",
                      user_hourly_batches={prior: 17})
        self.candidate.return_value.update(reference_source={"origin": origin})
        ledger = Mock()
        receipt = dict(day=date.fromisoformat(prior), batch_id=17, fetched_at=CUTOFF, summary_time=CUTOFF)
        ledger.fetchall.return_value = [receipt]
        self.conn.execute.side_effect = lambda sql, params: (
            ledger if "upstream_data.sync_batches" in sql else self.conn.execute.return_value)
        self.assertEqual(self.inspect()["status"], "ready")
        self.batches.assert_called_once()
        for rows in ([], [dict(receipt, summary_time=CUTOFF + timedelta(seconds=1))]):
            with self.subTest(rows=rows):
                ledger.fetchall.return_value = rows
                result = self.inspect()
                self.assertEqual(result["candidate_id"], CANDIDATE)
                self.assertEqual([p["product"] for p in result["products"] if p["status"] != "ready"],
                                 ["day_ahead", "forecast"])
                self.assertEqual(result["issues"], ["candidate_inputs_mismatch"])
        ledger.fetchall.return_value = [receipt]
        for pinned, visible in (({prior: 17}, {}), ({prior: 17}, {prior: 18}), ({str(CUTOFF.date()): 17}, {})):
            origin["user_hourly_batches"] = pinned
            self.batches.return_value = visible
            result = self.inspect()
            self.assertEqual(result["candidate_id"], CANDIDATE)
            self.assertEqual([p["product"] for p in result["products"] if p["status"] != "ready"],
                             ["day_ahead", "forecast"])
            self.assertEqual(result["issues"], ["candidate_inputs_mismatch"])

    def test_review_requires_matching_roster_membership_and_independent_score(self):
        batch, _, score = self.frozen.return_value
        early = "2026-12-22T00:00:00Z"
        for record, delta in ((batch["origin"], {"roster_version": "R2"}), (batch, {"members": 2}),
                              (batch, {"curves": {"workbench": {"other": []}}}),
                              (batch, {"missing": {"private-row": "gap"}}),
                              (score, {"snapshot_id": "S999"}), (score, {"kind": "latest"}),
                              (score, {"as_of": early}), (score, {"checked_at": early})):
            with self.subTest(delta=delta), patch.dict(record, delta):
                result = self.inspect()
                self.assertEqual([p["product"] for p in result["products"] if p["status"] != "ready"], ["review"])
                self.assertEqual(result["coverage"]["complete_users"], 1)
                self.assertEqual(result["issues"], ["review_version_unavailable"])

    def test_report_or_primary_checked_after_inspection_cannot_be_used(self):
        row = dict(self.primary.return_value, day=str(REVIEW), kind="daily", primary=True)
        report = dict(rows=[row])
        later = (NOW + timedelta(seconds=1)).isoformat()
        self.primary.side_effect = PRIMARY
        with patch.object(readiness.forward_reports, "published", return_value=report):
            self.assertEqual(self.inspect()["status"], "ready")
            for record in (row, report):
                with patch.dict(record, checked_at=later):
                    self.assertEqual(PRIMARY("H", REVIEW), row)
                    result = self.inspect()
                    self.assertEqual([p["product"] for p in result["products"] if p["status"] != "ready"], ["review"])
                    self.assertEqual(result["issues"], ["review_source_unavailable"])
                    self.assertIsNone(result["review_algorithm_id"])

    def test_checked_at_limits_explicit_versions_including_post_delivery_trials(self):
        newer = (NOW + timedelta(seconds=1)).isoformat()
        prior = dict(self.candidate.return_value, delivery_date=str(REVIEW), candidate_id="FC_" + "e" * 64,
                     cutoff="2026-12-20T02:00:00Z", generated_at="2026-12-20T02:05:00Z")
        for mode, prefix in (("trial", "TR_"), ("official", "AD_")):
            identifier = prefix + "b" * 32
            frozen = dict(prior, mode=mode, adoption_id=identifier, confirmed_at=newer)
            with patch.object(daily.daily_forecasts.decisions, "read_adoption", return_value=frozen):
                self.assertIsNone(self.inspect(review_adoption=identifier)["review_adoption_id"])
                frozen["confirmed_at"] = NOW.isoformat() if mode == "trial" else prior["generated_at"]
                self.assertEqual(self.inspect(review_adoption=identifier)["review_adoption_id"], identifier)
        prior["generated_at"] = newer
        self.candidate.side_effect = lambda _, name: prior if name == prior["candidate_id"] else self.candidate.return_value
        self.assertIsNone(self.inspect(review_candidate=prior["candidate_id"])["review_candidate_id"])
        prior["generated_at"] = NOW.isoformat()
        self.assertEqual(self.inspect(review_candidate=prior["candidate_id"])["review_candidate_id"], prior["candidate_id"])
        self.primary.assert_not_called()

    def test_reused_candidate_cannot_predate_its_scheduled_generation_receipt(self):
        self.candidate.return_value["generated_at"] = CUTOFF.isoformat()

        def select(query, params):
            if "forecast.generations" not in query:
                return self.conn.execute.return_value
            self.assertIn("created_at", query)
            self.assertEqual(params[-1], NOW)
            absent = Mock()
            absent.fetchone.return_value = None
            return absent

        self.conn.execute.side_effect = select
        result = self.inspect()
        self.assertIsNone(result["candidate_id"])
        self.assertIn("candidate_missing", result["issues"])
        self.candidate.assert_not_called()

    def test_future_score_or_batch_cannot_be_the_review_source(self):
        later = (NOW + timedelta(seconds=1)).isoformat()
        batch, _, score = self.frozen.return_value
        for record, stamp in ((batch, "frozen_at"), (score, "checked_at"), (score, "as_of")):
            with patch.dict(record, {stamp: later}):
                result = self.inspect()
                self.assertIsNone(result["review_algorithm_id"])
                self.assertEqual(products(result)["review"]["status"], "blocked")

    def test_pinned_review_ledger_uses_one_query_and_the_original_local_cutoff(self):
        origin = self.frozen.return_value[0]["origin"]
        cutoff = datetime.fromisoformat(origin["cutoff"])
        first, last = date(2026, 12, 18), date(2026, 12, 19)
        origin["user_hourly_batches"] = {str(first): 16, str(last): 17}
        receipts = [dict(day=first, batch_id=16, fetched_at=cutoff, summary_time=cutoff),
                    dict(day=last, batch_id=17, fetched_at=cutoff, summary_time=cutoff)]
        ledger = Mock()
        self.conn.execute.side_effect = lambda sql, params: (
            ledger if "upstream_data.sync_batches" in sql else self.conn.execute.return_value)
        ledger.fetchall.return_value = receipts
        self.assertEqual(self.inspect()["status"], "ready")
        ledger.fetchall.assert_called_once()
        self.batches.assert_called_once()  # Day-ahead only. A review must never reselect a batch.
        later = cutoff + timedelta(seconds=1)
        for row in (None, {"batch_id": 18}, {"day": first}, {"fetched_at": later},
                    {"summary_time": later}, {"summary_time": None}):
            with self.subTest(row=row):
                ledger.fetchall.return_value = receipts[:1] if row is None else [receipts[0], dict(receipts[1], **row)]
                self.assert_only_review_blocked(self.inspect())
        origin["user_hourly_batches"] = {str(cutoff.date()): 17}
        ledger.fetchall.return_value = [dict(receipts[1], day=cutoff.date())]
        self.assert_only_review_blocked(self.inspect())

    def assert_only_review_blocked(self, result):
        self.assertEqual([p["product"] for p in result["products"] if p["status"] != "ready"], ["review"])
        self.assertEqual(result["issues"], ["review_version_unavailable"])
        self.assertEqual(result["coverage"]["complete_users"], 1)
        self.assertEqual(result["candidate_id"], CANDIDATE)

    def test_explicit_review_follows_original_candidate_and_does_not_reinterpret_the_trial(self):
        cutoff = datetime.fromisoformat(self.primary.return_value["cutoff"])
        generated = cutoff + timedelta(minutes=1)
        cid, aid = "FC_" + "e" * 64, "TR_" + "b" * 32
        ledger_day = date(2026, 12, 19)
        origin = dict(day=str(REVIEW), cutoff=cutoff.isoformat(), roster_version="R1", input_revision=120,
                      snapshot_id="S120", user_hourly_batches={str(ledger_day): 17})
        model = dict(self.candidate.return_value, candidate_id=cid, delivery_date=str(REVIEW), cutoff=cutoff.isoformat(),
                     generated_at=generated.isoformat(), reference_source={"origin": origin}, settlement_revision=120,
                     input=dict(snapshot_id="S120", available_at=cutoff.isoformat()))
        self.candidate.side_effect = lambda _, name: model if name == cid else self.candidate.return_value
        trial = dict(model, adoption_id=aid, mode="trial", confirmed_at=NOW.isoformat())
        self.hook(daily.daily_forecasts.decisions, "read_adoption", trial)
        adoption = dict(snapshot=trial, candidate_id=cid, mode="trial")
        record = dict(payload=model, generated_at=generated)
        receipt = dict(day=ledger_day, batch_id=17, fetched_at=cutoff, summary_time=cutoff)
        ledger = Mock()

        def query(sql, params):
            if "upstream_data.sync_batches" in sql:
                return ledger
            if "forecast.adoptions" in sql:
                return Mock(**{"fetchone.return_value": adoption})
            if "forecast.candidates" in sql:
                return Mock(**{"fetchone.return_value": record})
            return self.conn.execute.return_value

        self.conn.execute.side_effect = query
        for selection in (dict(review_candidate=cid), dict(review_adoption=aid)):
            with self.subTest(selection=next(iter(selection))):
                ledger.fetchall.return_value = [receipt]
                self.assertEqual(self.inspect(**selection)["status"], "ready")
                for rows in ([], [dict(receipt, fetched_at=cutoff + timedelta(seconds=1))]):
                    ledger.fetchall.return_value = rows
                    self.assert_only_review_blocked(self.inspect(**selection))
        ledger.fetchall.return_value = [receipt]
        for delta in (dict(portfolio="other"), dict(cutoff=NOW.isoformat()), dict(roster_version="R2"),
                      dict(input={"snapshot_id": "other"})):
            with self.subTest(delta=delta), patch.dict(record, payload=dict(model, **delta)):
                self.assert_only_review_blocked(self.inspect(review_adoption=aid))
        with patch.dict(adoption, candidate_id=CANDIDATE):
            self.assert_only_review_blocked(self.inspect(review_adoption=aid))
        self.primary.assert_not_called()

    def test_missing_archive_is_incomplete_even_if_all_inputs_are_blocked(self):
        self.imported.return_value = None
        self.actuals.side_effect = ValueError("private-row")
        day = self.inspect("status")
        self.assertEqual((day["status"], day["readiness"], day["verification"]),
                         ("incomplete", "blocked", "unverified"))
        self.assertTrue(all("archive_missing" in p["reasons"] for p in day["products"]))
        with patch.object(Path, "glob", return_value=[self.root / f"{DAY}-unknown"]):
            unresolved = self.inspect("status")
        self.assertEqual(unresolved["status"], "blocked")
        self.assertIn("archive_target_unresolved", unresolved["issues"])
        self.assertNotIn("archive_missing", unresolved["issues"])

    def test_newer_archive_cannot_verify_a_past_check_and_failed_rechecks_are_explicit(self):
        directory = self.root / f"{DAY}-{'a' * 16}-{'b' * 16}"
        manifest = {**ARCHIVE, "created_at": (NOW + timedelta(seconds=1)).isoformat()}
        checked = dict(status="verified", checks=dict.fromkeys(daily_archive.PRODUCTS, {}))
        with (patch.object(daily_archive, "latest", return_value=directory),
              patch.object(daily_archive, "read", return_value=manifest),
              patch.object(readiness.daily_verify, "recheck", return_value=checked) as recheck):
            day = self.inspect("status")
            self.assertIsNone(day["archive"])
            self.assertEqual(day["verification"], "unverified")
            self.assertIn("archive_after_check", day["issues"])
            manifest.update(ARCHIVE)
            recheck.return_value = {"status": "failed"}
            day = self.inspect("status")
            self.assertEqual(day["verification"], "failed")
            self.assertEqual({p["verification"] for p in day["products"]}, {"failed"})
