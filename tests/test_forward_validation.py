"""Prospective capture and receipt checks use temporary archives, never the working forecasts."""

import json
import subprocess
import sys
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from decimal import Decimal
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch

from src import update_data
from src.markets import LOCAL, weather_publish
from src.modeling import forward_reports
from src.modeling.forward_archive import Scope, read_batch
from src.modeling import forward_scores as scores
from src.modeling import forward_validation as forward
from src.modeling import load_ml_forward as model


class ForwardValidation(TestCase):
    def setUp(self):
        self.enterContext(patch.object(update_data.primary, "CONFIG", None))
        self.enterContext(patch.object(forward.forecast_load, "batches", return_value={}))
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.day = date(2026, 12, 17)
        self.now = datetime(2026, 12, 16, 15, 14, tzinfo=LOCAL)
        self.origin = {"day": str(self.day), "cutoff": self.now.isoformat()}
        self.source = {
            "snapshot_id": "old",
            "revision": 1,
            "meter_scope": "settlement_user",
            "date_to": "2026-12-12",
            "available_at": self.now.isoformat(),
        }
        self.roster = {"members": ["a", "b"], "roster_version": "day1"}
        self.curves = {
            "similar": {"a": ["10"] * 24, "b": ["11"] * 24},
            "pool": {"a": ["11"] * 24, "b": ["10"] * 24},
        }

    def test_board_uses_only_tomorrows_primary_batch_and_tolerates_broken_report(self):
        folder = self.root / ".local/forecast-validation"
        folder.mkdir(parents=True)
        file = folder / "guangdong.json"

        def status():
            return forward_reports.next_delivery(self.root, "guangdong", self.now.date())

        self.assertIsNone(status())
        file.write_text("{")
        self.assertIn("error", status())
        batch = dict(kind="daily", day=str(self.day), primary=True, through="2026-12-11",
                     input_revision=3, frozen_at=self.now.isoformat(), common=3, roster=5,
                     coverage={"similar": 3}, excluded={"unused": 2})
        rows = [dict(batch, kind="manual"), dict(batch, primary=False), dict(batch, day="2026-12-15")]
        data = dict(market="guangdong", portfolio="test", checked_at=self.now.isoformat(), rows=rows)
        file.write_text(json.dumps(data))
        self.assertNotIn("batch", status())
        rows.append(batch)
        file.write_text(json.dumps(data))
        self.assertEqual(status()["batch"]["common"], 3)
        self.assertNotIn("excluded", status()["batch"])
        file.write_text(json.dumps(dict(data, market="hainan")))
        self.assertIn("error", status())

    def test_full_sync_runs_enabled_validation_even_on_weather_failure(self):
        config = self.root / ".local/forecast-validation/settings.json"
        config.parent.mkdir(parents=True)
        with (
            patch.object(update_data, "ROOT", self.root),
            patch.object(update_data, "sync_settlements"),
            patch.object(weather_publish, "sync_weather") as weather,
            patch.object(update_data.subprocess, "run") as run,
            patch("builtins.print"),
            patch("sys.argv", ["update-data"]),
        ):
            update_data.main()
            run.assert_not_called()
            config.write_text("{}")
            run.return_value.returncode = 0
            with patch("sys.argv", ["update-data", "--only", "weather"]):
                update_data.main()
            run.assert_not_called()
            weather.side_effect = ValueError("weather unavailable")
            with self.assertLogs(update_data.logger, level="ERROR"), self.assertRaises(SystemExit):
                update_data.main()
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0], [sys.executable, "-B", "-u", "-m",
                                                     "src.modeling.forward_validation", "--score-only-market=hainan"])
            self.assertEqual(run.call_args.kwargs["cwd"], self.root)
            self.assertTrue(run.call_args.kwargs["check"])
            self.assertIn("load-ml-sequence", run.call_args.kwargs["env"]["PYTHONPATH"])

    def test_failed_settlement_excludes_that_market(self):
        config = self.root / ".local/forecast-validation/settings.json"
        config.parent.mkdir(parents=True)
        config.write_text("{}")
        with (
            patch.object(update_data, "ROOT", self.root),
            patch.object(update_data, "sync_settlements", side_effect=["ok", ValueError("原件冲突")]),
            patch.object(weather_publish, "sync_weather", return_value={"observations": "ok", "forecasts": "ok"}),
            patch.object(update_data, "_command") as command,
            patch("builtins.print"), patch("sys.argv", ["update-data"]),
            self.assertLogs(update_data.logger, level="ERROR"), self.assertRaises(SystemExit),
        ):
            update_data.main()
        command.assert_called_once_with("forward_validation", "--exclude-market=hainan")
        with patch.object(forward, "capture") as capture, self.assertLogs(forward.logger, level="WARNING"):
            forward.run(self.root, dict(version=forward.VERSION, model=model.VERSION,
                                        portfolios={"hainan": ["海南零售"]}), exclude_markets=["hainan"])
        capture.assert_not_called()

    def test_expired_roster_does_not_roll_forward_into_next_year(self):
        with (
            patch.object(forward, "_clock", return_value=self.now),
            patch.object(forward, "local_connection"),
            patch.object(forward, "read_snapshot", return_value=nullcontext()),
            patch.object(forward.pattern_inputs, "_inputs", return_value=(self.source, {"members": []})),
            self.assertRaisesRegex(forward.NoRosterBaseline, "2027-01-01 没有有效代理用户"),
        ):
            forward.capture(self.root, {}, Scope("guangdong", "广东零售"), date(2027, 1, 1))
        self.assertFalse(list(self.root.rglob("*.gz")))

    def test_hainan_runner_takes_over_new_captures_but_old_scores_continue(self):
        archive = self.root / "forecast-validation"
        archive.mkdir()
        settings = self.root / "hainan-forward/settings.json"
        settings.parent.mkdir()
        settings.write_text("{}")
        with (
            patch.object(forward, "capture") as make,
            patch.object(forward, "read_snapshot", return_value=nullcontext(None)),
            patch.object(forward, "local_connection", return_value=""),
            patch.object(scores, "collect", return_value={"rows": []}) as collect,
        ):
            forward.run(archive, dict(version=forward.VERSION, model=model.VERSION,
                                      first_day="2026-12-17", portfolios={"hainan": ["海南零售"]}))
        make.assert_not_called()
        collect.assert_called_once()
        self.assertTrue(Scope("hainan", "海南零售").report(archive).is_file())

    def test_unsynced_hainan_blocks_new_batches_without_suppressing_scores(self):
        scope = Scope("hainan", "海南零售")
        settings = dict(version=forward.VERSION, model=model.VERSION,
                        first_day=str(self.day), portfolios={"hainan": [scope.portfolio]})
        earlier = self.now - timedelta(hours=1)
        manual = {"payload": {"cutoff": earlier.isoformat()}}
        with (
            patch.object(forward, "_clock", return_value=self.now),
            patch.object(forward, "local_connection", return_value="dsn"),
            patch.object(forward, "require_synced", side_effect=RuntimeError("尚未同步")) as gate,
            patch.object(forward, "read_snapshot", return_value=nullcontext()),
            patch.object(forward.pattern_inputs, "_inputs") as inputs,
            patch.object(scores, "collect", return_value={"rows": []}) as collect,
        ):
            for record in (None, manual):
                with self.assertRaisesRegex(RuntimeError, "尚未同步"):
                    forward.capture(self.root, settings, scope, self.day, record)
                gate.assert_called_once_with("dsn", cutoff=earlier if record else self.now, through=self.day)
                gate.reset_mock()
            with self.assertLogs(forward.logger, level="ERROR"), self.assertRaisesRegex(RuntimeError, "前瞻验证"):
                forward.run(self.root, settings, self.day + timedelta(days=1))
            gate.assert_called_once_with("dsn", cutoff=self.now, through=self.day + timedelta(days=1))
            inputs.assert_not_called()
            collect.assert_called_once()
            self.assertTrue(scope.report(self.root).is_file())
            self.assertFalse(list(self.root.rglob("*.json.gz")))

    def test_cli_score_only_skips_hainan_captures_and_keeps_other_markets(self):
        settings = dict(version=forward.VERSION, model=model.VERSION, first_day=str(self.day),
                        portfolios={"hainan": ["海南零售", "海南其他"], "guangdong": ["广东零售"]})
        (self.root / "settings.json").write_text(json.dumps(settings))
        with (
            patch("sys.argv", ["forward-validation", "--score-only-market=hainan"]),
            patch.object(forward, "HOME", self.root),
            patch.object(forward, "local_connection", return_value="dsn"),
            patch.object(forward, "read_snapshot", return_value=nullcontext()),
            patch.object(forward.selection_replay, "_archive", return_value={}) as manual,
            patch.object(forward, "capture") as capture,
            patch.object(scores, "collect", return_value={"rows": []}) as collect,
        ):
            forward.main()
        self.assertEqual([call.args[2].market for call in capture.call_args_list], ["guangdong"])
        self.assertEqual([call.args[1] for call in manual.call_args_list], ["guangdong"])
        self.assertCountEqual([call.args[3] for call in collect.call_args_list],
                              ["海南零售", "海南其他", "广东零售"])

    def test_clock_alone_is_not_an_input_change(self):
        key = forward.daily_key(self.source, self.roster)
        self.assertEqual(
            key, forward.daily_key(self.source, dict(self.roster, cutoff="later", roster_version="v2"))
        )
        self.assertNotEqual(key, forward.daily_key(dict(self.source, revision=2), self.roster))
        self.assertNotEqual(key, forward.daily_key(self.source, dict(self.roster, members=["a"])))

    def test_profile_failure_leaves_the_original_forecast_frozen(self):
        window = SimpleNamespace(source=self.source, history={}, valid={})
        pack = {"origin": self.origin, "curves": self.curves}
        with (
            patch.object(forward, "_clock", return_value=self.now),
            patch.object(forward, "local_connection"),
            patch.object(forward, "read_snapshot", return_value=nullcontext()),
            patch.object(forward.pattern_inputs, "_inputs", return_value=(self.source, self.roster)),
            patch.object(forward.similar_base, "operational", return_value=(pack, window)) as calculate,
            patch.object(forward, "_curves", return_value=pack),
            patch.object(forward.similar_days, "profile_trial", side_effect=ValueError("画像试验失败")),
            self.assertRaisesRegex(ValueError, "画像试验失败"),
        ):
            forward.capture(self.root, {}, Scope("guangdong", "广东零售"), self.day)
        calculate.assert_called_once()
        original, = self.root.rglob("forecast.json.gz")
        self.assertEqual(forward.load(original)["curves"], self.curves)
        self.assertFalse(list(self.root.rglob("ml.json.gz")))

    def test_retries_keep_first_cutoff_and_new_receipt_gets_new_batch(self):
        def build(_conn, _m, _p, day, cutoff, **options):
            return ({"origin": {"day": str(day), "cutoff": cutoff.isoformat()}}, SimpleNamespace(source=self.source, history={}, valid={}))

        def curves(pack, *_):
            return {**pack, "curves": self.curves}

        def capture():
            forward.capture(self.root, {"models": {}}, Scope("guangdong", "广东零售"), self.day)

        with (
            patch.object(forward, "_clock", side_effect=lambda: self.now),
            patch.object(forward, "local_connection"),
            patch.object(forward, "read_snapshot", return_value=nullcontext()),
            patch.object(forward.pattern_inputs, "_inputs", return_value=(self.source, self.roster)),
            patch.object(forward.similar_base, "operational", side_effect=build) as issued,
            patch.object(forward.similar_days, "profile_trial", return_value={}),
            patch.object(forward, "_curves", side_effect=curves),
            patch.object(
                model,
                "predict",
                side_effect=[
                    ValueError("retry"),
                    {"source": "回退", "curves": {"ml": self.curves["pool"]}},
                    {"source": "回退", "curves": {"ml": self.curves["pool"]}},
                ],
            ),
        ):
            with self.assertRaisesRegex(ValueError, "retry"):
                capture()
            (original,) = self.root.rglob("forecast.json.gz")
            data = original.read_bytes()
            self.now += timedelta(minutes=30)
            capture()
            self.assertEqual(issued.call_args.args[4].isoformat(), self.origin["cutoff"])
            self.assertEqual(original.read_bytes(), data)
            capture()
            self.assertEqual(issued.call_count, 2)
            self.source["revision"] += 1
            capture()
            self.assertEqual(issued.call_args.args[4], self.now)
            self.assertEqual(len(list(self.root.rglob("ml.json.gz"))), 2)
            self.assertEqual(original.read_bytes(), data)

    def test_advance_forecast_leaves_the_automatic_day_ahead_slot_free(self):
        delivery = self.day + timedelta(days=1)

        def build(_conn, _market, _portfolio, day, cutoff, **options):
            return ({"origin": {"day": str(day), "cutoff": cutoff.isoformat()}}, SimpleNamespace(source=self.source, history={}, valid={}))

        with (
            patch.object(forward, "_clock", side_effect=lambda: self.now),
            patch.object(forward, "local_connection"),
            patch.object(forward, "read_snapshot", return_value=nullcontext()),
            patch.object(forward.pattern_inputs, "_inputs", return_value=(self.source, self.roster)),
            patch.object(forward.similar_base, "operational", side_effect=build) as issued,
            patch.object(forward, "_curves", side_effect=lambda pack, *_: dict(pack, kind="daily", curves=self.curves)),
        ):
            forward.capture(self.root, {}, Scope("hainan", "海南零售"), delivery)
            original, = self.root.rglob("forecast.json.gz")
            content = original.read_bytes()
            self.assertEqual(forward.load(original)["kind"], "advance")
            forward.capture(self.root, {}, Scope("hainan", "海南零售"), delivery)
            self.assertEqual(issued.call_count, 1)
            self.now += timedelta(days=1)
            forward.capture(self.root, {}, Scope("hainan", "海南零售"), delivery)
            self.assertEqual(issued.call_count, 2)
            self.assertEqual(original.read_bytes(), content)
            daily, = self.root.rglob("daily-*/forecast.json.gz")
            self.assertEqual(forward.load(daily)["kind"], "daily")

    def test_late_weather_can_complete_a_missing_pool_without_overwriting(self):
        def curves(*_):
            return {"curves": self.curves, "origin": self.origin}

        with (
            patch.object(forward, "_clock", return_value=self.now),
            patch.object(forward, "local_connection"),
            patch.object(forward, "read_snapshot", return_value=nullcontext()),
            patch.object(forward.pattern_inputs, "_inputs", return_value=(self.source, self.roster)),
            patch.object(forward.similar_base, "operational", return_value=({}, SimpleNamespace(source=self.source, history={}, valid={}))),
            patch.object(forward, "_curves", side_effect=curves),
        ):
            pooled = self.curves.pop("pool")
            for _ in range(2):
                forward.capture(self.root, {}, Scope("hainan", "海南零售"), self.day)
            original, = self.root.rglob("forecast.json.gz")
            content = original.read_bytes()
            self.curves["pool"] = pooled
            for _ in range(2):
                forward.capture(self.root, {}, Scope("hainan", "海南零售"), self.day)
            self.assertEqual(len(list(self.root.rglob("forecast.json.gz"))), 2)
            self.assertEqual(original.read_bytes(), content)

    def test_refuse_late_or_modified_forecasts(self):
        path = self.root / "forecast.json.gz"
        with patch.object(forward, "_clock", return_value=self.now + timedelta(days=1)), self.assertRaises(ValueError):
            forward._freeze(path, {"origin": self.origin})
        self.assertFalse(path.exists())
        with patch.object(forward, "_clock", return_value=self.now):
            forward._freeze(path, {"origin": self.origin, "curves": self.curves})
            with self.assertRaises(FileExistsError):
                forward._freeze(path, {"origin": self.origin})
        forward.save(
            path.with_name("ml.json.gz"),
            {"origin": self.origin, "frozen_at": self.now.isoformat(), "baseline": "other"},
        )
        with self.assertRaisesRegex(ValueError, "不匹配"):
            read_batch(path, self.now)

    def test_month_absent_counts_as_coverage_but_cannot_receive_ml_allocation(self):
        batch = {"origin": dict(self.origin, input_revision=1), "frozen_at": self.now.isoformat(),
                 "load_through": "2026-12-12", "kind": "daily", "market": "guangdong", "portfolio": "广东零售",
                 "source": self.source, "members": 3, "missing": {}, "month_absent": ["c"],
                 "curves": {k: {**v, "c": ["0"] * 24} for k, v in self.curves.items()}}
        batch["curves"]["ml"] = dict(batch["curves"]["similar"])
        row = scores._row(self.root, None, batch, self.now, self.source)
        self.assertEqual((row["common"], row["month_absent"], row["zeroed"]), (3, 1, 0))
        self.assertEqual(row["totals"]["ml"], "504")
        batch["curves"]["ml"]["c"] = [0] * 23 + [0.1]
        with self.assertRaisesRegex(ValueError, "交付月无到件"):
            scores._row(self.root, None, batch, self.now, self.source)

    def test_common_customers_absolute_errors_and_strict_threshold(self):
        actual = {"a": [Decimal(10)] * 24, "b": [Decimal(11)] * 24}
        result = scores.compare(self.curves, actual, {})
        self.assertEqual(Decimal(result["pool"]["gross"]), 48)
        self.assertEqual(Decimal(result["pool"]["wape"]), 0)
        self.curves["similar"]["a"] = ["12"] * 6 + ["10"] * 18
        self.curves["pool"]["a"] = ["11"] * 6 + ["8"] * 6 + ["10"] * 12
        result = scores.compare(self.curves, {"a": actual["a"]}, {"b": "缺段"})
        self.assertEqual(result["pool"]["added"], [6])
        self.assertEqual(result["pool"]["resolved"], [0])
        self.assertEqual(result["pool"]["worst"]["start"], 6)
        self.assertEqual(result["pool"]["blocks"][0]["wape"], "10")
        with self.assertRaisesRegex(ValueError, "精确覆盖"):
            scores.compare(self.curves, {"a": actual["a"]}, {})
        zero = scores.compare(self.curves, {"a": [Decimal(0)] * 24}, {"b": "缺段"})
        self.assertIsNone(zero["pool"]["wape"])
        self.assertIsNone(zero["pool"]["blocks"][1]["over"])

    def test_algorithm_reports_follow_frozen_cohort_and_latest_receipt(self):
        from src.forecast import algorithm_reports as reports, candidates, report_notes

        archive = self.root / ".local/forecast-validation"
        archive.mkdir(parents=True)
        data = dict(market="guangdong", portfolio="广东零售", names=scores.NAMES)
        batch = dict(origin=dict(self.origin, input_revision=1), frozen_at=self.now.isoformat(),
                     market="guangdong", portfolio="广东零售", load_through="2026-12-12", kind="daily",
                     source=self.source, members=3, missing={"no-forecast": "缺样"}, curves=self.curves)
        row = scores._row(archive, None, batch, self.now, self.source)
        identifier = row["algorithm_ids"]["pool"]
        self.assertNotIn("no-forecast", json.dumps(row))
        self.assertNotEqual(identifier, row["algorithm_ids"]["similar"])
        self.assertEqual(row["hourly"]["pool"], ["21"] * 24)
        self.assertEqual(row["totals"]["pool"], "504")
        self.enterContext(patch.object(reports, "ROOT", self.root))
        self.enterContext(patch.object(reports, "report_weather_days",
                                      return_value=dict(target=None, observed=None, references=[], retrospective_weight_at=None)))
        self.enterContext(patch.object(report_notes, "read", return_value={"note": None}))

        def read(kind):
            (archive / "guangdong.json").write_text(json.dumps(dict(data, rows=[row])))
            return reports.daily(None, identifier, kind)

        pending = read("review")
        self.assertIsNone(pending["settled"])
        self.assertIn("全天,504.000,,,,", reports.csv_text(pending))
        forecast = read("forecast")
        self.assertEqual(forecast["total_mwh"], "504")
        self.assertEqual(forecast["note_model"]["sections"][0]["label"], "预测依据")
        self.assertIn(scores.NAMES["similar"] + " MWh", reports.csv_text(forecast))
        with self.assertRaises(candidates.VersionNotFound):
            reports.daily(None, identifier.replace("guangdong", "hainan"), "forecast")
        self.assertNotEqual(reports.note_key(identifier, "forecast", None), reports.note_key(identifier, "review", None))
        actual = {"a": [Decimal("10")] * 24}
        row.update(status="incomplete", revision=2, covered=1,
                   scores=scores.compare(self.curves, actual, {"b": "缺段"}))
        partial = read("review")
        self.assertEqual(partial["total_mwh"], "504")
        self.assertEqual(partial["note_model"]["title"], "复盘分析")
        result = partial["settled"]
        self.assertEqual((result["users"], result["total_forecast_mwh"], result["total_actual_mwh"],
                          result["total_error_mwh"]), (1, "264", "240", "24"))
        self.assertEqual(result["rates"], ["10"] * 24)
        self.assertEqual(result["bands"], ["within_10"] * 24)
        self.assertIn("全天,504.000,264.000,240.000,24.000,10", reports.csv_text(partial))
        previous = reports.note_key(identifier, "review", 2)
        actual["b"] = [Decimal("11")] * 24
        row.update(status="scored", revision=3, covered=2, scores=scores.compare(self.curves, actual, {}))
        self.assertEqual(read("review")["settled"]["total_error_mwh"], "0")
        self.assertNotEqual(previous, reports.note_key(identifier, "review", 3))
        with self.assertRaises(report_notes.NoteChanged):
            reports.note_key(identifier, "review", 2)
        self.assertIsNone(read("forecast")["settled"])
        self.assertEqual(read("forecast")["forecast"], ["21"] * 24)

    def test_weighted_reports_use_workbench_once_and_preserve_research_links(self):
        from src.forecast import algorithm_reports as reports, report_notes

        archive = self.root / ".local/forecast-validation"
        archive.mkdir(parents=True)
        batch = dict(origin=dict(self.origin, input_revision=1), frozen_at=self.now.isoformat(),
                     market="guangdong", portfolio="广东零售", load_through="2026-12-12", kind="daily",
                     source=self.source, members=2, missing={}, curves=self.curves)
        prior = scores._row(archive, None, batch, self.now, self.source)
        self.assertEqual(forward_reports.report_ids(prior), prior["algorithm_ids"])
        self.curves["workbench"] = {"a": ["0"] * 24, "b": ["10"] * 24}
        batch["zeroed"] = {"a": []}
        row = scores._row(archive, None, batch, self.now, self.source)
        ids = row["algorithm_ids"]
        self.assertEqual(forward_reports.report_ids(row), {k: ids[k] for k in ("similar", "workbench")})
        (archive / "guangdong.json").write_text(json.dumps(dict(
            market="guangdong", portfolio="广东零售", names=scores.NAMES, rows=[row])))
        self.enterContext(patch.object(reports, "ROOT", self.root))
        self.enterContext(patch.object(reports, "report_weather_days", return_value=dict(
            target=None, observed=None, references=[], retrospective_weight_at=None)))
        self.enterContext(patch.object(report_notes, "read", side_effect=lambda _, key: {"note": key}))

        baseline = reports.daily(None, ids["similar"], "forecast")
        self.assertEqual(list(baseline["peers"]), ["workbench"])
        self.assertEqual(baseline["peers"]["workbench"]["total_mwh"], "240")
        self.assertEqual(reports.csv_text(baseline).count("分时多日加权"), 1)
        for kind in ("forecast", "review"):
            current = reports.daily(None, ids["workbench"], kind)
            original = reports.daily(None, ids["pool"], kind)
            self.assertEqual((current["name"], current["zeroed"]), ("分时多日加权", 1))
            self.assertEqual((current["month_absent"], current["recent_zero"]), (0, 1))
            self.assertEqual((current["total_mwh"], original["total_mwh"]), ("240", "504"))
            self.assertIn("研究", original["name"])
            self.assertNotEqual(current["note"], original["note"])
            for report in (current, original):
                self.assertEqual(list(report["peers"]), ["similar"] if kind == "forecast" else [])

    def test_first_receipt_partial_then_corrected_and_unchanged(self):
        batch = {
            "origin": self.origin,
            "source": self.source,
            "market": "guangdong",
            "portfolio": "广东零售",
            "kind": "daily",
            "frozen_at": self.now.isoformat(),
            "curves": self.curves,
        }
        start = self.now + timedelta(days=5)
        latest = dict(self.source, revision=3, date_to=str(self.day))
        a, b = [Decimal(10)] * 24, [Decimal(11)] * 24
        missing = (self.source, {}, {"a": "未到件", "b": "未到件"})
        first = (dict(latest, revision=2), {"a": a}, {"b": "缺段"})
        final = (latest, {"a": a, "b": b}, {})
        later = start + timedelta(hours=1)

        def settle(at, previous=None):
            return scores._settle(self.root, None, batch, {"a", "b"}, at, latest, previous)

        with (
            patch.object(
                scores, "receipt_times", return_value=[start, later, later + timedelta(minutes=5)]
            ) as times,
            patch.object(scores.similar_pairs, "received_labels", side_effect=[missing, first, final]) as get,
        ):
            self.assertFalse(settle(self.now + timedelta(days=1)))
            get.assert_not_called()
            result = settle(later + timedelta(hours=2))
            self.assertEqual((result["status"], result["covered"], result["revisions"]), ("scored", 2, 2))
            self.assertEqual(settle(later + timedelta(hours=3), result)["revisions"], 2)
            times.assert_called_once()
        first_path, last_path = sorted(self.root.rglob("*.json.gz"))
        self.assertEqual(forward.load(first_path)["issues"], {"b": "缺段"})
        self.assertEqual(forward.load(last_path)["covered"], 2)
        latest["revision"] += 1
        with (
            patch.object(scores, "receipt_times", return_value=[later + timedelta(hours=4)]),
            patch.object(scores.similar_pairs, "received_labels", return_value=final),
        ):
            self.assertEqual(settle(later + timedelta(hours=4), result)["revisions"], 2)

    def test_latest_batch_only_energy_weighted_wape_and_partial_separation(self):
        def row(day, hour, energy, error, kind="daily", status="scored"):
            metric = {
                "absolute": str(error),
                "energy": str(energy),
                "saved": "0",
                "gross": str(error),
                "over": [],
                "added": [],
                "resolved": [],
            }
            return {
                "day": day,
                "cutoff": hour,
                "kind": kind,
                "lead": 1,
                "period": "其他",
                "gap": 5,
                "branch": None,
                "status": status,
                "coverage": {"similar": 1},
                "scores": {"similar": metric},
            }

        rows = [
            row("a", "07", 1, 5),
            row("a", "11", 10, 2),
            row("a", "17", 1, 8, "manual"),
            row("b", "10", 90, 1),
            row("c", "12", 100, 2, status="incomplete"),
            row("c", "18", 5, 7, "prior"),
            row("d", "17", 20, 3, "advance"),
        ]
        main, partial = scores.summarize(rows)
        self.assertEqual((main["days"], main["wape"]), (2, "3"))
        self.assertEqual((partial["days"], partial["wape"]), (1, "2"))
        self.assertFalse(rows[0]["primary"])
        self.assertFalse(rows[-1]["primary"])
        rows[3]["roster_rule"] = "delivery_month_absence_v1"
        self.assertEqual(len(scores.summarize(rows)), 3)
        del rows[3]["roster_rule"]
        rows[3]["methods"] = {"ml": model.PREDICTION_VERSION}
        self.assertEqual(len(scores.summarize(rows)), 3)
        del rows[3]["methods"]
        rows[1].update(status="pending", scores={})
        self.assertEqual(scores.summarize(rows)[0]["days"], 1)

    def test_zero_persistence_uses_raw_consecutive_days_and_visible_labels(self):
        zero = model.zero
        days = [self.day - i * timedelta(days=1) for i in range(7)]
        raw = {d: {"amounts": [0] * 24} for d in days}
        dates = {"a": list(map(str, reversed(days[:3])))}

        def groups():
            return zero.groups({"a": raw}, {"a": set(raw)}, self.day, dates)

        from src.forecast.recent_load import recent_zero_dates

        for values in ([0] * 23, [0] * 23 + [None], [1, -1] + [0] * 22, [0] * 24):
            raw[days[1]]["amounts"] = values
            recent = recent_zero_dates({d: row["amounts"] for d, row in raw.items()}, self.day)
            if values == [0] * 24:
                self.assertEqual(recent, list(reversed(days[:3])))
                self.assertEqual(groups(), {"a": "7+"})
            else:
                self.assertEqual(recent, [])
                with self.assertRaisesRegex(ValueError, "全零证据"):
                    groups()
        raw[days[3]]["sample_changes"] = ["filled"]
        self.assertEqual(groups(), {"a": "3-6"})
        del raw[days[1]]
        with self.assertRaisesRegex(ValueError, "全零证据"):
            groups()
        records = [{"reading_date": d, "user_code": u, "amounts": [0] * 24}
                   for d in days for u in ("a", "no_target")]
        target = self.day + timedelta(days=6)
        records.append({"reading_date": target, "user_code": "a", "amounts": [1] * 24})
        with patch.object(zero.inputs, "observed_rows", return_value=records):
            labels = list(zero.observations([target], 6))
        self.assertEqual(labels, [(target, "7+", False)])
        self.assertEqual(zero.fit(labels, self.day)["7+"]["samples"], 0)
        with self.assertRaisesRegex(ValueError, "训练日"):
            zero.calibrate([str(target)], 5, self.day)

    @skipUnless(find_spec("numpy"), "offline environment")
    def test_zero_classifier_learns_resumptions_and_respects_allocation_locks(self):
        import numpy as np

        zero = model.zero
        users = ["short", "long", "leader", "signed", "normal", "locked"]
        bands = {"short": "3-6", "long": "7+", "leader": "7+", "signed": "7+"}
        values = np.repeat(np.array([[2.], [1.], [8.], [4.], [7.], [3.]]), 24, axis=1)
        values[3, 0] = -1
        protected = np.array([u == "leader" for u in users])
        locked = np.zeros_like(values, dtype=bool)
        locked[-1] = True

        def infer(n):
            rows = [(self.day, "3-6", False)] * 20 + [(self.day, "7+", True)] * n
            return zero.allocate(values, users, protected, locked, bands, zero.fit(rows, self.day))

        self.assertEqual(infer(13)[1]["applied"], [])
        result, audit = infer(14)
        self.assertEqual(audit["applied"], ["long"])
        np.testing.assert_array_equal(result[1], np.zeros(24))
        np.testing.assert_array_equal(result[[0, 2, 3, 5]], values[[0, 2, 3, 5]])
        np.testing.assert_allclose(result.sum(0), values.sum(0))
        locked[4, 1] = True
        result, audit = infer(14)
        self.assertEqual(audit["fallback"], "无可分配户")
        np.testing.assert_array_equal(result, values)

    @skipUnless(all(find_spec(k) for k in ("numpy", "torch", "sklearn")), "offline environment")
    def test_ml_inference_uses_frozen_state_and_checks_history(self):
        import numpy as np
        import torch

        torch.set_num_threads(1)
        anchor = np.array([[3.0] * 24, [2.0] * 24, [1.0] * 24])
        seq = np.ones((3, 8, 24))
        data = {"base": anchor, "seq": seq, "scale": np.ones(3), "profile": np.ones((3, 5)), "temp": np.ones(4)}
        _, c = model.sequence.features(data, anchor)
        net = model.sequence.network(c.shape[1])
        state = {k: np.zeros_like(v.numpy()) for k, v in net.state_dict().items()}
        info = {
            "lag": 4,
            "kind": "工",
            "source": "回退",
            "period": "其他",
            "day": str(self.day),
            "end": "2026-12-12",
        }
        users, protected = ["a", "b", "c"], np.array([True, False, False])
        history = {"end": info["end"], "details": {u: {"weights": [{"2026-12-08": 1}]} for u in users}}
        x = model.risk.design(info, anchor, anchor, seq, protected, data["temp"])
        state.update(
            version=model.VERSION,
            lag=4,
            days=np.array([model.LAST] * 15),
            dates=[model.LAST],
            weather=[np.zeros((4, 5))],
            kinds=["工"],
            ratios=[np.zeros((3, 4))],
            users=np.array(users),
            features=[x] * 15,
            over=np.ones((15, 4), bool),
            gaps=np.ones((15, 4)) * 0.03,
        )

        def infer():
            return model._infer(state, info, users, data, protected, anchor, anchor[::-1], history, {})

        result = infer()
        self.assertEqual(result["rates"], [0.01] * 4)
        self.assertEqual(result["curves"]["ml"]["a"], [3.0] * 24)
        self.assertNotEqual(result["curves"]["round27"]["b"], result["curves"]["round16"]["b"])
        self.assertAlmostEqual(sum(r[0] for r in result["curves"]["round27"].values()), 6)
        info["end"] = "2026-11-18"
        with self.assertRaisesRegex(ValueError, "训练窗口"):
            infer()
