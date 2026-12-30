"""End-to-end orchestration boundaries with synthetic inputs and no production writer."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from datetime import date, datetime
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from psycopg.conninfo import conninfo_to_dict, make_conninfo

from src import daily, daily_readiness, daily_archive
from src.versions import fingerprint


PILOT = "gridline_daily_pilot_20251227_1030"
DAY = date(2025, 12, 28)
SLOT = "2025-12-27T10:00:00+08:00"
PAST = "2025-12-19T22:07:10+08:00"


def arguments(*extra):
    return daily.parser().parse_args(["--portfolio", "测试盘", "--delivery-date", str(DAY), *extra])


class LocalCollection(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        (self.root / ".local").mkdir()
        self.enterContext(patch.object(daily, "ROOT", self.root))
        self.enterContext(patch.dict("os.environ", {"PGHOSTADDR": "", "PGSERVICE": ""}))
        self.primary = self.enterContext(patch.object(daily.primary, "local_business", return_value=True))
        self.dsn = make_conninfo(host="127.0.0.1", port=daily.runtime.db_port, dbname="gridline_business")
        self.local = self.enterContext(patch.object(daily_readiness, "local_connection", return_value=self.dsn))
        connect = self.enterContext(patch.object(daily.psycopg, "connect", side_effect=AssertionError("unexpected DB")))
        self.addCleanup(connect.assert_not_called)

    def test_collect_hainan_rejects_other_databases_and_dates_before_inspection(self):
        self.primary.return_value = False
        with self.assertRaisesRegex(daily.DeliveryError, "本机业务库"):
            daily.collect_hainan(self.dsn, DAY)
        self.local.assert_not_called()
        self.primary.return_value = True
        with self.assertRaisesRegex(daily.DeliveryError, "同一本机业务库"):
            daily.collect_hainan(make_conninfo(self.dsn, dbname=PILOT), DAY)
        for change in (dict(dbname="workbench"), dict(host="other.invalid"), dict(port=1),
                       dict(service="redirected"), dict(hostaddr="127.0.0.2")):
            self.local.return_value = make_conninfo(self.dsn, **change)
            with self.subTest(change=change), self.assertRaisesRegex(daily.DeliveryError, "本机数据库端口"):
                daily.collect_hainan(self.local.return_value, DAY)
        for stamp in (str(DAY), datetime.fromisoformat(SLOT), None):
            with self.subTest(stamp=stamp), self.assertRaisesRegex(daily.DeliveryError, "交割日日期"):
                daily.collect_hainan(self.dsn, stamp)
        self.assertFalse(list((self.root / ".local").iterdir()))

    def test_latest_cannot_cross_midnight_or_reuse_a_scheduled_receipt(self):
        cutoff = datetime.fromisoformat(SLOT)
        with (patch.object(daily, "datetime", wraps=datetime) as clock,
              patch.object(daily, "_checked_hainan") as inspect):
            clock.now.return_value = datetime.fromisoformat("2025-12-28T00:00:01+08:00")
            with self.assertRaises(daily.DeliveryError):
                daily.collect_hainan(self.dsn, DAY, latest_cutoff=cutoff)
            clock.now.return_value = cutoff
            with self.assertRaises(daily.DeliveryError):
                daily.collect_hainan(self.dsn, DAY, latest_cutoff=cutoff, scheduled=(cutoff, "FC_saved"))
            inspect.assert_not_called()

    def test_collect_hainan_keeps_disabled_retail_slot_blocked_without_generation(self):
        settings = dict(cutoff="10:00", portfolios={"hainan": ["另一盘"]})
        with (patch.object(daily.schedule, "load_settings", return_value=settings),
              patch.object(daily, "run") as generate):
            day = daily.collect_hainan(self.dsn, DAY)
        generate.assert_not_called()
        self.assertEqual((day["status"], day["issues"]), ("blocked", ["portfolio_disabled"]))
        self.assertEqual(len(day["products"]), 6)
        self.assertIsNone(day["archive"])
        self.assertFalse(daily.hainan_output().exists())


class DailySelection(TestCase):
    def setUp(self):
        self.conn = Mock()
        self.conn.execute.return_value.fetchone.return_value = {"candidate_id": "FC_saved"}
        self.enterContext(patch.object(daily, "read_snapshot", return_value=nullcontext(self.conn)))
        settings = {"cutoff": "10:00", "portfolios": {"hainan": ["测试盘"]}}
        self.enterContext(patch.object(daily.schedule, "load_settings", return_value=settings))
        source = {"revision": 164, "received_dates": [DAY, date(2025, 12, 16), date(2025, 12, 20)]}
        self.enterContext(patch.object(daily.store, "monitor_source", return_value=(source, None, None)))
        self.row = {"primary": True, "kind": "daily", "day": "2025-12-20", "cutoff": PAST, "revision": 164,
                    "covered": 2, "scores": {"workbench": {"hours": []}}, "algorithm_ids": {"workbench": "AF_main"}}
        self.report = self.enterContext(patch.object(daily_readiness.forward_reports, "published",
                                                    return_value={"rows": [self.row]}))

    def plan(self, *params):
        return daily._plan("read", arguments("--generate-period", *params))

    def test_review_without_a_sample_uses_the_old_clock_for_its_own_day(self):
        settings = {"portfolios": {"hainan": ["测试盘"]}, "cutoff": "09:00",
                    "cutoff_through": {"2025-12-26": "10:00"}}
        with patch.object(daily.schedule, "load_settings", return_value=settings):
            target = self.plan()
        self.report.return_value = None
        self.assertTrue(daily_readiness.review_source("read", target)[1])
        self.assertEqual(target["cutoff"], "2025-12-27T09:00:00+08:00")
        self.assertEqual(target["review_cutoff"], "2025-12-19T10:00:00+08:00")
        self.assertIn("20251227T0100Z", self.conn.execute.call_args.args[1][0])

    def test_only_scheduled_generation_and_latest_pre_delivery_settlement(self):
        target = self.plan()
        self.assertEqual((target["cutoff"], target["period_end"], target["candidate_id"]),
                         (SLOT, "2026-01-03", "FC_saved"))
        request, actor = self.conn.execute.call_args.args[1]
        self.assertIn("hainan:测试盘:2025-12-28:20251227T0200Z", request)
        self.assertEqual(actor, daily.schedule.ACTOR)
        self.assertEqual(target["review_date"], "2025-12-20")
        self.assertEqual(daily_readiness.review_source("read", target), (None, None))
        self.assertEqual((target["review_cutoff"], target["review_algorithm_id"]), (PAST, "AF_main"))

    def test_read_only_cannot_fall_through_to_write_or_substitute_versions(self):
        for params in (("--period-id", " "), ("--generate-period", "--review-adoption", " "),
                       ("--generate-period", "--period-end", "2025-12-28"),
                       ("--generate-period", "--review-date", str(DAY)),
                       ("--generate-period", "--portfolio", "其他盘")):
            with self.subTest(params=params), self.assertRaises(ValueError):
                daily._plan("read", arguments(*params))
        target = self.plan("--review-candidate", "FC_other")
        with patch.object(daily.daily_forecasts, "read_snapshot", side_effect=ValueError("不匹配")), \
                self.assertRaisesRegex(ValueError, "不匹配"):
            daily_readiness.review_source("read", target)
        self.report.assert_not_called()

    def test_explicit_adoption_keeps_its_own_roster_and_cutoff(self):
        target = self.plan("--review-adoption", "TR_saved", "--review-date", "2025-12-16")
        frozen = {"roster_version": "R", "cutoff": "2025-12-15T04:00:00Z"}
        with patch.object(daily.daily_forecasts, "read_snapshot", return_value=frozen) as read:
            self.assertEqual(daily_readiness.review_source("read", target), ("R", None))
            read.assert_called_once_with("read", "hainan", "测试盘", date(2025, 12, 16), None, "TR_saved")
        self.assertEqual(target["review_cutoff"], frozen["cutoff"])
        self.report.assert_not_called()

    def test_unscored_sample_keeps_original_cutoff_without_claiming_review(self):
        for delta in ({"revision": 163}, {"user_hourly_batch": 13}, {"scores": {}},
                      {"covered": 0}, {"algorithm_ids": {"pool": "other"}}):
            with self.subTest(delta=delta):
                self.report.return_value = {"rows": [{**self.row, **delta}]}
                target = self.plan()
                self.assertTrue(daily_readiness.review_source("read", target)[1])
                self.assertNotIn("review_algorithm_id", target)
                self.assertEqual(target["review_cutoff"], PAST)
        for rows in ([], [self.row, self.row], [{**self.row, "primary": False}]):
            self.report.return_value = {"rows": rows}
            target = self.plan()
            self.assertTrue(daily_readiness.review_source("read", target)[1])
            self.assertEqual(target["review_cutoff"], "2025-12-19T10:00:00+08:00")
        self.report.return_value = {"rows": [{**self.row, "cutoff": SLOT}]}
        with self.assertRaisesRegex(ValueError, "截止"):
            daily_readiness.review_source("read", self.plan())

    def test_each_roster_boundary_including_expiry_and_conflict(self):
        valid = {"members": ["A"], "conflicts": {}}
        changes = {DAY: valid, date(2026, 1, 1): {**valid, "members": []},
                   date(2026, 1, 3): {**valid, "conflicts": {"A": "overlap"}}, date(2026, 1, 4): valid}
        with patch.object(daily.rosters, "resolve_span", return_value=changes) as resolve:
            missing = daily._missing_rosters("read", market="hainan", portfolio="测试盘", start_date=DAY,
                                            end_date=date(2026, 1, 5), cutoff=datetime.fromisoformat(SLOT))
        self.assertEqual(missing, ["2026-01-01", "2026-01-02", "2026-01-03"])
        self.assertFalse(resolve.call_args.kwargs["persist"])

    def test_missing_period_candidate_and_score_do_not_destroy_actuals(self):
        self.conn.execute.return_value.fetchone.return_value = None
        self.row.update(covered=0, scores={})
        with (TemporaryDirectory() as folder,
              patch.object(daily.daily_actuals, "build_actuals", return_value=({}, {})) as actuals,
              patch.object(daily, "_missing_rosters", return_value=["2026-01-01"]),
              patch.object(daily.periods, "generate") as save,
              patch.object(daily.daily_forecasts, "algorithm_review") as review):
            issues, report = daily._generate("write", "read", self.plan(), Path(folder))
            self.assertEqual(set(issues), {"multi_day.json", "day_ahead.json", "forecast.csv", "review.csv"})
            self.assertEqual({p.name for p in Path(folder).iterdir()}, {"arrival.json", "anomalies.json"})
            self.assertEqual(actuals.call_args.kwargs["cutoff"], datetime.fromisoformat(PAST))
            self.assertIsNone(report)
            save.assert_not_called()
            review.assert_not_called()

    def test_ledger_only_day_is_pending_not_a_day_with_no_anomalies(self):
        arrival = dict(summary=dict(expected_users=2, missing_hours=48, status="no_data"),
                       settlement_revision=42, trial=True,
                       ledger={"status": "no_common_users", "received_users": 1})
        target = self.plan()
        issues = {name: "待核" for name in ("review.csv", "day_ahead.json", "forecast.csv", "multi_day.json")}
        with TemporaryDirectory() as folder:
            path = Path(folder)
            daily._write(path / "arrival.json", arrival)
            daily._write(path / "anomalies.json", {})
            daily._summary(path, target, issues, None, {"status": "incomplete", "errors": []}, PILOT)
            note = (path / "交付摘要.md").read_text()
        self.assertIn("尚无当日整批实绩", note)
        self.assertIn("台账已到 1 户", note)
        self.assertIn("待实绩到件", note)
        self.assertNotIn("偏高", note)

    def test_no_reference_is_a_gap_but_not_unexpected_failure(self):
        self.conn.execute.return_value.fetchone.return_value = None
        self.report.return_value = None
        wrapped = ValueError("假期无参考日")
        wrapped.__cause__ = daily.NoReference("calendar", "未核实日历")
        with (TemporaryDirectory() as folder,
              patch.object(daily.daily_actuals, "build_actuals", return_value=({}, {})),
              patch.object(daily, "_missing_rosters", return_value=[]),
              patch.object(daily.periods, "generate", side_effect=[wrapped, ValueError("存储异常")])):
            issues, _ = daily._generate("write", "read", self.plan(), Path(folder))
            self.assertEqual(issues["multi_day.json"], "假期无参考日")
            with self.assertRaisesRegex(ValueError, "存储异常"):
                daily._generate("write", "read", self.plan(), Path(folder))

    def test_read_only_check_finds_failure_to_start_even_without_a_directory(self):
        with TemporaryDirectory() as temp, patch.object(daily.periods, "generate") as write:
            output = Path(temp).resolve() / "absent"
            path, result = daily.check("read", arguments("--check"), output)
            self.assertIsNone(path)
            self.assertEqual(result["unavailable"], sorted(daily.PRODUCTS))
            self.assertFalse(output.exists())
            future = arguments("--check", "--delivery-date", "9999-01-01")
            self.assertEqual(daily.check("read", future, output)[1]["status"], "pending")
            write.assert_not_called()

    def test_check_rejects_mixed_periods_revisions_and_portfolios(self):
        target = self.plan()
        daily_readiness.review_source("read", target)
        args = arguments("--check")
        with TemporaryDirectory() as folder, patch.object(daily, "recheck") as verify:
            root = Path(folder).resolve()

            def save(i, **overrides):
                saved = {**target, "period_id": "PF_1", **overrides}
                manifest = {"target": saved, "pilot_db": None, "backend": str(i)}
                bundle = root / f"{DAY}-{fingerprint(manifest)[:16]}"
                bundle.mkdir()
                daily._write(bundle / "manifest.json", dict(manifest, created_at=SLOT))
                return bundle

            save(1, portfolio="另一盘")
            save(2, settlement_revision=163)
            save(3, period_end="2025-12-31")
            save(4, review_algorithm_id="other")
            save(5, cutoff=PAST)
            self.assertIsNone(daily.check("read", args, root)[0])
            verify.assert_not_called()
            expected = save(6)
            self.assertEqual(daily.check("read", args, root)[0], expected)
            verify.assert_called_once_with("read", expected, None)


class DailyArchive(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.output = self.root / "daily"
        self.args = arguments("--period-id", "PF_saved", "--pilot-db", PILOT)
        self.enterContext(patch.object(daily, "_plan", side_effect=lambda dsn, args: {
            "delivery_date": str(DAY), "portfolio": args.portfolio, "period_id": args.period_id}))
        self.enterContext(patch.object(daily_readiness, "review_source"))
        self.version = self.enterContext(patch.object(daily, "backend_version", return_value="source"))
        self.enterContext(patch.object(daily, "_generate", side_effect=self.generate))
        views = {name.replace(".json", ".csv"): 1 for name in daily.PRODUCTS if name.endswith(".json")}
        self.enterContext(patch.object(daily.daily_tables, "tables", return_value=views))
        self.enterContext(patch.object(daily, "_summary"))
        self.result = {"delivery": "unverified", "status": "gaps", "errors": [],
                       "checks": {k: {} for k in daily.PRODUCTS}}
        self.check = self.enterContext(patch.object(daily.daily_verify, "verify", return_value=self.result))

    @staticmethod
    def generate(dsn, read, target, directory):
        for name in (*daily.PRODUCTS, "交付摘要.md"):
            (directory / name).write_text("original")
            if name.endswith(".json"):
                (directory / name.replace(".json", ".csv")).write_text("original")
        return {}, None

    def build(self, **overrides):
        args = type(self.args)(**{**vars(self.args), **overrides})
        return daily.run("dbname=test", args, self.output)[0]

    @staticmethod
    def change_manifest(path, *, legacy=False, **changes):
        manifest = json.loads((path / "manifest.json").read_text())
        manifest.update(changes)
        if legacy:
            manifest.pop("sequence")
            manifest.pop("archive_version")
        included = {k: v for k, v in manifest.items() if not legacy or k != "created_at"}
        folder = path.rename(path.with_name(daily_archive._name(included)))
        daily._write(folder / "manifest.json", manifest)
        return folder

    def selected(self):
        args = arguments("--check", "--pilot-db", PILOT)
        return daily.check("read", args, self.output)[0]

    def test_unverified_generation_never_publishes_or_replaces_a_package(self):
        good = self.build()
        self.check.return_value = dict(self.result, status="failed", errors=["逐户时段与原件不符"])
        path, result = daily.run("dbname=test", self.args, self.output)
        self.assertIsNone(path)
        self.assertEqual(result["errors"], ["逐户时段与原件不符"])
        self.assertEqual([p for p in self.output.iterdir() if p.is_dir()], [good])

    def test_time_edit_cannot_promote_an_old_package(self):
        first = self.build()
        self.version.return_value = "next"
        second = self.build()
        self.assertEqual(self.selected(), second)
        file = first / "manifest.json"
        original = json.loads(file.read_text())
        for created in ("2099-01-01T00:00:00+08:00", "2025-12-28T03:00:00+08:00",
                        "2025-12-28T03:00:00", "invalid", None):
            with self.subTest(created=created):
                daily._write(file, dict(original, created_at=created))
                with self.assertRaises(ValueError):
                    self.selected()
                with self.assertRaises(ValueError):
                    daily.recheck("read", first, PILOT)

    def test_changed_scope_cannot_hide_a_newer_package_and_select_an_older_one(self):
        self.build()
        newest = self.build(period_id="PF_second")
        path = newest / "manifest.json"
        record = json.loads(path.read_text())
        self.assertEqual(self.selected(), newest)
        for change in ({"pilot_db": None}, {"target": {}},
                       {"target": {**record["target"], "settlement_revision": 163}}):
            with self.subTest(field=next(iter(change))):
                daily._write(path, {**record, **change})
                with self.assertRaisesRegex(ValueError, "范围"):
                    self.selected()
                with self.assertRaisesRegex(ValueError, "范围"):
                    self.build(period_id="PF_third")
        daily._write(path, record)
        self.assertEqual(self.selected(), newest)

    def test_retry_and_concurrent_writers_preserve_publication_order(self):
        first = self.build()
        self.version.return_value = "second"
        with ThreadPoolExecutor(max_workers=4) as pool:
            attempts = list(pool.map(lambda _: self.build(), range(4)))
        self.assertEqual(len(set(attempts)), 1)
        self.assertNotEqual(first, attempts[0])
        self.version.return_value = "source"
        self.assertEqual(self.build(), first)
        self.assertEqual(self.selected(), attempts[0])
        self.assertEqual(sorted(json.loads((p / "manifest.json").read_text())["sequence"]
                                for p in self.output.iterdir() if p.is_dir()), [1, 2])

    def test_legacy_replay_never_uses_the_unprotected_clock_to_choose(self):
        old = self.change_manifest(self.build(), legacy=True, created_at=PAST)
        self.assertEqual(self.build(), old)
        self.assertEqual(self.selected(), old)
        other = self.change_manifest(self.build(period_id="PF_other"), legacy=True, created_at=SLOT)
        with self.assertRaisesRegex(ValueError, "旧归档"):
            self.selected()
        for path in old, other:
            self.assertEqual(daily.recheck("read", path, PILOT), self.result)
        sealed = self.build(period_id="PF_sealed")
        self.assertEqual(self.selected(), sealed)
        self.assertEqual(daily_archive.validate(sealed, PILOT)["sequence"], 1)
        file = old / "manifest.json"
        record = json.loads(file.read_text())
        for invalid in ("2025-12-27T03:00:00", "2100-01-01T00:00:00Z", "not-a-stamp"):
            daily._write(file, dict(record, created_at=invalid))
            with self.assertRaisesRegex(ValueError, "归档时间"):
                daily.recheck("read", old, PILOT)

    def test_same_clock_distinct_writers_and_wrong_scope_do_not_compete(self):
        with patch.object(daily_archive, "_now", return_value=datetime.fromisoformat(SLOT)):
            with ThreadPoolExecutor(max_workers=4) as pool:
                saved = list(pool.map(lambda i: self.build(period_id=f"PF_{i}"), range(4)))
            order = {daily_archive.validate(path, PILOT)["sequence"]: path for path in saved}
            self.assertEqual(set(order), {1, 2, 3, 4})
            self.assertEqual(self.selected(), order[4])
        for unrelated in (self.build(pilot_db=None), self.build(portfolio="另一个盘")):
            file = unrelated / "manifest.json"
            record = json.loads(file.read_text())
            self.assertEqual(record["sequence"], 1)
            daily._write(file, dict(record, created_at="invalid"))
        self.assertEqual(self.selected(), order[4])
        with patch.object(daily_archive, "_now", return_value=datetime.fromisoformat(PAST)):
            with self.assertRaisesRegex(ValueError, "时间"):
                self.build(period_id="PF_after_rollback")
        self.assertEqual(self.selected(), order[4])

    def test_conflicting_order_and_decreasing_times_do_not_fall_back(self):
        with patch.object(daily_archive, "_now", return_value=datetime.fromisoformat(SLOT)):
            self.build()
            second = self.build(period_id="PF_second")
        second = self.change_manifest(second, sequence=1)
        with self.assertRaisesRegex(ValueError, "冲突"):
            self.selected()
        self.change_manifest(second, sequence=2, created_at=PAST)
        with self.assertRaisesRegex(ValueError, "冲突"):
            self.selected()

    def test_restore_can_supply_an_isolated_source_root_but_manifest_cannot(self):
        path = self.build()
        restored = self.root / "restore"
        self.assertEqual(daily.recheck("read", path, PILOT, source_root=restored), self.result)
        self.assertEqual(self.check.call_args.kwargs["source_root"], restored)
        target = daily_archive.validate(path, PILOT)["target"]
        self.check.reset_mock()
        for key in ("dsn", "directory", "source_root", "unavailable"):
            path = self.change_manifest(path, target={**target, key: "untrusted"})
            with self.assertRaisesRegex(ValueError, "未知业务参数"):
                daily.recheck("read", path, PILOT)
        self.check.assert_not_called()

    def test_unknown_format_and_false_success_are_rejected(self):
        path = self.change_manifest(self.build(), archive_version=3)
        with self.assertRaisesRegex(ValueError, "版本"):
            daily_archive.validate(path, PILOT)
        path = self.change_manifest(path, archive_version=2, sequence=True)
        with self.assertRaisesRegex(ValueError, "发布顺序"):
            daily_archive.validate(path, PILOT)
        for delta in (dict(status="failed"), dict(errors=["核对失败"]), dict(delivery="delivered"),
                      dict(unavailable=["review.csv"]), dict(checks={"day_ahead.json": {}})):
            with self.subTest(delta=delta):
                self.check.return_value = dict(self.result, **delta)
                if delta.get("status") == "failed":
                    self.assertIsNone(self.build())
                else:
                    with self.assertRaisesRegex(ValueError, "归档"):
                        self.build()
        self.assertEqual([p for p in self.output.iterdir() if p.is_dir()], [path])

    def test_retry_reuses_original_and_verification_never_changes_it(self):
        path = self.build()
        original = (path / "manifest.json").read_bytes()
        self.assertEqual(self.build(), path)
        self.assertEqual(original, (path / "manifest.json").read_bytes())
        self.assertIn("default_transaction_read_only=on", conninfo_to_dict(self.check.call_args.args[0])["options"])
        self.assertEqual(daily.recheck("read", path, PILOT), self.result)
        self.assertEqual(json.loads(original)["delivery"], "unverified")
        with self.assertRaisesRegex(ValueError, "隔离库"):
            daily.recheck("read", path)
        self.check.return_value = dict(self.result, status="verified")
        with self.assertRaisesRegex(ValueError, "重新核验结果"):
            daily.recheck("read", path, PILOT)

    def test_tampering_stops_reverification_and_overwrite(self):
        path = self.build()
        report = path / "forecast.csv"
        report.write_text("other")
        with self.assertRaisesRegex(ValueError, "归档摘要"):
            daily.recheck("read", path, PILOT)
        with self.assertRaisesRegex(ValueError, "拒绝覆盖"):
            self.build()
        self.assertEqual(report.read_text(), "other")
        self.assertEqual([p for p in self.output.iterdir() if p.is_dir()], [path])

    def test_output_destination_and_files_must_not_be_symlinks(self):
        self.output.symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "符号链接"):
            self.build()
        self.output.unlink()
        path = self.build()
        real = path.rename(self.root / "original")
        path.symlink_to(real, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "符号链接"):
            self.build()
        path.unlink()
        real.rename(path)
        (path / "review.csv").unlink()
        (path / "review.csv").symlink_to(path / "forecast.csv")
        with self.assertRaisesRegex(ValueError, "普通文件"):
            daily.recheck("read", path, PILOT)

    def test_cli_refuses_cloud_and_dsn_overrides(self):
        with patch.object(daily_readiness, "local_connection", return_value="dbname=local") as connect:
            with patch.object(daily.primary, "CONFIG", {"business_database": "cloud"}):
                with self.assertRaisesRegex(ValueError, "云端"):
                    daily_readiness.connection(None)
            with patch.object(daily.primary, "CONFIG", None):
                for name in ("", "gridline_business", PILOT + " host=other"):
                    with self.assertRaisesRegex(ValueError, "隔离库"):
                        daily_readiness.connection(name)
                connect.assert_not_called()
                self.assertEqual(conninfo_to_dict(daily_readiness.connection(PILOT))["dbname"], PILOT)

    def test_verify_only_uses_saved_target_and_exit_codes(self):
        argv = ["--verify", "bundle", "--pilot-db", PILOT]
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            daily.main([*argv, "--review-date", "2025-12-15"])
        with (patch.object(daily_readiness, "connection", return_value="dbname=test"), patch.object(daily, "check_write_paths"),
              patch.object(daily, "recheck") as check, patch.object(daily, "run") as run, redirect_stdout(StringIO())):
            for status, code in (("gaps", 2), ("incomplete", 1), ("failed", 1), ("verified", 0)):
                check.return_value = dict(self.result, status=status)
                self.assertEqual(daily.main(argv), code)
            self.assertIn("default_transaction_read_only=on", conninfo_to_dict(check.call_args.args[0])["options"])
            self.assertEqual(check.call_args.kwargs, {"source_root": daily.ROOT})
            run.assert_not_called()

    def test_cli_failure_does_not_echo_private_rows_or_allow_abbreviated_writes(self):
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            daily.main(["--gen"])
        for error in (ValueError("private-row"), daily.psycopg.Error("private-row"), KeyError("private-row")):
            stream = StringIO()
            with patch.object(daily, "_execute", side_effect=error), redirect_stdout(stream):
                self.assertEqual(daily.main(["--check"]), 1)
            self.assertNotIn("private-row", stream.getvalue())
            self.assertEqual(json.loads(stream.getvalue())["status"], "failed")
