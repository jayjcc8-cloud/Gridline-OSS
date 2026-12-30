"""Exercise the snapshot CLI with synthetic source data and disposable PostgreSQL names only."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import date, timedelta
from io import StringIO
import json
import os
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.types.json import Jsonb

from src import cli, daily, daily_readiness, daily_archive, daily_snapshot, migrations, recovery
from src.forecast import algorithm_reports, report_notes, schedule
from tests.daily_fixture import DailyArchiveFixture


PRIVATE = "synthetic-never-echo"


class SnapshotGuard(TestCase):
    def test_no_connection_without_explicit_local_business_and_portfolio(self):
        name = "gridline_daily_pilot_20261227_1600"
        settings = dict(portfolios={"hainan": ["A"]})
        local = make_conninfo(host="127.0.0.1", port=daily.runtime.db_port, dbname="gridline_business")
        connect = self.enterContext(patch.object(psycopg, "connect", side_effect=AssertionError))
        config = self.enterContext(patch.object(daily.primary, "local_business", return_value=False))
        self.enterContext(patch.object(schedule, "load_settings", return_value=settings))
        source = self.enterContext(patch.object(daily_readiness, "local_connection", return_value=local))
        with self.assertRaisesRegex(daily_snapshot.SnapshotError, "local_primary_required"):
            daily_snapshot.create(name, "A")
        config.return_value = True
        with self.assertRaisesRegex(daily_snapshot.SnapshotError, "invalid_pilot_db"):
            daily_snapshot.create("gridline_business", "A")
        with self.assertRaisesRegex(daily_snapshot.SnapshotError, "portfolio_not_enabled"):
            daily_snapshot.create(name, "B")
        source.assert_not_called()
        for change in (dict(dbname="workbench"), dict(host="other.invalid"), dict(port=1),
                       dict(hostaddr="127.0.0.2"), dict(service="unsafe")):
            source.return_value = make_conninfo(local, **change)
            with self.subTest(change=change), self.assertRaisesRegex(daily_snapshot.SnapshotError,
                                                                     "local_primary_required"):
                daily_snapshot.create(name, "A")
        source.return_value = local
        with patch.object(daily, "runtime", replace(daily.runtime, mirror=True)), self.assertRaisesRegex(
                daily_snapshot.SnapshotError, "local_primary_required"):
            daily_snapshot.create(name, "A")
        for variable in ("PGSERVICE", "PGHOSTADDR"):
            with patch.dict(os.environ, {variable: "unsafe"}), self.assertRaisesRegex(
                    daily_snapshot.SnapshotError, "local_primary_required"):
                daily_snapshot.create(name, "A")
        connect.assert_not_called()


class SnapshotIntegration(DailyArchiveFixture):
    def setUp(self):
        super().setUp()
        migrations.migrate(self.dsn)
        self.source = conninfo_to_dict(self.dsn)["dbname"]
        self.assertRegex(self.source, r"^test_hn_sync_[0-9a-f]{32}$")
        self.target = "test_snapshot_" + uuid4().hex
        self.pilot = make_conninfo(self.dsn, dbname=self.target)
        token = uuid4()
        self.staging = "gridline_snapshot_" + token.hex
        self.enterContext(patch.object(daily_snapshot, "uuid4", return_value=token))
        self.enterContext(patch.object(daily_snapshot, "_BUSINESS", self.source))
        self.enterContext(patch.object(daily.primary, "local_business", return_value=True))
        self.enterContext(patch.object(daily_readiness, "local_connection", return_value=self.dsn))
        for module in (cli, daily_archive):
            self.enterContext(patch.object(module, "valid_pilot_db", lambda name: name == self.target))
        self.admin = self.enterContext(psycopg.connect(make_conninfo(self.dsn, dbname="postgres"), autocommit=True))
        self.assertEqual(self.created(), set())
        self.addCleanup(lambda: self.assertEqual(self.created(), set()))
        for name in (self.target, self.staging):
            self.addCleanup(self.admin.execute, sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(name)))

    def created(self):
        return {row[0] for row in self.admin.execute("SELECT datname FROM pg_database WHERE datname=ANY(%s)",
                                                    ([self.target, self.staging],))}

    def run_snapshot(self, error=None, *, wrong_database=False):
        connect = psycopg.connect
        sessions = []

        def isolated(dsn, **kwargs):
            name = conninfo_to_dict(dsn)["dbname"]
            if name not in {self.source, "postgres", self.staging} or "dbname" in kwargs:
                self.fail("connection outside disposable fixture")
            if name == self.source:
                sessions.append(name)
                self.assertIn("default_transaction_read_only=on", conninfo_to_dict(dsn)["options"])
                if wrong_database:
                    dsn = make_conninfo(dsn, dbname="postgres")
            return connect(dsn, **kwargs)

        out, err = StringIO(), StringIO()
        with patch.object(psycopg, "connect", isolated), redirect_stdout(out), redirect_stderr(err):
            status = cli.main(["daily", "snapshot", "--market", "hainan", "--portfolio", self.portfolio,
                               "--pilot-db", self.target, "--json"])
        self.assertEqual(sessions, [self.source])
        self.assertNotIn(PRIVATE, out.getvalue())
        self.assertEqual(err.getvalue(), "")
        result = json.loads(out.getvalue())
        self.assertEqual(result["errors"], [error] if error else [])
        self.assertEqual((status, result["status"]), (1, "failed") if error else (0, "created"))
        return result["snapshot"]

    def test_only_scheduled_inputs_within_one_read_only_source_snapshot(self):
        _, candidate, previous = self.deliver_six()
        algorithm = "AF_hainan_" + "a" * 64
        note = report_notes.forecast_key(dict(candidate_id=candidate))
        review = algorithm_reports._note_key(algorithm, "review", 2)
        report = daily_snapshot.Scope("hainan", self.portfolio).report(self.local / "forecast-validation")
        report.parent.mkdir(parents=True, exist_ok=True)
        row = dict(kind="daily", primary=True, revision=2, covered=1, scores=dict(workbench=dict(wape=0)),
                   algorithm_ids=dict(workbench=algorithm))
        report.write_text(json.dumps(dict(market="hainan", portfolio=self.portfolio, rows=[row])))
        with psycopg.connect(self.dsn) as conn:
            # A scheduled generation is allowed to reuse a previously generated candidate.
            conn.execute("""INSERT INTO forecast.generations
                            VALUES ('earlier','hash',%s,'manual','2026-12-02')""", (candidate,))
            for market, portfolio, actor, key in (("guangdong", self.portfolio, schedule.ACTOR, "gd"),
                                                  ("hainan", "other", schedule.ACTOR, "hn"),
                                                  ("hainan", self.portfolio, schedule.ACTOR, "invalid_request"),
                                                  ("hainan", self.portfolio, "manual", "trial")):
                payload = Jsonb(dict(market=market, portfolio=portfolio, delivery_date="2026-12-04"))
                conn.execute("INSERT INTO forecast.candidates(candidate_id, payload) VALUES (%s,%s)", (key, payload))
                conn.execute("INSERT INTO forecast.generations VALUES (%s,'hash',%s,%s)", (key, key, actor))
                conn.execute("INSERT INTO forecast.input_receipts VALUES ('candidate',%s,0,'{}','hash')", (key,))
                if market != "hainan" or portfolio != self.portfolio:
                    conn.execute("INSERT INTO portfolio.roster_versions VALUES (%s,%s)", (key, payload))
                    conn.execute("""INSERT INTO portfolio.roster_batches(market,portfolio,batch_id,kind,baseline_id,
                        known_at,normalized_source_sha256,document) VALUES (%s,%s,'B','baseline','B',now(),'X','{}')""",
                                 (market, portfolio))
            for key in (note, review, "forecast|candidate|trial", "forecast|candidate|hn", "RV_unrelated"):
                conn.execute("INSERT INTO forecast.review_notes VALUES (%s,%s,now(),%s)", (key, PRIVATE, PRIVATE))
            conn.execute("""INSERT INTO forecast.adoptions(adoption_id,candidate_id,market,portfolio,delivery_date,
                            mode,request_id,command,snapshot) VALUES ('trial',%s,'hainan',%s,'2026-12-04',
                            'trial','request','{}','{}')""", (candidate, self.portfolio))
            conn.execute("""INSERT INTO forecast.sample_changes(id,market,revision,day,user_code,hour,actor,reason)
                            SELECT gen_random_uuid(),m,1,'2026-12-02','A',0,'test','test'
                            FROM unnest(ARRAY['hainan','guangdong']) m""")
            for dataset in ("user_hourly", "customer_hourly", "market_price_volume", "retail_contracts_2026"):
                conn.execute("""INSERT INTO upstream_data.sync_batches(dataset,endpoint,fetched_at,source_filename,
                    raw_sha256,content_sha256,row_count,payload) VALUES (%s,'local',now(),'x',repeat('0',64),
                    repeat('0',64),1,'[]')""", (dataset,))
            conn.execute("""INSERT INTO upstream_data.user_hourly
                            SELECT '2026-12-01','A',%s,24,array_fill(1,ARRAY[24]),id
                            FROM upstream_data.sync_batches WHERE dataset='user_hourly'""", (PRIVATE,))
            before = recovery.table_manifest(conn)

        def files():
            return {p: p.read_bytes() for p in self.workspace.rglob("*") if p.is_file()}

        shared = files()
        identity = daily.check_local_database
        isolation = []

        def observe(conn, name):
            identity(conn, name)
            if name == self.source:
                isolation.append(conn.execute("""SELECT current_setting('transaction_isolation') AS level,
                    current_setting('transaction_read_only') AS ro, current_setting('default_transaction_read_only')
                    AS defaults""").fetchone())

        with patch.object(daily, "check_local_database", observe):
            summary = self.run_snapshot()
        self.assertEqual(isolation, [dict(level="repeatable read", ro="on", defaults="on")])
        self.assertEqual(self.created(), {self.target})
        self.assertRegex(summary["sha256"], r"^[a-f0-9]{64}$")
        self.assertEqual(summary["rows"]["hn_settlement.meter_day_versions"], 2)
        self.assertEqual(summary["shared_inputs"], ["settlement_files", "forward_archive", "weather"])
        self.assertEqual(files(), shared)
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(recovery.table_manifest(conn), before)
        with psycopg.connect(self.pilot) as conn:
            def values(query):
                return {r[0] for r in conn.execute(query)}

            for field in ("candidate_id FROM forecast.candidates", "candidate_id FROM forecast.generations",
                          "subject_id FROM forecast.input_receipts"):
                self.assertEqual(values("SELECT " + field), {candidate, previous})
            self.assertNotIn("earlier", values("SELECT request_id FROM forecast.generations"))
            committed = recovery.table_manifest(conn)
            for table, details in before.items():
                if table.startswith("hn_settlement."):
                    self.assertEqual(committed[table], details)
            self.assertEqual(values("SELECT review_id FROM forecast.review_notes"), {note, review})
            self.assertEqual(values("SELECT updated_by FROM forecast.review_notes"), {None})
            self.assertEqual(values("SELECT market FROM forecast.sample_changes"), {"hainan"})
            self.assertEqual(values("SELECT dataset FROM upstream_data.sync_batches"),
                             {"user_hourly", "customer_hourly"})
            self.assertEqual(values("SELECT source_dataset FROM upstream_data.user_hourly"), {"user_hourly"})
            self.assertEqual(values("SELECT portfolio FROM portfolio.roster_batches"), {self.portfolio})
            self.assertEqual(values("SELECT frozen->>'portfolio' FROM portfolio.roster_versions"), {self.portfolio})
            for table in ("forecast.adoptions", "forecast.periods"):
                self.assertEqual(values("SELECT count(*) FROM " + table), {0})

    def test_duplicate_database_is_never_modified(self):
        self.admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(self.target)))
        with psycopg.connect(self.pilot) as conn:
            conn.execute("CREATE TABLE marker AS SELECT 7 AS n")
        self.run_snapshot("pilot_db_exists")
        with psycopg.connect(self.pilot) as conn:
            self.assertEqual(conn.execute("SELECT n FROM marker").fetchone(), (7,))
        self.assertEqual(self.created(), {self.target})

    def test_misbound_scheduled_request_is_not_a_missing_candidate(self):
        _, candidate, previous = self.deliver_six()
        with psycopg.connect(self.dsn) as conn:
            payload = conn.execute("SELECT payload FROM forecast.candidates WHERE candidate_id=%s",
                                   (candidate,)).fetchone()[0]
            request = conn.execute("SELECT request_id FROM forecast.generations WHERE candidate_id=%s",
                                   (candidate,)).fetchone()[0]
        for field, value in (("wrong_day", previous), ("market", "guangdong"), ("portfolio", PRIVATE),
                             ("cutoff", "2026-12-03T09:00:00+08:00"), ("cutoff", None)):
            with self.subTest(field=field), patch.object(recovery, "fresh_database") as create:
                linked = previous if field == "wrong_day" else candidate
                with psycopg.connect(self.dsn) as conn:
                    conn.execute("UPDATE forecast.generations SET candidate_id=%s WHERE request_id=%s",
                                 (linked, request))
                    if linked == candidate:
                        conn.execute("UPDATE forecast.candidates SET payload=%s WHERE candidate_id=%s",
                                     (Jsonb({**payload, field: value}), candidate))
                self.run_snapshot("scheduled_candidate_mismatch")
                create.assert_not_called()
                self.assertEqual(self.created(), set())

    def test_exact_schedule_with_special_portfolio_skips_sibling_market_and_obsolete_requests(self):
        self.portfolio = "盘:含%_'字:甲"
        schedule._write_settings(self.workspace, dict(self.settings, portfolios={"hainan": [self.portfolio]}))
        day = date(2026, 12, 4)
        cutoff = schedule.delivery_cutoff(day, self.settings)
        payload = dict(market="hainan", portfolio=self.portfolio, delivery_date=str(day), cutoff=cutoff.isoformat())
        with psycopg.connect(self.dsn) as conn:
            conn.execute("INSERT INTO forecast.candidates(candidate_id,payload) VALUES ('chosen',%s),('bad','{}')",
                         (Jsonb(payload),))
            for market, portfolio, stamp, key in (("hainan", self.portfolio, cutoff, "chosen"),
                                                  ("hainan", self.portfolio + ":分盘", cutoff, "bad"),
                                                  ("guangdong", self.portfolio, cutoff, "bad"),
                                                  ("hainan", self.portfolio, cutoff - timedelta(hours=1), "bad")):
                request = schedule.request_id(market, portfolio, day, stamp)
                conn.execute("INSERT INTO forecast.generations VALUES (%s,'hash',%s,%s)",
                             (request, key, schedule.ACTOR))
        summary = self.run_snapshot()
        self.assertEqual(summary["rows"]["forecast.generations"], 1)
        with psycopg.connect(self.pilot) as conn:
            self.assertEqual(conn.execute("SELECT candidate_id FROM forecast.candidates").fetchall(), [("chosen",)])

    def test_wrong_actual_source_fails_before_creation(self):
        with patch.object(recovery, "fresh_database") as create:
            self.run_snapshot("local_primary_required", wrong_database=True)
        create.assert_not_called()
        self.assertEqual(self.created(), set())

    def test_concurrent_source_update_cannot_change_the_pinned_snapshot(self):
        migrate = migrations.migrate
        with psycopg.connect(self.dsn, autocommit=True) as writer:
            writer.execute("SET lock_timeout TO '1s'")
            query = "SELECT fingerprint FROM hn_settlement.archive_import"
            original = writer.execute(query).fetchone()

            def update(dsn):
                writer.execute("UPDATE hn_settlement.archive_import SET fingerprint='later'")
                return migrate(dsn)

            with patch.object(migrations, "migrate", update):
                self.run_snapshot()
            self.assertEqual(writer.execute(query).fetchone(), ("later",))
        with psycopg.connect(self.pilot) as conn:
            self.assertEqual(conn.execute(query).fetchone(), original)

    def test_name_taken_after_preflight_preserves_the_winner(self):
        migrate = migrations.migrate

        def race(dsn):
            self.admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(self.target)))
            return migrate(dsn)

        with patch.object(migrations, "migrate", race):
            self.run_snapshot("pilot_db_exists")
        self.assertEqual(self.created(), {self.target})
        with psycopg.connect(self.pilot) as conn:
            self.assertIsNone(conn.execute("SELECT to_regclass('hn_settlement.archive_files')").fetchone()[0])

    def test_changed_content_with_same_row_count_never_becomes_a_pilot(self):
        copy = daily_snapshot._copy

        def corrupt(source, target, spec, selection):
            receipt = copy(source, target, spec, selection)
            if spec[0] == "hn_settlement.archive_import":
                target.execute("UPDATE hn_settlement.archive_import SET fingerprint='different'")
            return receipt

        with patch.object(daily_snapshot, "_copy", corrupt):
            self.run_snapshot("snapshot_mismatch")
        self.assertEqual(self.created(), set())

    def test_failed_copy_discards_only_its_staging_database_and_can_retry(self):
        copy = daily_snapshot._copy

        def interrupted(*args):
            copy(*args)
            raise RuntimeError(PRIVATE)

        with patch.object(daily_snapshot, "_copy", side_effect=interrupted) as attempt:
            self.run_snapshot("snapshot_failed")
        attempt.assert_called_once()
        self.assertEqual(self.created(), set())
        summary = self.run_snapshot()
        self.assertEqual(summary["rows"]["forecast.generations"], 0)
        self.assertEqual(summary["rows"]["forecast.candidates"], 0)
        self.assertEqual(self.created(), {self.target})
