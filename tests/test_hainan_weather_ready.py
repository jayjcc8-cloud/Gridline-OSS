"""Publication checks run without a collector, weather writer or business database."""

from datetime import UTC, datetime, timedelta
import gzip
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import psycopg

from src.markets.hainan_weather_ready import require_published
from src.markets.weather_publish import PENDING


class HainanWeatherReady(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        (self.root / "database").mkdir()
        self.now = datetime(2026, 12, 28, 1, tzinfo=UTC)
        acquired = self.now - timedelta(hours=1)
        self.rows = [
            (9, "forecasts", "older", acquired - timedelta(hours=6), "2026-12-27T12:00:00+00:00"),
            (7, "forecasts", "newer", acquired, "2026-12-27T18:00:00+00:00"),
            (6, "observations", "observed", acquired, "2026-12-27"),
            (2, "observations", "legacy", acquired - timedelta(days=1), "2026-12-26"),
        ]
        self.conn = Mock()
        self.conn.execute.return_value.fetchall.return_value = self.rows
        self.state = dict(observations="2026-12-27", observations_batch_id=6, observations_published_ids=[2, 6],
                          forecasts="2026-12-27T18:00:00+00:00", forecasts_batch_id=9, forecasts_published_ids=[7, 9])
        self.write_state()
        self.receipts = {}
        for product in ("observations", "forecasts"):
            name = f"weather_{product}.csv.gz"
            (self.root / "database" / name).write_bytes(gzip.compress(b"source_version\n"))
            batches = [dict(id=i, source_version=v, acquired_at=a.isoformat())
                       for i, p, v, a, _ in self.rows if p == product and i != 2]
            info = dict(products=[name], received_at=self.now.isoformat(), batches=batches)
            path = self.root / "acquisitions" / f"weather-{product}" / "receipt.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(info))
            self.receipts[product] = path, info

    def write_state(self):
        (self.root / "sync-state.json").write_text(json.dumps(self.state))

    def blocked(self):
        with self.assertRaisesRegex(ValueError, "^海南气象批次或本机发布回执未通过核验$"):
            require_published(self.conn, self.root, self.now)

    def test_out_of_order_replay_and_legacy_history(self):
        self.assertEqual(require_published(self.conn, self.root, self.now), {"observations": 6, "forecasts": 7})
        self.assertIn("upstream_data.weather_batches", self.conn.execute.call_args.args[0])

    def test_missing_old_batch_cannot_hide_behind_cursor(self):
        for published in ([6], [2, 6, 6], [2, 6, 99], None):
            self.state["observations_published_ids"] = published
            self.write_state()
            self.blocked()

    def test_latest_receipt_must_identify_the_exact_batch_and_local_arrival(self):
        path, receipt = self.receipts["forecasts"]
        older, latest = receipt["batches"]
        for wrong in (dict(latest, id=3), dict(latest, source_version="private-data"),
                      dict(latest, acquired_at=self.now.isoformat())):
            path.write_text(json.dumps(dict(receipt, batches=[older, wrong])))
            self.blocked()
        for delta in (-2, 1):
            path.write_text(json.dumps(dict(receipt, received_at=(self.now + timedelta(hours=delta)).isoformat())))
            self.blocked()
        path.unlink()
        self.blocked()

    def test_missing_table_or_product_is_not_success(self):
        self.rows[:] = [row for row in self.rows if row[1] == "observations"]
        self.blocked()
        self.conn.execute.side_effect = psycopg.errors.UndefinedTable("private-data")
        self.blocked()

    def test_missing_file_interrupted_publication_and_bad_state(self):
        pending = self.root / PENDING
        pending.mkdir()
        self.blocked()
        pending.rmdir()
        self.state["observations"] = "2026-12-26"
        self.write_state()
        self.blocked()
        self.state["observations"] = "2026-12-27"
        self.write_state()
        (self.root / "database/weather_observations.csv.gz").unlink()
        self.blocked()

    def test_racing_publication_cannot_pass_a_mixed_snapshot(self):
        with patch("src.markets.hainan_weather_ready.file_identity", side_effect=[(1,), (2,)]):
            self.blocked()

    def test_unchanged_observations_must_reach_yesterday_in_beijing(self):
        self.now += timedelta(days=1)
        self.blocked()

    def test_previous_complete_run_may_be_used_but_not_a_stale_or_future_issue(self):
        # Beijing midnight on the previous day is the collector's oldest allowed issue.
        self.rows.pop(0)
        self.state.update(forecasts_published_ids=[7], forecasts_batch_id=7)
        path, info = self.receipts["forecasts"]
        path.write_text(json.dumps(dict(info, batches=info["batches"][1:])))
        for issue in ("2026-12-26T16:00:00+00:00", "2026-12-26T15:59:59+00:00", "2026-12-28T01:00:00+00:00"):
            self.rows[0] = (*self.rows[0][:4], issue)
            self.state["forecasts"] = issue
            self.write_state()
            if issue == "2026-12-26T16:00:00+00:00":
                self.assertEqual(require_published(self.conn, self.root, self.now)["forecasts"], 7)
            else:
                self.blocked()
