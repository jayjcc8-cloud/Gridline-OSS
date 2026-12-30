"""Compare the public CLI and historical replay against one disposable Hainan database."""

from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
import json
from unittest.mock import patch

import psycopg

from src import cli, daily, daily_readiness, local_db, recovery
from src.forecast import comparison, decisions
from src.markets.hainan import store, sync
from src.migrations import ensure
from src.versions import fingerprint
from tests.daily_fixture import DailyArchiveFixture


class DailyCommands(DailyArchiveFixture):
    def setUp(self):
        # HTTP tests can run first. Keep their cached routers out of generation and independent replay.
        self.enterContext(patch.dict("sys.modules", dict.fromkeys((
            "fastapi", "starlette", "uvicorn", "src.workbench", "src.forecast.evidence",
            "src.forecast.reference_days", "src.markets.hainan.settlements",
        ))))
        super().setUp()
        self.enterContext(patch.object(daily_readiness, "connection", return_value=self.dsn))
        self.args = ["--portfolio", self.portfolio, "--delivery-date", "2026-12-04", "--period-end", "2026-12-05"]
        self.period_args = ["forecast", "multi-day", "--market", "hainan", *self.args]

    def read_period(self, code):
        with (patch.object(comparison, "ROOT", self.workspace),
              patch.object(local_db, "local_connection", return_value=self.dsn),
              patch.object(comparison, "require_synced", side_effect=AssertionError("不要在断网时重算"))):
            return self.invoke(cli.main, self.period_args, code)

    def _state(self):
        with psycopg.connect(self.dsn) as conn:
            tables = recovery.table_manifest(conn)
        times = {p.relative_to(self.workspace): p.stat().st_mtime_ns for p in self.workspace.rglob("*")}
        return tables, recovery.inventory(self.workspace), times

    def invoke(self, main, argv, expected_code):
        before = self._state()
        with redirect_stdout(StringIO()) as out:
            code = main(argv)
        self.assertEqual(self._state(), before)
        self.assertEqual(code, expected_code, out.getvalue())
        return json.loads(out.getvalue())

    def inspect(self, action, code, *extra):
        report = self.invoke(cli.main, ["daily", action, "--market", "hainan", *self.args, *extra], code)
        self.assertNotIn(str(self.workspace), json.dumps(report, ensure_ascii=False))
        day, = report["days"]
        self.assertEqual(day["status"], report["status"])
        self.assertEqual((day["delivery"], day["adoption"]), ("unverified", "unverified"))
        self.assertEqual(len(day["products"]), 6)
        return day

    def test_pinned_versions_survive_a_new_revision_without_becoming_the_current_bundle(self):
        folder, candidate, review = self.deliver_six()
        self.args += ["--review-date", "2026-12-03", "--review-candidate", review]
        target = json.loads((folder / "manifest.json").read_text())["target"]
        legacy = self.invoke(daily.main, ["--check", *self.args], 2)
        self.assertEqual((legacy["directory"], legacy["status"]), (str(folder), "gaps"))
        self.assertCountEqual(legacy["checked"], daily.PRODUCTS.values())

        # The fixture was imported after the historical cutoff. A valid replay cannot backdate those inputs.
        plan = self.inspect("plan", 2)
        self.assertEqual((plan["readiness"], plan["verification"], plan["archive"]), ("blocked", "unverified", None))
        self.assertIn("roster_receipt_unverified", plan["issues"])
        day = self.inspect("status", 2, "--expect-arrival-date", "2026-12-03")
        self.assertEqual(day["expected_arrival_status"], "received")
        self.assertEqual((day["archive"], day["status"], day["verification"]), (folder.name, "gaps", "gaps"))
        self.assertEqual((day["candidate_id"], day["review_candidate_id"], day["period_id"], day["settlement_revision"]),
                         (candidate, review, target["period_id"], 2))
        self.assertIsNone(day["review_adoption_id"])
        self.assertEqual(day["coverage"]["complete_users"], 1)
        self.assertEqual({p["product"]: p["verification"] for p in day["products"]}, {
            "arrival": "gaps", "anomalies": "gaps", "day_ahead": "gaps", "multi_day": "gaps",
            "forecast": "verified", "review": "gaps",
        })

        self.write_day("2026-12-04", "A")
        sync.sync(self.root, self.dsn)
        latest = self.inspect("status", 1)
        self.assertEqual((latest["settlement_revision"], latest["archive"], latest["period_id"]), (3, None, None))
        self.assertIn("archive_missing", latest["issues"])
        # The late settlement changed the review target. It cannot change the scheduled control.
        frozen = self.read_period(0)
        self.assertEqual((frozen["basis"], frozen["period_id"]), ("frozen_control", target["period_id"]))
        self.assertEqual(self.inspect("status", 2, "--revision", "2", "--expect-arrival-date", "2026-12-03"), day)
        replay = self.invoke(daily.main, ["--verify", str(folder)], 2)
        self.assertEqual((replay["status"], replay["errors"]), ("gaps", []))

    def test_no_archive_does_not_create_an_output_directory(self):
        day = self.inspect("status", 1)
        self.assertEqual((day["status"], day["archive"]), ("incomplete", None))
        self.assertTrue(all("archive_missing" in item["reasons"] for item in day["products"]))
        self.assertFalse((self.local / "daily").exists())

    def test_review_only_reads_the_pinned_ledger_and_its_linked_summary(self):
        _, _, review = self.deliver_six()
        with psycopg.connect(self.dsn) as conn:
            model, = conn.execute("SELECT payload FROM forecast.candidates WHERE candidate_id=%s", (review,)).fetchone()
            model["reference_source"]["origin"]["user_hourly_batches"] = {"2026-12-01": 17}
            pinned = "FC_" + fingerprint(model)
            conn.execute("INSERT INTO forecast.candidates(candidate_id,payload) VALUES (%s,%s)",
                         (pinned, json.dumps(model)))
        self.args += ["--review-date", "2026-12-03", "--review-candidate", pinned]

        def check(expected, trial=None):
            day = self.inspect("plan", 2)  # The forecast roster was imported after the fixture's cutoff.
            self.assertNotIn("database_unavailable", day["issues"])
            self.assertEqual(day["coverage"]["complete_users"], 1)
            self.assertEqual(day["review_candidate_id"], None if trial else pinned)
            self.assertEqual(day["review_adoption_id"], trial)
            by_name = {item["product"]: item["reasons"] for item in day["products"]}
            self.assertEqual(["review_version_unavailable" in by_name[k] for k in ("arrival", "anomalies", "review")],
                             [False, False, expected])

        def insert(batch, dataset, fetched_at):
            with psycopg.connect(self.dsn) as conn:
                ensure(conn, "upstream_data.sync_batches")
                conn.execute("""
                    INSERT INTO upstream_data.sync_batches
                        (id,dataset,endpoint,fetched_at,source_filename,raw_sha256,content_sha256,row_count,
                         date_from,date_to,checks,payload)
                    VALUES (%s,%s,'test',%s,'test',%s,%s,1,'2026-12-01','2026-12-01',
                            '{"unit":"MWh","summary_batch_id":16}','[{}]')
                """, (batch, dataset, fetched_at, fingerprint(batch), fingerprint(batch)))

        check(True)  # No upstream schema yet. The failed read must be isolated in a savepoint.
        insert(17, "user_hourly", "2026-12-02T10:00:00+08:00")
        check(True)  # Missing control totals.
        insert(16, "customer_hourly", "2026-12-02T09:59:59+08:00")
        insert(18, "user_hourly", "2026-12-02T10:00:01+08:00")
        check(False)  # A newer receipt must not replace the one used by this candidate.
        with patch.object(decisions, "draft_weather", return_value=None):
            trial = decisions.confirm(self.dsn, pinned, expected_revision=0, expected_current=None,
                                      request_id="trial", actor="test")["adoption_id"]
        self.assertTrue(trial.startswith("TR_"))
        self.args[-2:] = ["--review-adoption", trial]
        check(False, trial)
        with psycopg.connect(self.dsn) as conn:
            conn.execute("UPDATE forecast.adoptions SET candidate_id=%s WHERE adoption_id=%s", (review, trial))
        check(True, trial)  # A different candidate for the same delivery is not interchangeable.

    def test_full_roster_coverage_from_customer_history_does_not_prove_batch_receipt(self):
        # A is the entire roster. Keep its complete 24-hour supplement distinct from a daily export.
        entries = list(self.original["entries"])
        for day, kind in (("2026-12-02", "customer-history"), ("2026-12-03", "daily-export")):
            file = self.write_day(day, "A")
            if kind == "customer-history":
                file = file.rename(self.root / "supplement.xlsx")
            entries.append({**entries[0], "kind": kind, "archive_path": str(file.relative_to(self.root)),
                            "dates": [[day, day]], "sha256": sha256(file.read_bytes()).hexdigest(),
                            "available_at": day + "T23:59:00+08:00"})
        self.path.write_text(json.dumps({"entries": entries}))
        self.assertEqual(store.import_archive(self.dsn, self.root)["revisions"], 3)
        self.args += ["--review-date", "2026-12-02"]
        for revision, expected, state in ((3, "2026-12-02", "missing"), (3, "2026-12-03", "received"),
                                          (2, "2026-12-03", "missing")):
            with self.subTest(revision=revision, expected=expected):
                day = self.inspect("status", 1, "--revision", str(revision), "--expect-arrival-date", expected)
                self.assertEqual((day["review_date"], day["coverage"]["status"]), ("2026-12-02", "complete"))
                self.assertEqual((day["settlement_revision"], day["expected_arrival_status"]), (revision, state))
                self.assertEqual("expected_arrival_missing" in day["issues"], state == "missing")

    def test_original_and_bundle_tampering_fail_at_different_steps(self):
        folder, _, review = self.deliver_six()
        self.args += ["--review-date", "2026-12-03", "--review-candidate", review]
        original = self.root / json.loads(self.path.read_text())["entries"][-1]["archive_path"]
        content = original.read_bytes()
        original.write_bytes(content + b"!")
        self.assertIn("verification_failed", self.inspect("status", 1)["issues"])
        original.write_bytes(content)
        (folder / "arrival.csv").write_bytes(b"invalid")
        self.assertEqual(self.read_period(2)["errors"], ["archive_invalid"])
        day = self.inspect("status", 1)
        self.assertIn("archive_invalid", day["issues"])
        self.assertEqual((day["status"], day["verification"]), ("failed", "failed"))
