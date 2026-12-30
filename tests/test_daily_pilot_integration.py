"""Generate an isolated week, publish immutable bundles, and retry through the CLI."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import csv
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from io import StringIO
import json
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch

from openpyxl import load_workbook
import psycopg
from psycopg.conninfo import conninfo_to_dict

from src import cli, daily, daily_archive, daily_readiness, daily_receipt
from src.forecast import algorithm_reports, schedule, similar
from src.local_db import read_snapshot
from src.markets import LOCAL
from src.markets.hainan import store, sync
from src.migrations import ensure
from src.modeling import forward_scores
from src.modeling.forward_archive import Scope
from src.portfolio import rosters
from tests.daily_fixture import DailyArchiveFixture


WEEK = [date(2026, 12, day) for day in range(19, 26)]
REVIEW = date(2026, 12, 15)
CURVE = ["1", "2"] + ["1"] * 22
PRIVATE = "synthetic-user-must-not-leak"
READS = ((daily_readiness, "_weather"), (daily_readiness, "_forecast_history"),
         (daily_archive, "latest"), (schedule, "load_settings"))


def interrupt_read(module, name, *, once, serialization=False):
    original = getattr(module, name)
    interrupted = False

    def read(*args, **kwargs):
        nonlocal interrupted
        if once and interrupted:
            return original(*args, **kwargs)
        interrupted = True
        if name == "_forecast_history" or serialization:
            # Make PostgreSQL abort the read transaction with a real serialization failure.
            args[0].execute("DO $$ BEGIN RAISE SQLSTATE '40001'; END $$")
            raise AssertionError("expected a serialization failure from PostgreSQL")
        raise TimeoutError(PRIVATE)

    return patch.object(module, name, side_effect=read)


def select(conn, market, portfolio, day, cutoff, roster, method, *, max_gap_days=None):
    """Fix the one user's model output. Distinguishable hours expose equal-energy swaps."""
    source = store.imported_source(conn, cutoff)
    refs = ["2026-12-01"]
    user = dict(user_code="A", meter_scope=store.METER_SCOPE, gap=None, reference_dates=refs,
                values=CURVE.copy(), rejected_dates=[])
    origin = dict(day=str(day), cutoff=cutoff.isoformat(), snapshot_id=source["snapshot_id"],
                  input_revision=source["revision"], roster_version=roster["roster_version"])
    plan = dict(load_through=refs[0], zeroed=0, month_absent=[], segments=[dict(classes={}, fallback=1)])
    return source, {}, [user], dict(reference_window_dates=refs, day_type="工作日", similar_days=plan,
                                    reference_source=dict(origin=origin))


class PilotArguments(TestCase):
    def test_latest_only_accepts_run_without_an_explicit_delivery_date(self):
        now = datetime.combine(WEEK[-2], time(13), LOCAL)
        for action, extra in (("run", ["--delivery-date", str(WEEK[-1])]), ("status", []), ("plan", [])):
            argv = ["daily", action, "--market", "hainan", "--latest", *extra]
            with self.subTest(action=action), patch.object(cli, "_daily") as run, redirect_stdout(StringIO()) as out:
                self.assertEqual(cli.main(argv, now=now), 64)
                self.assertEqual(json.loads(out.getvalue())["errors"], ["invalid_latest_options"])
                run.assert_not_called()

    def test_non_hainan_market_and_test_database_names_fail_before_connecting(self):
        # Run with the real CLI name validation, outside the UUID-only fixture.
        for market, database in (("guangdong", "gridline_daily_pilot_20261227_1010"),
                                 ("hainan", "test_hn_sync_" + "a" * 32)):
            argv = ["daily", "pilot", "--market", market, "--pilot-db", database, "--delivery-date", str(WEEK[0])]
            with patch.object(daily_readiness, "connection") as connection, redirect_stdout(StringIO()) as out:
                self.assertEqual(cli.main(argv), 64)
            self.assertEqual(json.loads(out.getvalue())["status"], "invalid_arguments")
            connection.assert_not_called()


class DailyPilotIntegration(DailyArchiveFixture):
    def setUp(self):
        super().setUp()
        self.output = self.local / "daily-pilot/deliveries"
        path = self.workspace / "roster.json"
        roster = json.loads(path.read_text())
        roster.update(batch_id="B", baseline_date="2026-12-01")
        roster["records"][0]["valid_to"] = "2027-01-01"
        path.write_text(json.dumps(roster))
        rosters.import_roster(self.dsn, path)
        with psycopg.connect(self.dsn) as conn:
            self.database = conn.info.dbname
            self.assertRegex(self.database, r"^test_hn_sync_[0-9a-f]{32}$")
            ensure(conn, "upstream_data.sync_batches")
            # Seed only the original input as visible before the seven forecast cutoffs.
            conn.execute("UPDATE portfolio.roster_batches SET imported_at=known_at")
            conn.execute("UPDATE hn_settlement.archive_files SET imported_at=available_at WHERE revision=1")

        connect = psycopg.connect

        outside = []
        self.addCleanup(self.assertEqual, outside, [])

        def isolated(dsn, **kwargs):
            if conninfo_to_dict(dsn).get("dbname") != self.database or "dbname" in kwargs:
                outside.append("unexpected connection")
                self.fail("pilot attempted a connection outside its disposable database")
            return connect(dsn, **kwargs)

        self.enterContext(patch.object(psycopg, "connect", isolated))
        self.enterContext(patch.object(daily_readiness, "local_connection", return_value=self.dsn))
        # Allow exactly this test's UUID in place of the operator-only database name.
        for module in (cli, daily_archive):
            self.enterContext(patch.object(module, "valid_pilot_db", lambda name: name == self.database))
        self.enterContext(patch.object(algorithm_reports, "ROOT", self.workspace))
        self.enterContext(patch.object(similar, "select", select))
        self.enterContext(patch.object(daily_readiness, "_weather", return_value=None))
        self.write_day(str(REVIEW), "A")
        # The workbook was discovered before the first cutoff. Its DB receipt can be later.
        with patch.object(sync, "datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 18, 9, tzinfo=LOCAL)
            sync.sync(self.root, self.dsn)

    def score(self, revision=2, *, partial=False):
        """Feed a synthetic frozen curve to real forward scoring and report selection."""
        scope = Scope("hainan", self.portfolio)
        home = self.local / "forecast-validation"
        cutoff = datetime(2026, 12, 14, 10, tzinfo=LOCAL)
        with read_snapshot(self.dsn, "hn_settlement") as conn:
            roster = rosters.resolve(conn, "hainan", self.portfolio, REVIEW, cutoff, persist=False)
            origin = dict(day=str(REVIEW), cutoff=cutoff.isoformat(), input_revision=1,
                          roster_version=roster["roster_version"])
            batch = dict(market="hainan", portfolio=self.portfolio, kind="daily", origin=origin,
                         frozen_at=cutoff.isoformat(), members=len(roster["members"]), missing={}, baseline="workbench",
                         source=store._snapshot(conn, 1, cutoff=cutoff), load_through="2026-12-01",
                         curves={"workbench": dict.fromkeys(roster["members"], CURVE)}, methods={"workbench": "fixture"})
            frozen = scope.batch(home, REVIEW, "1000") / "forecast.json.gz"
            if not frozen.exists():
                forward_scores.save(frozen, batch)
            report = forward_scores.collect(home, conn, "hainan", self.portfolio, datetime.now(LOCAL), str(REVIEW), [])
        self.assertEqual((report["scored"], report["partial"]), (0, 1) if partial else (1, 0))
        self.assertEqual(report["rows"][0]["revision"], revision)
        scope.report(home).write_text(json.dumps(report))
        return report["rows"][0]["algorithm_ids"]["workbench"]

    def candidate(self, day):
        now = schedule.delivery_cutoff(day, self.settings)
        result = schedule.run_due(self.dsn, self.settings, now=now)
        self.assertEqual(result["status"], "completed")
        return result["results"][0]["candidate_id"]

    def argv(self, day, *extra):
        return ["daily", "pilot", "--market", "hainan", "--portfolio", self.portfolio, "--pilot-db", self.database,
                "--delivery-date", str(day), *extra]

    def invoke(self, day, code, *extra):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            actual = cli.main(self.argv(day, *extra))
        self.assertFalse(err.getvalue())
        self.assertFalse(any(value in out.getvalue() for value in (PRIVATE, "user_code", str(self.workspace))))
        report = json.loads(out.getvalue())
        self.assertEqual(actual, code, report["errors"])
        self.assertEqual((report["command"], report["pilot_db"]), ("daily pilot", self.database))
        self.assertFalse((self.local / "daily").exists())
        for row, execution in zip(report["days"], report["executions"], strict=True):
            self.assertEqual(row["delivery_date"], execution["delivery_date"])
            stamps = [report["started_at"]]
            for attempt in execution["attempts"]:
                stamps += [attempt["started_at"], attempt["finished_at"]]
            times = [datetime.fromisoformat(s) for s in [*stamps, report["checked_at"]]]
            self.assertEqual(times, sorted(times))
            self.assertEqual((row["delivery"], row["adoption"]), ("unverified", "unverified"))
            self.assertCountEqual([item["product"] for item in row["products"]],
                                  ["arrival", "anomalies", "day_ahead", "multi_day", "forecast", "review"])
        return report

    def state(self):
        with psycopg.connect(self.dsn) as conn:
            exists = conn.execute("SELECT to_regclass('forecast.periods')").fetchone()[0]
            ids = {r[0] for r in conn.execute("SELECT period_id FROM forecast.periods")} if exists else set()
            if conn.execute("SELECT to_regclass('forecast.input_receipts')").fetchone()[0]:
                receipts = conn.execute("SELECT subject_id FROM forecast.input_receipts WHERE kind='period'")
                self.assertCountEqual([r[0] for r in receipts], ids)
            else:
                self.assertFalse(ids)
            if conn.execute("SELECT to_regclass('forecast.adoptions')").fetchone()[0]:
                self.assertEqual(conn.execute("SELECT count(*) FROM forecast.adoptions").fetchone()[0], 0)
            count = conn.execute("SELECT count(*) FROM forecast.generations").fetchone()[0]
        files = {p.relative_to(self.output): (sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
                 for p in self.output.glob("????-??-??-*/*") if p.is_file()}
        return ids, count, files

    def retail_slot(self, day, *, candidate=True):
        self.score()
        self.enterContext(patch.object(daily, "HAINAN_PORTFOLIO", self.portfolio))
        self.enterContext(patch.object(daily.primary, "local_business", return_value=True))
        self.enterContext(patch.object(daily, "_BUSINESS", self.database))
        return self.candidate(day) if candidate else None

    def _run_retail_cli(self, *, existing):
        from src import update_data

        day = WEEK[-1]
        candidate = self.retail_slot(day, candidate=existing)
        self.enterContext(patch.object(cli, "_RETAIL", self.portfolio))
        self.enterContext(patch.object(update_data, "ROOT", self.workspace))
        self.enterContext(patch.object(update_data, "local_connection", return_value=self.dsn))
        self.enterContext(patch.object(update_data.primary, "CONFIG", {"business_database": "gridline_business"}))
        self.enterContext(patch.object(update_data.cloud_sync, "pull", return_value={}))
        self.enterContext(patch.object(update_data, "_refresh", return_value="ok"))
        self.enterContext(patch.object(update_data, "require_synced", return_value={"ledger_days": 4}))
        self.output = daily.hainan_output()

        def invoke(action):
            with redirect_stdout(StringIO()) as out:
                code = cli.main(["daily", action, "--market", "hainan", "--delivery-date", str(day)],
                                now=schedule.delivery_cutoff(day, self.settings) if action == "run" else None)
            report = json.loads(out.getvalue())
            self.assertEqual((code, report["status"], report["pilot_db"]), (2, "gaps", None))
            self.assertNotIn(PRIVATE, out.getvalue())
            return report["days"][0]

        if not existing:
            self.assertEqual(self.state()[:2], (set(), 0))
        first = invoke("run")
        if not existing:
            self.assertIsNotNone(first["candidate_id"])
            candidate = self.candidate(day)  # an ordinary scheduled retry must return the CLI's candidate
        self.assertEqual((first["candidate_id"], first["delivery"], first["adoption"]),
                         (candidate, "unverified", "unverified"))
        self.assertEqual(first["period_end"], str(day + timedelta(days=6)))
        self.assertEqual(len(first["products"]), 6)
        self.assertTrue(all(p["verification"] in ("verified", "gaps") for p in first["products"]))
        state = self.state()
        self.assertEqual(state[:2], ({first["period_id"]}, 1))
        self.assertTrue(state[2])
        with patch.object(daily, "run", side_effect=AssertionError("must reuse archive")):
            self.assertEqual(invoke("status"), first)
            self.assertEqual(invoke("run"), first)
        self.assertEqual(self.state(), state)
        return first

    def test_local_run_reuses_all_six_products_without_regenerating_the_candidate(self):
        self._run_retail_cli(existing=True)

    def test_synced_local_run_creates_its_first_scheduled_candidate_and_all_six_products(self):
        self._run_retail_cli(existing=False)

    def test_eleven_oclock_change_freezes_both_forecasts_once_and_keeps_the_old_review_clock(self):
        day = WEEK[-1]
        cutoff = datetime.combine(day - timedelta(days=1), time(11), LOCAL)
        self.settings = schedule.set_cutoff(self.workspace, "11:00", now=cutoff - timedelta(hours=2))
        pending = schedule.run_due(self.dsn, self.settings, now=cutoff - timedelta(seconds=1))
        self.assertEqual(pending["status"], "idle")
        first = self._run_retail_cli(existing=False)
        target = json.loads((self.output / first["archive"] / "manifest.json").read_text())["target"]
        self.assertEqual((target["cutoff"], target["period_cutoff"]), (cutoff.isoformat(),) * 2)
        self.assertEqual(target["review_cutoff"], "2026-12-14T10:00:00+08:00")
        retry = schedule.run_due(self.dsn, self.settings, now=cutoff + timedelta(minutes=7))
        self.assertEqual(retry["results"][0]["candidate_id"], first["candidate_id"])
        self.assertEqual(self.state()[:2], ({first["period_id"]}, 1))

    def test_latest_run_pins_sync_time_and_reuses_a_separate_seven_day_archive(self):
        from src import update_data

        day = WEEK[-1]
        cutoff = schedule.delivery_cutoff(day, self.settings)
        checked = cutoff + timedelta(hours=3, seconds=19, microseconds=123456)
        proof = dict(ledger_days=4, checked_at=checked.astimezone(UTC).isoformat())
        # The synthetic business day predates the host clock. Keep the PostgreSQL
        # receipts, review score and archive publication on that same business day.
        now = checked + timedelta(seconds=1)
        clock = self.enterContext(patch(__name__ + ".datetime", wraps=datetime))
        clock.now.side_effect = lambda tz: now.astimezone(tz)
        for module in (daily, daily_archive, cli, update_data, schedule.candidates, daily.periods):
            self.enterContext(patch.object(module, "datetime", clock))
        with psycopg.connect(self.dsn) as conn:
            ensure(conn, "forecast.periods")
            for table, column in (("candidates", "generated_at"), ("generations", "created_at"),
                                  ("periods", "generated_at")):
                conn.execute(psycopg.sql.SQL("ALTER TABLE forecast.{} ALTER COLUMN {} SET DEFAULT {}").format(
                    psycopg.sql.Identifier(table), psycopg.sql.Identifier(column), now))
            # Revision 2 arrived after the scheduled cutoff but before the new proof.
            conn.execute("UPDATE hn_settlement.archive_files SET imported_at=%s WHERE revision=2",
                         (cutoff + timedelta(hours=1),))
        scheduled = self._run_retail_cli(existing=False)
        self.assertEqual(scheduled["forecast_revision"], 1)
        before = self.state()
        self.assertEqual(self.output, self.local / "daily")

        def invoke(expected_state, *, end=None):
            def synced(*args, **kwargs):
                update_data.cloud_sync.pull.assert_called_once_with()
                self.assertEqual(self.state(), expected_state)
                return proof

            update_data.cloud_sync.pull.reset_mock()
            update_data.require_synced.reset_mock()
            update_data.require_synced.side_effect = synced
            options = ["--period-end", str(end)] if end else []
            with redirect_stdout(StringIO()) as out:
                code = cli.main(["daily", "run", "--market", "hainan", "--latest", *options],
                                now=checked - timedelta(seconds=2))
            update_data.cloud_sync.pull.assert_called_once_with()
            update_data.require_synced.assert_called_once_with(self.dsn, through=end or day + timedelta(days=6))
            report = json.loads(out.getvalue())
            self.assertEqual((code, report["mode"], report["status"], report["pilot_db"]),
                             (2, "sync_and_forecast_latest", "gaps", None), report["errors"])
            self.assertEqual(report["sync"], dict(status="verified", **proof))
            return report["days"][0]

        latest = invoke(before)
        self.assertEqual((latest["forecast_basis"], latest["forecast_revision"], latest["verification"]),
                         ("latest_candidate", 2, "gaps"))
        self.assertEqual((latest["delivery_date"], latest["period_end"]), (str(day), str(day + timedelta(days=6))))
        self.assertEqual((latest["cutoff"], latest["as_of"]), (checked.isoformat(), checked.isoformat()))
        self.assertEqual(len(latest["products"]), 6)
        self.assertTrue(all(p["verification"] in ("verified", "gaps") for p in latest["products"]))
        for key in ("archive", "candidate_id", "period_id"):
            self.assertTrue(latest[key])
            self.assertNotEqual(latest[key], scheduled[key])
        folder = self.output / latest["archive"]
        target = daily_archive.validate(folder)["target"]
        for key in ("forecast_basis", "candidate_id", "period_id", "cutoff", "period_end"):
            self.assertEqual(target[key], latest[key])
        self.assertEqual((target["period_start"], target["period_cutoff"]), (str(day), checked.isoformat()))
        after = self.state()
        self.assertEqual(after[:2], ({scheduled["period_id"], latest["period_id"]}, 2))
        self.assertTrue(before[2].items() <= after[2].items())
        with (patch.object(schedule.candidates, "generate", side_effect=AssertionError("candidate already frozen")),
              patch.object(daily, "run", side_effect=AssertionError("archive already published"))):
            self.assertEqual(invoke(after), latest)
            self.assertEqual(daily.recheck_hainan(day), scheduled)
        self.assertEqual(self.state(), after)

        # A shorter, explicit rolling range must never become the default weekly
        # archive. Keep the same as-of daily candidate and verify both products.
        end = day + timedelta(days=2)
        short = invoke(after, end=end)
        self.assertEqual(short["period_end"], str(end))
        self.assertEqual(short["candidate_id"], latest["candidate_id"])
        self.assertNotEqual(short["period_id"], latest["period_id"])
        self.assertNotEqual(short["archive"], latest["archive"])
        short_folder = self.output / short["archive"]
        self.assertEqual(daily.recheck(self.dsn, short_folder)["status"], "gaps")
        dates = [d["date"] for d in daily_archive.read(short_folder, "multi_day.json")["days"]]
        self.assertEqual(dates, [str(day + timedelta(days=i)) for i in range(3)])
        self.assertTrue(all(p["verification"] in ("verified", "gaps") for p in short["products"]))
        before_short = after
        after = self.state()
        self.assertTrue(before_short[2].items() <= after[2].items())
        self.assertEqual(invoke(after), latest)
        self.assertEqual(invoke(after, end=end), short)

        with psycopg.connect(self.dsn) as conn:
            rows = conn.execute("SELECT candidate_id, actor, request_id FROM forecast.generations")
            receipts = {candidate: (actor, request) for candidate, actor, request in rows}
            actor, request = receipts[scheduled["candidate_id"]]
            self.assertEqual((actor, request),
                             (schedule.ACTOR, schedule.request_id("hainan", self.portfolio, day, cutoff)))
            latest_actor, latest_request = receipts[latest["candidate_id"]]
            self.assertNotEqual(latest_actor, actor)
            self.assertNotEqual(latest_request, request)
            conn.execute("UPDATE forecast.generations SET actor=%s WHERE request_id=%s", (actor, latest_request))
        self.assertEqual(daily.recheck(self.dsn, folder)["status"], "failed")
        self.assertEqual(daily.recheck_hainan(day), scheduled)
        self.assertEqual(self.state(), after)

    def test_scheduled_identity_checked_before_writes_and_disconnected_recheck_never_publishes(self):
        day = WEEK[-1]
        candidate = self.retail_slot(day)
        cutoff = schedule.delivery_cutoff(day, self.settings)
        self.output = daily.hainan_output()
        before = self.state()
        with patch.object(daily, "run", side_effect=AssertionError("unexpected generation")) as generate:
            for expected in ((cutoff, "FC_" + "0" * 64), (cutoff + timedelta(minutes=1), candidate)):
                with self.assertRaisesRegex(daily.DeliveryError, "冻结候选不一致"):
                    daily.collect_hainan(self.dsn, day, scheduled=expected)
            self.assertIsNone(daily.recheck_hainan(day)["archive"])
            generate.assert_not_called()
            self.assertEqual(before, self.state())
        saved = daily.collect_hainan(self.dsn, day, scheduled=(cutoff, candidate))
        after = self.state()
        with patch.object(daily, "run", side_effect=AssertionError("unexpected generation")):
            self.assertEqual(daily.recheck_hainan(day), saved)
        self.assertEqual(self.state(), after)

    def test_collect_hainan_and_manual_recheck_under_one_lock_and_generate_once(self):
        day = WEEK[-1]
        self.retail_slot(day)
        lock = daily.exclusive_lock
        start = Barrier(2, timeout=10)

        def compete(path):
            start.wait()
            return lock(path)

        with (patch.object(daily, "exclusive_lock", side_effect=compete),
              patch.object(daily, "run", wraps=daily.run) as generate,
              patch.object(daily.periods, "generate", wraps=daily.periods.generate) as period,
              ThreadPoolExecutor(max_workers=2) as pool):
            automatic = pool.submit(daily.collect_hainan, self.dsn, day)
            manual = pool.submit(daily.collect_hainan, self.dsn, day)
            result = automatic.result(timeout=20)
            summary = manual.result(timeout=20)
        generate.assert_called_once()
        period.assert_called_once()
        self.assertEqual(result["archive"], summary["archive"])
        self.assertEqual(len(summary["products"]), 6)
        self.assertEqual(self.state()[:2], ({result["period_id"]}, 1))
        self.assertEqual(len(list(daily.hainan_output().glob("*/manifest.json"))), 1)

    def test_collect_hainan_recovers_interruptions_before_and_after_publication(self):
        day = WEEK[0]
        self.retail_slot(day)
        publish = daily_archive.publish

        def interrupted(*args, **kwargs):
            publish(*args, **kwargs)
            raise SystemExit(7)

        with (patch.object(daily_archive, "publish", side_effect=OSError(PRIVATE)),
              self.assertRaises(daily.DeliveryError) as failure):
            daily.collect_hainan(self.dsn, day)
        self.assertNotIn(PRIVATE, str(failure.exception))
        self.assertFalse(list(daily.hainan_output().glob("*/manifest.json")))
        committed = self.state()[0]
        self.assertEqual(len(committed), 1)
        with patch.object(daily_archive, "publish", interrupted), self.assertRaises(SystemExit):
            daily.collect_hainan(self.dsn, day)
        with patch.object(daily, "run", side_effect=AssertionError("already published")):
            result = daily.collect_hainan(self.dsn, day)
        self.assertEqual(result["verification"], "gaps")
        self.assertEqual(committed, {result["period_id"]})
        self.assertEqual(self.state()[:2], (committed, 1))
        self.assertEqual(len(list(daily.hainan_output().glob("*/manifest.json"))), 1)

    def test_collect_hainan_fails_closed_on_bad_staging_and_damaged_archive(self):
        day = WEEK[0]
        self.retail_slot(day)
        with (patch.object(daily, "_verify", return_value=dict(status="failed", errors=[PRIVATE])),
              self.assertRaisesRegex(daily.DeliveryError, "独立核验")):
            daily.collect_hainan(self.dsn, day)
        self.assertFalse(list(daily.hainan_output().glob("*/manifest.json")))
        with (patch.object(daily.daily_verify, "recheck", return_value=dict(status="failed", errors=[PRIVATE])),
              self.assertRaisesRegex(daily.DeliveryError, "归档未通过")):
            daily.collect_hainan(self.dsn, day)
        with patch.object(daily, "run", side_effect=AssertionError("already published")):
            result = daily.collect_hainan(self.dsn, day)
        folder = daily.hainan_output() / result["archive"]
        self.swap_hours(folder)
        evidence = daily_archive.hashes(folder)
        with (patch.object(daily, "run", side_effect=AssertionError("cannot overwrite damaged archive")),
              self.assertRaisesRegex(daily.DeliveryError, "归档未通过")):
            daily.collect_hainan(self.dsn, day)
        self.assertEqual(daily_archive.hashes(folder), evidence)
        self.assertEqual(len(list(daily.hainan_output().glob("*/manifest.json"))), 1)

    def test_collect_hainan_cannot_reuse_an_archive_over_a_contradictory_candidate(self):
        day = WEEK[0]
        self.retail_slot(day)
        saved = daily.collect_hainan(self.dsn, day)
        with psycopg.connect(self.dsn) as conn:
            conn.execute("UPDATE hn_settlement.archive_files SET imported_at='2026-12-18 09:05+08' WHERE revision=2")
        current = daily.inspect_hainan(day)
        self.assertIn("candidate_inputs_mismatch", current["issues"])
        self.assertEqual(current["archive"], saved["archive"])
        with (patch.object(daily, "run", side_effect=AssertionError("cannot refresh a conflicting slot")),
              self.assertRaisesRegex(daily.DeliveryError, "冻结来源存在冲突")):
            daily.collect_hainan(self.dsn, day)
        self.assertEqual(self.state()[:2], ({saved["period_id"]}, 1))

    def test_collect_hainan_preserves_historical_cutoff_and_never_generates_before_it(self):
        day = WEEK[-1]
        candidate = self.retail_slot(day)
        cutoff = datetime.combine(day - timedelta(days=1), time(10), LOCAL)
        settings = dict(self.settings, cutoff="09:00", cutoff_through={str(cutoff.date()): "10:00"})
        with patch.object(schedule, "load_settings", return_value=settings):
            with (patch.object(daily, "datetime", wraps=datetime) as clock,
                  patch.object(daily, "run", side_effect=AssertionError("too early"))):
                clock.now.return_value = cutoff - timedelta(seconds=1)
                pending = daily.collect_hainan(self.dsn, day)
            self.assertIn("before_cutoff", pending["issues"])
            self.assertIsNone(pending["archive"])
            self.assertFalse(daily.hainan_output().exists())
            result = daily.collect_hainan(self.dsn, day)
        self.assertEqual((result["cutoff"], result["as_of"]), (cutoff.isoformat(), cutoff.isoformat()))
        self.assertEqual((result["candidate_id"], result["forecast_revision"]), (candidate, 1))
        self.assertEqual((result["settlement_revision"], result["verification"]), (2, "gaps"))
        self.assertEqual((result["delivery"], result["adoption"]), ("unverified", "unverified"))
        self.assertEqual(len(result["products"]), 6)
        self.assertFalse((self.local / "daily-reports/adoptions").exists())

    def test_manual_generates_full_week_rechecks_and_reuses_it_without_posting(self):
        day = WEEK[-1]
        self.retail_slot(day)
        summary = daily.collect_hainan(self.dsn, day)
        self.assertEqual({p["product"] for p in summary["products"]}, set(daily_receipt.PRODUCT_IDS))
        self.assertEqual(summary["period_end"], str(day + timedelta(days=6)))
        self.assertNotIn(PRIVATE, str(summary))
        with patch.object(daily, "run", side_effect=AssertionError("must reuse archive")):
            self.assertEqual(daily.collect_hainan(self.dsn, day), summary)

    def test_manual_fills_missing_period_once_when_the_cutoff_inputs_are_readable_again(self):
        day = WEEK[-1]
        self.retail_slot(day)
        end = day + timedelta(days=6)

        def missing_tail(roster, delivery, last, as_of):
            return "forecast_weather_missing" if delivery == end else None

        with patch.object(daily_readiness, "_weather", side_effect=missing_tail):
            self.assertIsNone(daily.collect_hainan(self.dsn, day)["period_id"])
            old = daily.inspect_hainan(day)
            self.assertIsNone(old["period_id"])
            self.assertIn("forecast_weather_missing", old["issues"])
            with patch.object(daily, "run", side_effect=AssertionError("still blocked")):
                self.assertEqual(daily.collect_hainan(self.dsn, day), old)
        folder = daily.hainan_output() / old["archive"]
        before = daily_archive.hashes(folder)
        ready = daily.inspect_hainan(day)
        multi = next(p for p in ready["products"] if p["product"] == "multi_day")
        self.assertEqual((ready["archive"], multi["readiness"], multi["verification"], multi["reasons"]),
                         (old["archive"], "ready", "incomplete", ["archive_product_missing"]))
        summary = daily.collect_hainan(self.dsn, day)
        self.assertIsNotNone(summary["period_id"])
        filled = daily.inspect_hainan(day)
        daily.check_preflight(filled, old)
        self.assertNotEqual(filled["archive"], old["archive"])
        self.assertEqual((filled["verification"], self.state()[0]), ("gaps", {filled["period_id"]}))
        self.assertEqual(daily_archive.hashes(folder), before)
        self.assertEqual(daily.recheck(self.dsn, folder)["unavailable"], ["multi_day.json"])
        checks = daily.recheck(self.dsn, daily.hainan_output() / filled["archive"])["checks"]
        self.assertEqual(checks.keys(), daily.PRODUCTS.keys())
        with patch.object(daily, "run", side_effect=AssertionError("already filled")):
            self.assertEqual(daily.collect_hainan(self.dsn, day), summary)

    def test_manual_can_fill_a_roster_skip_even_when_the_candidate_is_still_absent(self):
        day = WEEK[0]
        self.retail_slot(day, candidate=False)
        request = daily.generation_request(daily.inspect_hainan(day), None)
        with patch.object(daily, "_missing_rosters", return_value=[str(day)]):
            old, result = daily.run(self.dsn, request, daily.hainan_output())
        self.assertIn("multi_day.json", result["unavailable"])
        filled = daily.collect_hainan(self.dsn, day)
        self.assertNotEqual(filled["archive"], old.name)
        self.assertIsNotNone(filled["period_id"])
        self.assertIsNone(filled["candidate_id"])
        self.assertEqual(daily.recheck(self.dsn, daily.hainan_output() / filled["archive"])["unavailable"],
                         ["day_ahead.json", "forecast.csv"])
        with patch.object(daily, "run", side_effect=AssertionError("candidate still absent")):
            self.assertEqual(daily.collect_hainan(self.dsn, day), filled)

    def test_manual_does_not_retry_a_ready_period_that_already_failed_model_selection(self):
        day = WEEK[-1]
        self.retail_slot(day)
        with patch.object(daily_readiness, "_weather", return_value="forecast_weather_missing"):
            skipped = daily.collect_hainan(self.dsn, day)
        with patch.object(similar, "select", side_effect=daily.NoReference("coverage", "无可用参考日")):
            old = daily.collect_hainan(self.dsn, day)
        self.assertNotEqual(skipped["archive"], old["archive"])
        multi = next(p for p in old["products"] if p["product"] == "multi_day")
        self.assertEqual((multi["readiness"], multi["verification"]), ("ready", "incomplete"))
        with patch.object(daily, "run", side_effect=AssertionError("model already tried")):
            self.assertEqual(daily.collect_hainan(self.dsn, day), old)
        self.assertFalse(self.state()[0])

    def test_manual_never_fills_an_archived_gap_with_a_late_roster(self):
        day = WEEK[0]
        self.retail_slot(day)
        with patch.object(daily_readiness, "_weather", return_value="forecast_weather_missing"):
            old = daily.collect_hainan(self.dsn, day)
        with psycopg.connect(self.dsn) as conn:
            conn.execute("UPDATE portfolio.roster_batches SET imported_at='2026-12-18 10:00:01+08'")
        with patch.object(daily, "run", side_effect=AssertionError("late material")):
            blocked = daily.collect_hainan(self.dsn, day)
        self.assertEqual(blocked["archive"], old["archive"])
        self.assertIn("roster_receipt_unverified", blocked["issues"])
        self.assertIsNone(blocked["period_id"])
        self.assertFalse(self.state()[0])

    def test_seven_rolling_windows_score_all_42_products_and_retry_without_republishing(self):
        algorithm = self.score()
        candidates = {str(day): self.candidate(day) for day in WEEK}
        first = self.invoke(WEEK[-1], 2, "--lookback-days", "7")
        self.assertEqual([d["delivery_date"] for d in first["days"]], list(candidates))
        for day, row in zip(WEEK, first["days"], strict=True):
            self.assertEqual(row["period_end"], str(day + timedelta(days=6)))
            self.assertEqual(row["candidate_id"], candidates[str(day)])
            self.assertEqual(row["review_algorithm_id"], algorithm)
            self.assertEqual(row["forecast_revision"], 1)
            self.assertEqual((row["verification"], row["settlement_revision"]), ("gaps", 2))
            self.assertEqual({p["product"]: p["verification"] for p in row["products"]},
                             dict(arrival="gaps", anomalies="gaps", day_ahead="gaps", multi_day="gaps",
                                  forecast="verified", review="verified"))
            path = self.output / row["archive"]
            audited = daily.recheck(self.dsn, path, self.database, source_root=self.workspace)
            self.assertEqual(audited["checks"].keys(), daily.PRODUCTS.keys())
            self.assertEqual(audited["checks"]["review.csv"]["error_mwh"], "1.000")
        previous = self.state()
        self.assertEqual((len(previous[0]), previous[1]), (7, 7))
        again = self.invoke(WEEK[-1], 2, "--lookback-days", "7")
        self.assertEqual([d["archive"] for d in first["days"]], [d["archive"] for d in again["days"]])
        refreshed = self.invoke(WEEK[0], 2, "--refresh")
        self.assertEqual(refreshed["days"][0]["archive"], first["days"][0]["archive"])
        self.assertEqual(self.state(), previous)

    def test_missing_candidate_and_expected_settlement_do_not_suppress_other_products(self):
        self.score()
        first = self.invoke(WEEK[0], 1, "--expect-arrival-date", "2026-12-16")["days"][0]
        self.assertEqual((first["candidate_id"], first["expected_arrival_status"]), (None, "missing"))
        self.assertEqual((first["review_date"], first["coverage"]["complete_users"]), (str(REVIEW), 1))
        self.assertEqual({p["product"] for p in first["products"] if p["verification"] == "incomplete"},
                         {"day_ahead", "forecast"})
        self.assertEqual(self.state()[:2], ({first["period_id"]}, 0))
        # The existing scheduler supplies the missing version. The earlier partial package stays replayable.
        candidate = self.candidate(WEEK[0])
        second = self.invoke(WEEK[0], 2)["days"][0]
        self.assertEqual(second["candidate_id"], candidate)
        self.assertNotEqual(first["archive"], second["archive"])
        self.assertEqual(self.state()[:2], ({first["period_id"]}, 1))
        old = daily.recheck(self.dsn, self.output / first["archive"], self.database, source_root=self.workspace)
        self.assertEqual(old["unavailable"], ["day_ahead.json", "forecast.csv"])

    def test_partial_settlement_allows_preflight_and_six_products_without_imputing_the_missing_user(self):
        # The review forecast covers A and B. The daily file only contains A. B leaves before delivery.
        path = self.workspace / "roster.json"
        roster = json.loads(path.read_text())
        roster.update(kind="change", batch_id="missing-user", baseline_id=roster["batch_id"])
        del roster["baseline_date"]
        roster["records"] = [dict(roster["records"][0], relation_id="B", user_code="B", valid_to="2026-12-16")]
        path.write_text(json.dumps(roster))
        rosters.import_roster(self.dsn, path)
        with psycopg.connect(self.dsn) as conn:
            conn.execute("UPDATE portfolio.roster_batches SET imported_at=known_at WHERE batch_id='missing-user'")
        self.score(partial=True)
        self.candidate(WEEK[0])
        args = self.argv(WEEK[0], "--expect-arrival-date", str(REVIEW))
        args[1] = "plan"
        with redirect_stdout(StringIO()) as out:
            code = cli.main(args)
        plan = json.loads(out.getvalue())["days"][0]
        self.assertEqual((code, plan["status"], plan["issues"]), (0, "ready", ["settlement_partial"]))
        row = self.invoke(WEEK[0], 2, "--expect-arrival-date", str(REVIEW))["days"][0]
        self.assertEqual((row["readiness"], row["status"], row["coverage"]["missing_hours"]), ("ready", "gaps", 24))
        folder = self.output / row["archive"]
        arrival = daily_archive.read(folder, "arrival.json")
        self.assertIsNone(arrival["summary"]["total_mwh"])
        self.assertEqual({u["user_code"]: u["values"] for u in arrival["users"]}["B"], [None] * 24)
        checks = daily.recheck(self.dsn, folder, self.database, source_root=self.workspace)["checks"]
        self.assertEqual(checks.keys(), daily.PRODUCTS.keys())
        self.assertEqual((checks["review.csv"]["covered"], checks["review.csv"]["error_mwh"]), (1, "1.000"))

    def test_received_settlement_without_the_portfolio_user_keeps_all_missing_hours_blank(self):
        self.write_day("2026-12-16", "B")
        sync.sync(self.root, self.dsn)
        self.candidate(WEEK[0])
        row = self.invoke(WEEK[0], 1, "--expect-arrival-date", "2026-12-16")["days"][0]
        self.assertEqual((row["expected_arrival_status"], row["review_date"]), ("received", "2026-12-16"))
        counts = row["coverage"]
        self.assertEqual((counts["received_users"], counts["missing_hours"], counts["zero_users"]), (0, 24, 0))
        arrival = daily_archive.read(self.output / row["archive"], "arrival.json")
        self.assertEqual(arrival["users"][0]["values"], [None] * 24)
        self.assertEqual([hour["mwh"] for hour in arrival["hours"]], [None] * 24)

    def test_cross_year_keeps_the_entire_interval_and_records_each_missing_date(self):
        self.score()
        end = date(2026, 12, 28)
        self.candidate(end)
        row = self.invoke(end, 1)["days"][0]
        self.assertEqual((row["period_end"], row["period_id"]), ("2027-01-03", None))
        missing, = [p for p in row["products"] if p["verification"] == "incomplete"]
        self.assertEqual(missing["product"], "multi_day")
        self.assertEqual(missing["blocking_dates"], ["2027-01-01", "2027-01-02", "2027-01-03"])
        self.assertFalse(self.state()[0])

    def test_roster_import_after_cutoff_cannot_save_a_new_period(self):
        self.score()
        self.candidate(WEEK[0])
        with psycopg.connect(self.dsn) as conn:
            conn.execute("UPDATE portfolio.roster_batches SET imported_at='2026-12-18 10:00:01+08'")
        row = self.invoke(WEEK[0], 1)["days"][0]
        self.assertIn("roster_receipt_unverified", row["issues"])
        self.assertIsNone(row["period_id"])
        self.assertFalse(self.state()[0])

    def test_conflicting_frozen_inputs_block_publication_without_replacing_the_candidate(self):
        self.score()
        candidate = self.candidate(WEEK[0])
        with psycopg.connect(self.dsn) as conn:
            conn.execute("UPDATE hn_settlement.archive_files SET imported_at='2026-12-18 09:05+08' WHERE revision=2")
        row = self.invoke(WEEK[0], 1)["days"][0]
        self.assertIn("candidate_inputs_mismatch", row["issues"])
        self.assertEqual((row["status"], row["candidate_id"], row["archive"]), ("failed", candidate, None))
        self.assertEqual(self.state(), (set(), 1, {}))

    def test_late_roster_does_not_hide_a_conflicting_revision_at_cutoff(self):
        self.score()
        scenarios = [(False, False), (False, True), (True, False), (True, True)]
        candidates = {day: self.candidate(day) for day in WEEK[:4]}
        for day, (late, conflict) in zip(candidates, scenarios, strict=True):
            with self.subTest(late=late, conflict=conflict):
                cutoff = datetime.combine(day - timedelta(days=1), time(10), LOCAL)
                with psycopg.connect(self.dsn) as conn:
                    conn.execute("UPDATE portfolio.roster_batches SET imported_at=%s",
                                 (cutoff + timedelta(seconds=1 if late else -1),))
                    conn.execute("UPDATE hn_settlement.archive_files SET imported_at=%s WHERE revision=2",
                                 (cutoff + timedelta(seconds=-1 if conflict else 1),))
                before = self.state()
                report = self.invoke(day, 1, "--settlement-at-cutoff")
                row = report["days"][0]
                self.assertEqual(row["candidate_id"], candidates[day])
                self.assertEqual(row["forecast_revision"], 2 if conflict else 1)
                self.assertEqual("roster_receipt_unverified" in row["issues"], late)
                self.assertEqual("candidate_inputs_mismatch" in row["issues"], conflict)
                if conflict:
                    self.assertEqual((row["status"], row["archive"]), ("failed", None))
                    self.assertEqual(report["executions"][0]["attempts"][0]["reason"], "unsafe_source")
                    self.assertEqual(self.state(), before)
                else:
                    product = json.loads((self.output / row["archive"] / "day_ahead.json").read_text())
                    self.assertEqual(product["settlement_revision"], row["forecast_revision"])
                    self.assertEqual(row["period_id"] is None, late)

    def test_at_cutoff_uses_real_receipt_time_and_does_not_fall_back_to_latest(self):
        self.score()
        with psycopg.connect(self.dsn) as conn:
            conn.execute("UPDATE hn_settlement.archive_files SET imported_at='2026-12-19 10:00+08' WHERE revision=2")
        for day in WEEK[:2]:
            self.candidate(day)
        rows = self.invoke(WEEK[1], 1, "--lookback-days", "2", "--settlement-at-cutoff")["days"]
        self.assertEqual([(d["forecast_revision"], d["settlement_revision"], d["review_date"]) for d in rows],
                         [(1, 1, "2026-12-01"), (2, 2, str(REVIEW))])
        with psycopg.connect(self.dsn) as conn:
            conn.execute("UPDATE hn_settlement.archive_files SET imported_at='2026-12-18 10:00:01+08' WHERE revision=1")
        before = self.state()
        blocked = self.invoke(WEEK[0], 2, "--settlement-at-cutoff")["days"][0]
        self.assertIsNone(blocked["settlement_revision"])
        self.assertIsNone(blocked["archive"])
        self.assertEqual(self.state(), before)

    def test_transient_preflight_read_retries_before_publishing_all_six_products(self):
        self.score()
        for day, (module, name) in zip(WEEK, READS):
            with self.subTest(boundary=name):
                self.candidate(day)
                with interrupt_read(module, name, once=True):
                    report = self.invoke(day, 2)
                attempts = report["executions"][0]["attempts"]
                self.assertEqual([(a["result"], a["reason"]) for a in attempts],
                                 [("failed", "transient_error"), ("generated", None)])
                row = report["days"][0]
                self.assertEqual(row["issues"], ["verification_gaps"])
                check = daily.recheck(self.dsn, self.output / row["archive"], self.database, source_root=self.workspace)
                self.assertEqual(check["checks"].keys(), daily.PRODUCTS.keys())
                self.assertEqual(len(list(self.output.glob(f"{day}-*/manifest.json"))), 1)
        self.assertEqual(len(self.state()[0]), len(READS))

    def test_repeated_preflight_errors_fail_after_two_reads_without_publishing_or_claiming_missing_data(self):
        self.score()
        for day, (module, name) in zip(WEEK, READS):
            with self.subTest(boundary=name):
                self.candidate(day)
                before = self.state()
                with interrupt_read(module, name, once=False) as read:
                    report = self.invoke(day, 1)
                self.assertEqual(read.call_count, 2)
                attempts = report["executions"][0]["attempts"]
                self.assertEqual([(a["result"], a["reason"]) for a in attempts],
                                 [("failed", "transient_error")] * 2)
                row = report["days"][0]
                self.assertEqual((row["status"], row["archive"]), ("failed", None))
                self.assertFalse(set(row["issues"]) & {"forecast_weather_missing", "forecast_inputs_unavailable",
                                                       "archive_invalid", "archive_product_missing"})
                self.assertEqual(self.state(), before)

    def test_read_only_plan_and_status_keep_their_diagnostics_after_a_pilot_retry(self):
        self.score()
        self.candidate(WEEK[0])
        with interrupt_read(daily_readiness, "_weather", once=True):
            self.invoke(WEEK[0], 2)
        before = self.state()
        for action, module, name, code, issue in (
                ("plan", daily_readiness, "_weather", 2, "forecast_inputs_unavailable"),
                ("plan", daily_readiness, "_forecast_history", 2, "database_unavailable"),
                ("status", daily_archive, "latest", 1, "archive_invalid")):
            argv = self.argv(WEEK[0])
            argv[1] = action
            with interrupt_read(module, name, once=True), redirect_stdout(StringIO()) as out:
                self.assertEqual(cli.main(argv), code)
            report = json.loads(out.getvalue())
            self.assertNotIn("executions", report)
            self.assertIn(issue, report["days"][0]["issues"])
        self.assertEqual(before, self.state())

    def test_verifier_transient_errors_during_generation_and_recheck_recover_the_same_bundle(self):
        self.score()
        self.candidate(WEEK[0])
        states = []
        for outcome, serialization in (("generated", False), ("reused", False), ("reused", True)):
            with interrupt_read(daily.daily_verify, "_period", once=True, serialization=serialization):
                report = self.invoke(WEEK[0], 2)
            attempts = report["executions"][0]["attempts"]
            self.assertEqual([(a["result"], a["reason"]) for a in attempts],
                             [("failed", "transient_error"), (outcome, None)])
            states.append(self.state())
        self.assertEqual(states, [states[0]] * 3)
        self.assertEqual(len(states[0][0]), 1)

    def test_refresh_with_missing_weather_never_supersedes_a_complete_bundle(self):
        self.score()
        self.candidate(WEEK[0])
        first = self.invoke(WEEK[0], 2)["days"][0]
        before = self.state()
        with patch.object(daily_readiness, "_weather", return_value="forecast_weather_missing"):
            report = self.invoke(WEEK[0], 1, "--refresh")
        row = report["days"][0]
        self.assertEqual((row["status"], row["archive"]), ("failed", first["archive"]))
        self.assertIn("forecast_weather_missing", row["issues"])
        self.assertIn("archive_product_regression", row["issues"])
        attempt, = report["executions"][0]["attempts"]
        self.assertEqual(attempt["reason"], "archive_product_regression")
        self.assertEqual(self.state(), before)
        for flags in ((), ("--refresh",)):
            restored = self.invoke(WEEK[0], 2, *flags)["days"][0]
            self.assertEqual((restored["archive"], restored["issues"]), (first["archive"], ["verification_gaps"]))
            self.assertEqual(self.state(), before)

    def test_temporary_failure_after_period_commit_retries_once_without_duplicate_receipts(self):
        self.score()
        self.candidate(WEEK[0])
        publish = daily_archive.publish
        committed = []

        def publish_after_timeout(output, staging, manifest, **kwargs):
            if not committed:
                committed.append(self.state()[0])
                raise TimeoutError(PRIVATE)
            return publish(output, staging, manifest, **kwargs)

        with patch.object(daily_archive, "publish", side_effect=publish_after_timeout) as attempt:
            report = self.invoke(WEEK[0], 2)
        self.assertEqual(attempt.call_count, 2)
        self.assertEqual([item["result"] for item in report["executions"][0]["attempts"]], ["failed", "generated"])
        self.assertEqual(committed, [{report["days"][0]["period_id"]}])
        self.assertEqual(self.state()[:2], (committed[0], 1))
        self.assertEqual(len(list(self.output.glob("*-*/manifest.json"))), 1)

    def test_timeout_after_rename_rechecks_with_the_retry_clock(self):
        self.score()
        self.candidate(WEEK[0])
        publish = daily_archive.publish
        committed = []

        def timeout(*args, **kwargs):
            publish(*args, **kwargs)
            committed.append(self.state())
            raise TimeoutError(PRIVATE)

        with patch.object(daily_archive, "publish", timeout):
            report = self.invoke(WEEK[0], 2)
        attempts = report["executions"][0]["attempts"]
        self.assertEqual([item["result"] for item in attempts], ["failed", "reused"])
        self.assertEqual(committed, [self.state()])

    def test_concurrent_runs_recheck_under_lock_and_publish_once(self):
        self.score()
        self.candidate(WEEK[0])
        start = Barrier(2, timeout=10)
        now = datetime.now(LOCAL)

        def invoke():
            # Dispatch directly to avoid redirecting process-wide stdout in two threads.
            args = cli.parser().parse_args(self.argv(WEEK[0]))
            cli._validate(args, now)
            start.wait()
            return cli._daily(args, now)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(invoke) for _ in range(2)]
            reports = [job.result() for job in futures]
        self.assertEqual([doc["status"] for doc in reports], ["gaps", "gaps"])
        self.assertCountEqual([doc["executions"][0]["attempts"][-1]["result"] for doc in reports],
                              ["generated", "reused"])
        self.assertEqual(len({doc["days"][0]["archive"] for doc in reports}), 1)
        periods, count, _ = self.state()
        self.assertEqual((len(periods), count, len(list(self.output.glob("*-*/manifest.json")))), (1, 1, 1))

    def test_lost_reply_after_rename_recovers_the_same_bundle_without_generation(self):
        self.score()
        self.candidate(WEEK[0])
        publish = daily_archive.publish

        def interrupted(*args, **kwargs):
            publish(*args, **kwargs)
            raise SystemExit(7)

        with patch.object(daily_archive, "publish", interrupted), self.assertRaises(SystemExit):
            self.invoke(WEEK[0], 2)
        previous = self.state()
        self.assertEqual((len(previous[0]), previous[1]), (1, 1))
        with patch.object(daily, "run", side_effect=AssertionError("duplicate generation")) as run:
            recovered = self.invoke(WEEK[0], 2)
        run.assert_not_called()
        self.assertEqual(recovered["days"][0]["verification"], "gaps")
        self.assertEqual(self.state(), previous)

    def swap_hours(self, folder):
        path = folder / "day_ahead.csv"
        with path.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.reader(stream))
        row, = [r for r in rows if r and r[0] == "全盘预测"]
        self.assertNotEqual(row[1], row[2])
        row[1], row[2] = row[2], row[1]
        with path.open("w", encoding="utf-8-sig", newline="") as stream:
            csv.writer(stream).writerows(rows)

    def test_equal_energy_hour_swap_blocks_only_that_day_before_publication(self):
        self.score()
        for day in WEEK[:3]:
            self.candidate(day)
        tables = daily.daily_tables.tables

        def tampered(folder):
            result = tables(folder)
            if daily_archive.read(folder, "day_ahead.json")["delivery_date"] == str(WEEK[1]):
                self.swap_hours(folder)
            return result

        with patch.object(daily.daily_tables, "tables", tampered):
            first = self.invoke(WEEK[2], 1, "--lookback-days", "3")
        self.assertEqual([row["status"] for row in first["days"]], ["gaps", "failed", "gaps"])
        self.assertEqual(len(first["executions"][1]["attempts"]), 1)
        self.assertFalse(list(self.output.glob(f"{WEEK[1]}-*")))
        periods, count, files = self.state()
        self.assertEqual((len(periods), count), (3, 3))
        again = self.invoke(WEEK[2], 2, "--lookback-days", "3")
        self.assertEqual([r["verification"] for r in again["days"]], ["gaps"] * 3)
        current = self.state()
        self.assertEqual(current[:2], (periods, count))
        self.assertTrue(files.items() < current[2].items())

    def test_refresh_refuses_rehashed_hour_swap_and_never_overwrites_the_evidence(self):
        self.score()
        self.candidate(WEEK[0])
        row = self.invoke(WEEK[0], 2)["days"][0]
        path = self.output / row["archive"]
        self.swap_hours(path)
        # Rebuild even the local digests. Only re-reading the actual frozen curve now catches the swap.
        manifest = daily_archive.read(path, "manifest.json")
        manifest["files"] = daily_archive.hashes(path)
        (path / "manifest.json").write_text(json.dumps(manifest))
        changed = path.rename(self.output / daily_archive._name(manifest))
        self.assertEqual(daily_archive.validate(changed, self.database), manifest)
        before = self.state()
        with patch.object(daily, "run", side_effect=AssertionError("replacement")) as run:
            row = self.invoke(WEEK[0], 1, "--refresh")["days"][0]
        run.assert_not_called()
        self.assertEqual(row["status"], "failed")
        self.assertEqual(before, self.state())

    def test_same_day_settlement_revision_changes_review_only_and_preserves_old_replay(self):
        self.score()
        self.candidate(WEEK[0])
        first = self.invoke(WEEK[0], 2)["days"][0]
        before = self.state()
        manifest = json.loads(self.path.read_text())
        original = manifest["entries"][-1]
        book = load_workbook(self.root / original["archive_path"])
        columns = {cell.value: cell.column for cell in book.active[1]}
        book.active.cell(2, columns["日电量"], 25)
        book.active.cell(2, columns["0时"], 2)
        revised = self.root / "revision.xlsx"
        book.save(revised)
        book.close()
        manifest["entries"].append(dict(original, archive_path=revised.name, bytes=revised.stat().st_size,
                                        available_at=datetime.now(LOCAL).isoformat(),
                                        sha256=sha256(revised.read_bytes()).hexdigest()))
        self.path.write_text(json.dumps(manifest))
        self.assertEqual(store.import_archive(self.dsn, self.root)["revisions"], 3)
        self.score(revision=3)
        second = self.invoke(WEEK[0], 2)["days"][0]
        self.assertEqual([first["settlement_revision"], second["settlement_revision"]], [2, 3])
        for key in ("candidate_id", "period_id", "review_algorithm_id", "forecast_revision", "review_date"):
            self.assertEqual(first[key], second[key])
        self.assertNotEqual(first["archive"], second["archive"])
        for row, delta in ((first, "1.000"), (second, "0.000")):
            check = daily.recheck(self.dsn, self.output / row["archive"], self.database, source_root=self.workspace)
            self.assertEqual(check["checks"]["review.csv"]["error_mwh"], delta)
        current = self.state()
        self.assertEqual(current[:2], before[:2])
        self.assertTrue(before[2].items() < current[2].items())
