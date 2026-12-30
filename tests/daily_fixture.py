"""One synthetic Hainan archive shared by recovery and read-only command tests."""

from datetime import datetime
import json
from unittest.mock import patch

import psycopg

from src import daily, daily_readiness, daily_forecasts, daily_verify
from src.forecast import schedule, similar
from src.markets.hainan import store, sync, weather_comparison
from src.migrations import ensure
from src.portfolio.rosters import import_roster
from tests.test_hainan_sync import HainanArchiveFixture


class DailyArchiveFixture(HainanArchiveFixture):
    def setUp(self):
        super().setUp()
        self.local = self.workspace / ".local"
        self.portfolio = "恢复测试"
        self.settings = schedule.enable(self.workspace, {"hainan": [self.portfolio]}, "10:00")
        self.enterContext(patch.object(schedule, "SETTINGS", schedule.settings_path(self.workspace)))
        for module in (daily, daily_forecasts, daily_readiness, daily_verify):
            self.enterContext(patch.object(module, "ROOT", self.workspace))
        self.enterContext(patch.object(store, "ARCHIVE", self.root))
        self.enterContext(patch.object(weather_comparison, "ARCHIVE_DIR",
                                       self.workspace / "private-data/hainan/weather/database"))
        roster = dict(market="hainan", portfolio=self.portfolio, kind="baseline", batch_id="A",
                      baseline_date="2026-11-01", known_at="2026-11-01T09:00:00+08:00",
                      evidence="测试", known_at_evidence="测试",
                      records=[dict(user_code="A", relation_id="A", scope=store.METER_SCOPE, version=1,
                                    source_row="1", valid_from="2026-11-01", valid_to="2026-12-06")])
        path = self.workspace / "roster.json"
        path.write_text(json.dumps(roster))
        import_roster(self.dsn, path)
        with psycopg.connect(self.dsn) as conn:
            ensure(conn, "forecast.candidates")
            ensure(conn, "forecast.generations")

    def deliver(self, day, end, *extra):
        args = daily.parser().parse_args(["--generate-period", "--delivery-date", day, "--period-end", end,
                                          "--portfolio", self.portfolio, *extra])
        return daily.run(self.dsn, args, self.local / "daily")

    def deliver_six(self):
        # Fix only the model's output. Save real candidates, two-day interval, reports and receipts.
        def model(conn, market, portfolio, day, cutoff, roster, method, *, max_gap_days=None):
            source = store._snapshot(conn, 1, cutoff=cutoff)
            refs = ["2026-12-01"]
            user = dict(user_code="A", meter_scope=store.METER_SCOPE, gap=None,
                        reference_dates=refs, values=["1"] * 24, rejected_dates=[])
            origin = dict(day=str(day), cutoff=cutoff.isoformat(), snapshot_id=source["snapshot_id"],
                          input_revision=1, roster_version=roster["roster_version"])
            plan = dict(load_through=refs[0], zeroed=0, month_absent=[], segments=[dict(classes={}, fallback=1)])
            return source, {}, [user], dict(reference_window_dates=refs, day_type="工作日", similar_days=plan,
                                            reference_source=dict(origin=origin))

        with patch.object(similar, "select", model):
            receipts = [schedule.run_due(self.dsn, self.settings, now=datetime.fromisoformat(stamp))
                        for stamp in ("2026-12-02T10:00:00+08:00", "2026-12-03T10:00:00+08:00")]
            self.assertEqual([r["status"] for r in receipts], ["completed", "completed"])
            self.write_day("2026-12-03", "A")
            sync.sync(self.root, self.dsn)
            review = receipts[0]["results"][0]["candidate_id"]
            folder, result = self.deliver("2026-12-04", "2026-12-05", "--review-candidate", review)
        self.assertEqual((result["status"], result["errors"]), ("gaps", []))
        self.assertEqual(result["checks"].keys(), daily.PRODUCTS.keys())
        return folder, receipts[1]["results"][0]["candidate_id"], review
