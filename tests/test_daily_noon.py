"""Read a synthetic noon D+1 sample and real scores from a disposable Hainan archive only."""

from datetime import date, datetime, timedelta
import json
from unittest.mock import patch

import psycopg

from src import daily, daily_archive, daily_forward, daily_readiness, daily_snapshot, daily_verify
from src.forecast import algorithm_reports, schedule
from src.local_db import read_snapshot
from src.markets import LOCAL
from src.markets.hainan import store, sync
from src.migrations import ensure
from src.modeling import forward_scores, hainan_priority
from src.modeling.forward_archive import Scope
from src.portfolio import rosters
from tests.daily_fixture import DailyArchiveFixture


REVIEW = date(2026, 12, 26)
CUTOFF = datetime(2026, 12, 25, 12, tzinfo=LOCAL)
CHECK = datetime(2026, 12, 28, 10, tzinfo=LOCAL)
METHOD = "weekend_state"
VERSION = "hn_layered_v1+weekend_state_v1"


class NoonReview(DailyArchiveFixture):
    def setUp(self):
        super().setUp()
        self.portfolio = "海南零售"
        self.scope = Scope("hainan", self.portfolio)
        settings = dict(version=schedule.VERSION, cutoff="09:00", portfolios={"hainan": [self.portfolio]})
        self.enterContext(patch.object(schedule, "load_settings", return_value=settings))
        self.enterContext(patch.object(algorithm_reports, "ROOT", self.workspace))
        self.enterContext(patch.object(daily_readiness, "connection", return_value=self.dsn))
        path = self.workspace / "roster.json"
        roster = json.loads(path.read_text())
        roster.update(portfolio=self.portfolio, batch_id="noon")
        roster["records"] = [dict(roster["records"][0], user_code=k, relation_id=k, source_row=str(i),
                                  valid_to="2026-12-27") for i, k in enumerate(("A", "B"), 1)]
        path.write_text(json.dumps(roster))
        rosters.import_roster(self.dsn, path)
        self.write_day(str(REVIEW), "A")
        with patch.object(sync, "datetime") as clock:
            clock.now.return_value = CHECK - timedelta(days=1)
            sync.sync(self.root, self.dsn)
        with psycopg.connect(self.dsn) as conn:
            self.assertRegex(conn.info.dbname, r"^test_hn_sync_[0-9a-f]{32}$")
            ensure(conn, "upstream_data.sync_batches")
            conn.execute("UPDATE portfolio.roster_batches SET imported_at=known_at")
            conn.execute("UPDATE hn_settlement.archive_files SET imported_at=available_at")
        self.home = daily_forward.home(self.workspace)
        self.folder = self.home / "day_ahead" / "2026-12-25"
        self.file = self.home / "report.json"
        with read_snapshot(self.dsn, "hn_settlement") as conn:
            roster = rosters.resolve(conn, "hainan", self.portfolio, REVIEW, CUTOFF, persist=False)
            source = store._snapshot(conn, 1, cutoff=CUTOFF)
            origin = dict(day=str(REVIEW), cutoff=CUTOFF.isoformat(), input_revision=1,
                          roster_version=roster["roster_version"], snapshot_id=source["snapshot_id"])
            self.batch = dict(version=hainan_priority.VERSION, parameters=hainan_priority.PARAMETERS,
                              market="hainan", portfolio=self.portfolio, origin=origin, kind="day_ahead",
                              frozen_at=(CUTOFF + timedelta(minutes=7)).isoformat(), source=source,
                              members=2, missing={}, load_through="2026-12-01", baseline=METHOD,
                              roster_rule="delivery_month_absence_v1", zeroed={}, month_absent=[],
                              methods={METHOD: VERSION}, curves={METHOD: {"A": ["2"]*24, "B": ["3"]*24}})
            forward_scores.save(self.folder / "1.json.gz", self.batch)
            (self.folder / "cutoff").write_text(CUTOFF.isoformat())
            latest = forward_scores.received_source("hainan", conn, CHECK, forecast_scores=True)
            self.row = forward_scores._row(self.home, conn, self.batch, CHECK, latest)
        self.assertEqual((self.row["covered"], self.row["common"], self.row["revision"]), (1, 2, 2))
        self.identifier = self.row["algorithm_ids"][METHOD]
        self.publish(self.row)

    def publish(self, *rows):
        self.file.write_text(json.dumps(dict(version=hainan_priority.VERSION, market="hainan",
            portfolio=self.portfolio, checked_at=CHECK.isoformat(), day_ahead_from="2026-12-23", rows=rows)))

    def plan(self):
        return daily_readiness.inspect_day("plan", market="hainan", portfolio=self.portfolio,
            delivery_date=date(2026, 12, 28), period_end=date(2026, 12, 29), now=CHECK)

    def test_noon_review_keeps_original_scope_and_rechecks_without_rolling_report(self):
        plan = self.plan()
        self.assertEqual(plan["review_algorithm_id"], self.identifier, plan["issues"])
        self.assertEqual(plan["review_cutoff"], CUTOFF.isoformat())
        self.assertEqual(plan["cutoff"], "2026-12-27T09:00:00+08:00")
        self.assertEqual((plan["candidate_id"], plan["adoption"]), (None, "unverified"))
        self.assertEqual(next(p for p in plan["products"] if p["product"] == "review")["readiness"], "ready")
        folder, result = self.deliver("2026-12-28", "2026-12-29")
        self.assertIsNotNone(folder, result)
        self.assertEqual(result["status"], "incomplete")  # No scheduled candidate or later roster.
        check = result["checks"]["review.csv"]
        self.assertEqual((check["common"], check["covered"], check["error_mwh"]), (2, 1, "24.000"))
        text = (folder / "review.csv").read_text(encoding="utf-8-sig")
        for value in ("海南午间 D+1 研究留样（未采用）", "海南分层选日", VERSION, CUTOFF.isoformat(),
                      "评分来源,结算原件", "结算修订,2", "全天,120.000,48.000,24.000,24.000"):
            self.assertIn(value, text)
        self.assertNotIn("海南定时预测", text)
        self.assertNotIn("分时多日加权", text)
        self.assertIn("基础选样中连续三天实绩全零户数,0", text)
        self.assertIn("午间 D+1 研究留样", (folder / "交付摘要.md").read_text())
        self.file.unlink()
        self.assertIsNone(daily_readiness.primary_review(self.portfolio, REVIEW))
        self.assertEqual(daily.recheck(self.dsn, folder, source_root=self.workspace), result)
        (folder / "review.csv").write_text(text.replace("评分来源,结算原件", "评分来源,平台台账"))
        manifest = daily_archive.read(folder, "manifest.json")
        checked = daily._verify(self.dsn, folder, manifest["target"], manifest["issues"])
        self.assertEqual(checked["status"], "failed")

    def test_handover_excludes_manual_previews_advance_and_ambiguous_rows(self):
        previous = REVIEW - timedelta(days=1)
        old = dict(day=str(previous), kind="daily", primary=True, algorithm_ids={"workbench": "old"})
        advance = dict(day=str(REVIEW), kind="advance", primary=False, lead=2)
        path = self.scope.report(self.local / "forecast-validation")
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(dict(market="hainan", portfolio=self.portfolio, rows=[old, advance])))
        self.publish(dict(self.row, day=str(previous)), self.row)
        self.assertEqual(daily_readiness.primary_review(self.portfolio, previous), old)
        self.assertIsNone(daily_readiness.primary_review("其他盘", REVIEW))
        self.assertIsNone(daily_readiness.primary_review(self.portfolio, REVIEW, checked_at=CHECK - timedelta(seconds=1)))
        for overrides in (dict(kind="preview"), dict(kind="daily"), dict(kind="pilot"), dict(lead=2),
                          dict(frozen_at="2026-12-25T12:30:00+08:00"), dict(cutoff="2026-12-25T09:00:00+08:00"),
                          dict(checked_at=(CHECK + timedelta(minutes=1)).isoformat()),
                          dict(methods={METHOD: "unknown"})):
            with self.subTest(overrides=overrides):
                self.publish(dict(self.row, **overrides))
                self.assertIsNone(daily_readiness.primary_review(self.portfolio, REVIEW))
        self.publish(self.row, dict(self.row, covered=0))
        self.assertIsNone(daily_readiness.primary_review(self.portfolio, REVIEW))

    def test_published_snapshot_with_duplicate_id_blocks_only_review(self):
        snapshots = self.home / "report-snapshots"
        snapshots.mkdir()
        (snapshots / "duplicate.json").write_bytes(self.file.read_bytes())
        plan = self.plan()
        self.assertIsNone(plan["review_algorithm_id"])
        self.assertIn("review_source_unavailable", plan["issues"])
        self.assertEqual(next(p for p in plan["products"] if p["product"] == "arrival")["readiness"], "ready")

    def test_ledger_or_wrong_revision_cannot_supply_a_settlement_review(self):
        for changes in (dict(user_hourly_batch=3), dict(revision=None, covered=None, scores={})):
            self.publish(dict(self.row, **changes))
            plan = self.plan()
            self.assertIn("review_source_unavailable", plan["issues"])
            self.assertIsNone(plan["review_algorithm_id"])
            self.assertEqual(plan["review_cutoff"], CUTOFF.isoformat())
        with self.assertRaises(ValueError):
            daily_verify._frozen_algorithm(self.portfolio, REVIEW, self.identifier, 1)
        with self.assertRaises(ValueError):
            daily_verify._frozen_algorithm(self.portfolio, REVIEW, self.identifier, 2, self.workspace,
                                           "2026-12-25T09:00:00+08:00")
        self.publish(dict(self.row, algorithm_ids={METHOD: "AF_hainan_" + "0"*64}))
        plan = self.plan()
        self.assertIsNone(plan["review_algorithm_id"])
        self.assertEqual(next(p for p in plan["products"] if p["product"] == "arrival")["readiness"], "ready")
        self.publish(self.row)
        score_path, = self.scope.scores(self.home, self.row["batch_id"])
        score = self.scope.read_score(score_path, self.row["batch_id"])
        score_path.unlink()
        forward_scores.save(score_path, dict(score, user_hourly_batch=3))
        self.assertIsNone(self.plan()["review_algorithm_id"])
        with self.assertRaises(ValueError):
            daily_verify._frozen_algorithm(self.portfolio, REVIEW, self.identifier, 2)

    def test_snapshot_pins_only_the_unique_scheduled_review_note_and_rejects_duplicate_scores(self):
        preview = dict(self.row, kind="preview", algorithm_ids={METHOD: "AF_hainan_" + "c"*64})
        self.publish(self.row, preview)
        with read_snapshot(self.dsn, "hn_settlement") as conn:
            selection = daily_snapshot._selection(conn, self.portfolio, schedule.load_settings())
        self.assertEqual(selection["notes"], [algorithm_reports._note_key(self.identifier, "review", 2)])
        score_path, = self.scope.scores(self.home, self.row["batch_id"])
        score = self.scope.read_score(score_path, self.row["batch_id"])
        duplicate = score_path.with_name("duplicate.json.gz")
        forward_scores.save(duplicate, score)
        with self.assertRaisesRegex(ValueError, "唯一"):
            daily_verify._frozen_algorithm(self.portfolio, REVIEW, self.identifier, 2)
        self.assertIsNone(self.plan()["review_algorithm_id"])
        duplicate.unlink()
        (self.folder / "cutoff").write_text("2026-12-25T09:00:00+08:00")
        with self.assertRaisesRegex(ValueError, "截止"):
            daily_verify._frozen_algorithm(self.portfolio, REVIEW, self.identifier, 2)
        self.assertIsNone(self.plan()["review_algorithm_id"])
