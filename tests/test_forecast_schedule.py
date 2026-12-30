from contextlib import redirect_stdout
from datetime import date, datetime
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from src import cloud_sync, update_data
from src.forecast import schedule
from src.forecast.schedule import __main__ as schedule_cli


SETTINGS = {
    "version": schedule.VERSION,
    "cutoff": "10:00",
    "portfolios": {"guangdong": ["广东零售"], "hainan": ["海南零售"]},
}


class ForecastScheduleTests(TestCase):
    def test_manual_cli_synchronizes_before_generating_and_keeps_stdout_json(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.object(schedule_cli, "ROOT", root))
        self.enterContext(patch.object(update_data, "ROOT", root))
        self.enterContext(patch.object(update_data.primary, "CONFIG", {"business_database": "gridline_business"}))
        self.enterContext(patch.object(schedule, "local_connection", return_value="test-dsn"))
        self.enterContext(patch.object(update_data, "local_connection", return_value="test-dsn"))
        readiness = self.enterContext(patch.object(update_data, "require_synced", return_value={"ledger_days": 4}))
        self.enterContext(patch("sys.argv", ["forecast-schedule"]))
        clock = self.enterContext(patch.object(schedule_cli, "datetime", wraps=datetime))
        schedule.enable(root, SETTINGS["portfolios"])
        events = []

        def invoke(expected):
            stream = StringIO()
            with redirect_stdout(stream):
                self.assertEqual(schedule_cli.main(), expected)
            return json.loads(stream.getvalue())

        def refresh(market, product):
            print("同步内部消息，不可混入回执")
            events.append((market, product))

        def generate(dsn, **kwargs):
            events.append((kwargs["market"], "generate"))
            return {"candidate_id": "FC_test"}

        self.enterContext(patch.object(update_data, "_refresh", side_effect=refresh))
        self.enterContext(patch.object(schedule.candidates, "generate", side_effect=generate))
        pull = self.enterContext(patch.object(cloud_sync, "pull", side_effect=lambda: events.append("receive")))
        clock.now.return_value = datetime.fromisoformat("2026-12-28T10:59:59+08:00")
        self.assertEqual(invoke(0)["status"], "idle")
        self.assertEqual(events, [])
        clock.now.return_value = datetime.fromisoformat("2026-12-28T11:00:00+08:00")
        self.assertEqual(invoke(0)["status"], "completed")
        readiness.assert_called_once_with("test-dsn", through=None)
        self.assertEqual(events[0], "receive")
        self.assertCountEqual(events[1:-2], [(m, stage) for m in SETTINGS["portfolios"]
                                             for stage in ("settlements", "observations", "forecasts")])
        self.assertEqual(events[-2:], [("guangdong", "generate"), ("hainan", "generate")])
        events.clear()
        pull.side_effect = RuntimeError("接收失败")
        with self.assertLogs(update_data.logger, level="ERROR"):
            failed = invoke(1)
        self.assertEqual(failed["failed_steps"], ["cloud-sync"])
        readiness.assert_called_once()
        self.assertEqual(failed["results"], [])
        self.assertFalse(any(action == "generate" for market, action in events))

    def test_change_applies_by_business_day_without_moving_earlier_receipts(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        schedule.enable(root, SETTINGS["portfolios"], "10:00")
        now = datetime.fromisoformat("2026-12-28T08:57:00+08:00")
        schedule.set_cutoff(root, "09:00", now=now)
        changed = schedule.load_settings(root)
        self.assertEqual(changed["portfolios"], SETTINGS["portfolios"])
        self.assertEqual(changed["cutoff"], "09:00")
        self.assertEqual(changed["cutoff_through"], {"2026-12-27": "10:00"})
        self.assertIsNone(schedule.due_slot(changed, now))
        old = datetime.fromisoformat("2026-12-27T10:07:00+08:00")
        self.assertEqual(schedule.due_slot(changed, old), schedule.due_slot(SETTINGS, old))
        with patch.object(schedule.candidates, "generate", return_value={"candidate_id": "FC_test"}) as gen:
            for stamp in ("2026-12-28T01:00:00+00:00", "2026-12-28T10:07:00+08:00"):
                schedule.run_due("dsn", changed, now=datetime.fromisoformat(stamp))
            calls = [call.kwargs for call in gen.call_args_list]
            self.assertEqual(len(calls), 4)
            self.assertEqual(calls[:2], calls[2:])
            self.assertEqual(calls[0]["delivery_date"], date(2026, 12, 29))
            self.assertIn("20261228T0100Z", calls[0]["request_id"])

    def test_change_after_either_cutoff_preserves_today_and_tomorrow_uses_new_time(self):
        for clock, stamp in [("09:00", "09:00"), ("11:00", "10:00"), ("09:00", "10:07")]:
            with self.subTest(clock=clock, stamp=stamp), TemporaryDirectory() as tmp:
                root = Path(tmp)
                schedule.enable(root, SETTINGS["portfolios"], "10:00")
                now = datetime.fromisoformat(f"2026-12-28T{stamp}:00+08:00")
                changed = schedule.set_cutoff(root, clock, now=now)
                self.assertEqual(schedule.due_slot(changed, now), schedule.due_slot(SETTINGS, now))
                self.assertEqual(schedule.cutoff_at(changed, date(2026, 12, 29)).strftime("%H:%M"), clock)
                if stamp == "09:00":
                    idle = schedule.run_due("dsn", changed, now=now)
                    self.assertEqual((idle["status"], idle["cutoff"]), ("idle", "10:00"))
                with patch.object(schedule, "_write_settings") as write:
                    self.assertEqual(schedule.set_cutoff(root, clock, now=now), changed)
                    write.assert_not_called()

    def test_repeated_edits_keep_all_earlier_cutoffs_and_reject_invalid_clock(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        schedule.enable(root, SETTINGS["portfolios"], "10:00")
        now = datetime.fromisoformat("2026-12-28T08:00:00+08:00")
        for clock in ("09:30", "09:00"):
            schedule.set_cutoff(root, clock, now=now)
        changed = schedule.set_cutoff(root, "08:30", now=now.replace(day=30))
        self.assertEqual(changed["cutoff_through"], {"2026-12-27": "10:00", "2026-12-29": "09:00"})
        for day, expected in [(27, "10:00"), (28, "09:00"), (29, "09:00"), (30, "08:30")]:
            self.assertEqual(schedule.cutoff_at(changed, date(2026, 12, day)).strftime("%H:%M"), expected)
        with self.assertRaises(ValueError):
            schedule.set_cutoff(root, "24:00", now=now.replace(day=30))
        self.assertEqual(schedule.load_settings(root), changed)

    def test_due_slot_waits_for_the_local_cutoff_and_targets_the_next_day(self):
        with patch.object(schedule.candidates, "generate") as generate:
            early = schedule.run_due(
                "dsn", SETTINGS, now=datetime.fromisoformat("2026-12-25T09:59:00+08:00"),
            )
        self.assertEqual(early["status"], "idle")
        self.assertIsNone(early["delivery_date"])
        generate.assert_not_called()

        with patch.object(schedule.candidates, "generate", return_value={"candidate_id": "FC_test"}) as generate:
            due = schedule.run_due(
                "dsn", SETTINGS, now=datetime.fromisoformat("2026-12-25T10:07:00+08:00"),
            )
        self.assertEqual(due["status"], "completed")
        self.assertEqual(due["delivery_date"], "2026-12-26")
        self.assertEqual(due["cutoff"], "2026-12-25T02:00:00+00:00")
        self.assertEqual(generate.call_count, 2)
        first = generate.call_args_list[0].kwargs
        self.assertEqual(first["delivery_date"].isoformat(), "2026-12-26")
        self.assertEqual(first["cutoff"].isoformat(), "2026-12-25T02:00:00+00:00")
        self.assertEqual(first["method"], schedule.candidates.SIMILAR_METHOD)
        self.assertEqual(first["actor"], schedule.ACTOR)
        self.assertEqual(first["scope"], "roster")
        self.assertIn("guangdong", first["request_id"])

    def test_retry_reuses_the_same_generation_request(self):
        calls = []

        def generate(dsn, **kwargs):
            calls.append(kwargs)
            return {"candidate_id": "FC_" + kwargs["market"]}

        with patch.object(schedule.candidates, "generate", side_effect=generate):
            first = schedule.run_due(
                "dsn", SETTINGS, now=datetime.fromisoformat("2026-12-25T10:07:00+08:00"),
            )
            second = schedule.run_due(
                "dsn", SETTINGS, now=datetime.fromisoformat("2026-12-25T10:37:00+08:00"),
            )
        self.assertEqual(first["status"], "completed")
        self.assertEqual(second["status"], "completed")
        self.assertEqual([call["request_id"] for call in calls[:2]],
                         [call["request_id"] for call in calls[2:]])

    def test_failed_market_does_not_block_another_market_or_excluded_settlement(self):
        def generate(dsn, **kwargs):
            if kwargs["market"] == "guangdong":
                raise ValueError("缺少可用天气")
            return {"candidate_id": "FC_hainan"}

        with patch.object(schedule.candidates, "generate", side_effect=generate):
            partial = schedule.run_due(
                "dsn", SETTINGS, now=datetime.fromisoformat("2026-12-25T10:07:00+08:00"),
            )
            excluded = schedule.run_due(
                "dsn", SETTINGS, now=datetime.fromisoformat("2026-12-25T10:37:00+08:00"),
                exclude_markets={"guangdong"},
            )
        by_market = {item["market"]: item for item in partial["results"]}
        self.assertEqual(partial["status"], "partial")
        self.assertEqual(by_market["guangdong"]["status"], "failed")
        self.assertIn("缺少可用天气", by_market["guangdong"]["error"])
        self.assertEqual(by_market["hainan"]["status"], "completed")
        skipped = {item["market"]: item for item in excluded["results"]}
        self.assertEqual(skipped["guangdong"]["status"], "skipped")
        self.assertEqual(skipped["hainan"]["status"], "completed")

    def test_all_markets_excluded_leaves_no_evidence_of_daily_generation(self):
        # A completed scheduling pass alone cannot establish that a candidate or bundle exists.
        with patch.object(schedule.candidates, "generate") as generate:
            result = schedule.run_due(
                "dsn", SETTINGS, now=datetime.fromisoformat("2026-12-25T10:07:00+08:00"),
                exclude_markets={"guangdong", "hainan"},
            )
        self.assertCountEqual([(item["market"], item["status"]) for item in result["results"]],
                              [("guangdong", "skipped"), ("hainan", "skipped")])
        self.assertFalse(any(item.get("candidate_id") for item in result["results"]))
        generate.assert_not_called()

    def test_enable_writes_a_private_config_once(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        document = schedule.enable(root, SETTINGS["portfolios"])
        self.assertEqual(document, dict(SETTINGS, cutoff="11:00"))
        self.assertEqual(schedule.load_settings(root), document)
        self.assertEqual(schedule.settings_path(root).stat().st_mode & 0o777, 0o600)
        with self.assertRaises(FileExistsError):
            schedule.enable(root, SETTINGS["portfolios"])

    def test_settings_reject_unknown_markets_and_duplicate_or_incomplete_entries(self):
        invalid = [
            {**SETTINGS, "version": "old"},
            {**SETTINGS, "extra": True},
            {**SETTINGS, "sync_configured_only": "false"},
            {**SETTINGS, "archive_hainan_daily": 1},
            {**SETTINGS, "archive_hainan_daily": True, "portfolios": {"hainan": ["其他"]}},
            {**SETTINGS, "cutoff_through": []},
            {**SETTINGS, "cutoff_through": {"20261228": "10:00"}},
            {**SETTINGS, "cutoff_through": {"2026-12-28": "25:00"}},
            {**SETTINGS, "portfolios": {}},
            {**SETTINGS, "portfolios": {"unknown": ["盘"]}},
            {**SETTINGS, "portfolios": {"hainan": []}},
            {**SETTINGS, "portfolios": {"hainan": ["海南零售", "海南零售"]}},
            {**SETTINGS, "portfolios": {"hainan": [" 海南零售"]}},
        ]
        for document in invalid:
            with self.subTest(document=document), self.assertRaises(ValueError):
                schedule.validate_settings(document)
