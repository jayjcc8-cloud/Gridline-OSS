"""Exercise the forecast publication boundaries without a database or HTTP server."""

from argparse import ArgumentParser
from contextlib import nullcontext
from datetime import date, datetime
from unittest import TestCase
from unittest.mock import Mock, call, create_autospec, patch

from src.forecast import candidates, entrypoints, periods
from src.hainan_readiness import SyncRequired, require_synced
from src.versions import fingerprint


DAY = date(2024, 1, 1)
SCOPE = dict(market="hainan", portfolio="海南零售", cutoff=datetime.fromisoformat("2023-12-31T09:00+08:00"))
REQUEST = dict(**SCOPE, delivery_date=DAY, scope="roster", method=candidates.SIMILAR_METHOD)
PERIOD = dict(SCOPE, start_date=date(2023, 12, 29), scope="roster", horizon="multi_day",
              end_date=DAY.replace(day=4), cutoff=datetime.fromisoformat("2023-12-28T09:00+08:00"))


class ForecastSyncTests(TestCase):
    def setUp(self):
        self.enterContext(patch.object(entrypoints, "local_connection", return_value="fixture"))
        self.check = create_autospec(require_synced, side_effect=SyncRequired("请先完成海南同步"))
        for module in (candidates, periods):
            self.enterContext(patch.object(module, "require_synced", self.check))
        self.candidate = self.enterContext(patch.object(candidates, "publish_snapshot"))
        self.period = self.enterContext(patch.object(periods, "publish_snapshot"))

    def test_missing_sync_blocks_forecasts_before_opening_snapshots(self):
        with self.assertRaisesRegex(SyncRequired, "请先完成海南同步"):
            candidates.generate("fixture", **REQUEST)
        with self.assertRaisesRegex(SyncRequired, "请先完成海南同步"):
            periods.generate("fixture", **PERIOD)
        self.candidate.assert_not_called()
        self.period.assert_not_called()

    def test_manual_cli_and_long_periods_use_the_same_check(self):
        parser = ArgumentParser()
        entrypoints.add_commands(parser.add_subparsers(dest="action"))
        command = parser.parse_args(["forecast-generate", "--market", "hainan", "--portfolio", "海南零售",
                                     "--date", DAY.isoformat(), "--cutoff", SCOPE["cutoff"].isoformat(),
                                     "--reference-dates", "2023-12-24"])
        with self.assertRaises(SyncRequired):
            entrypoints.run_command(command)
        for horizon, end in [("monthly", DAY.replace(day=31)), ("annual", DAY.replace(month=12, day=31))]:
            with self.subTest(horizon=horizon):
                with self.assertRaises(SyncRequired):
                    periods.generate("fixture", **(PERIOD | dict(horizon=horizon, start_date=DAY, end_date=end)))
                self.check.assert_called_with("fixture", cutoff=PERIOD["cutoff"], through=end)
        self.candidate.assert_not_called()
        self.period.assert_not_called()

    def test_blocked_retry_can_only_read_the_exact_immutable_receipt(self):
        conn = Mock()
        retry = dict(**REQUEST, request_id="retry")
        row = conn.execute.return_value.fetchone
        receipt = fingerprint(["hainan", "海南零售", DAY.isoformat(), SCOPE["cutoff"].isoformat(),
                               "roster", candidates.SIMILAR_METHOD, {}, None, None, None, None, None, None])
        with (patch.object(candidates, "read_connection", return_value=nullcontext(conn)),
              patch.object(candidates, "begin_snapshot") as begin,
              patch.object(candidates, "table_exists", return_value=True),
              patch.object(candidates, "read_in_snapshot", return_value={"candidate_id": "FC_saved"}) as read):
            row.return_value = (receipt, "FC_saved")
            self.assertEqual(candidates.generate("fixture", **retry), {"candidate_id": "FC_saved"})
            begin.assert_called_once_with(conn, "forecast", read_only=True)
            with self.assertRaises(candidates.ForecastInputsChanged):
                candidates.generate("fixture", **retry, actor="另一操作者")
            row.return_value = None
            with self.assertRaises(SyncRequired):
                candidates.generate("fixture", **retry)
            read.assert_called_once_with(conn, "FC_saved")
        self.candidate.assert_not_called()

    def test_other_markets_and_synced_hainan_reach_the_normal_engines(self):
        for market in ("guangdong", "hainan"):
            if market == "hainan":
                self.check.assert_not_called()
                self.check.side_effect = None
            candidates.generate("fixture", **(REQUEST | dict(market=market)))
            periods.generate("fixture", **(PERIOD | dict(market=market)))
        day = call("fixture", cutoff=SCOPE["cutoff"], through=DAY)
        period = call("fixture", cutoff=PERIOD["cutoff"], through=PERIOD["end_date"])
        self.assertEqual(self.check.call_args_list, [day, period])
        self.assertEqual((self.candidate.call_count, self.period.call_count), (2, 2))
