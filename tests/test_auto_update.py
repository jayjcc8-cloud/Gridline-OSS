"""Exercise the launch agent CLI without contacting launchd or reading a business database."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
import json
import os
from pathlib import Path
import plistlib
from runpy import run_path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "auto-update"
SUCCESS = "\tstate = not running\n\truns = 2\n\tlast exit code = 0"
RUN = "a" * 32
COMPLETED = f"开始同步 {RUN}\nprivate-log\n结束同步 {RUN} · 0 项失败\n"


class AgentStatus(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.python = self.root / ".venv/bin/python"
        self.python.parent.mkdir(parents=True)
        with patch.object(sys, "path", sys.path.copy()):
            self.main = run_path(str(SCRIPT))["main"]
        self.main.__globals__["ROOT"] = self.root
        self.now = datetime(2026, 12, 27, 12, 21, 10).astimezone()
        clock = Mock(wraps=datetime)
        clock.now.return_value = self.now
        self.main.__globals__["datetime"] = clock

    def write(self, name, text, when=None):
        path = self.root / ".local" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        stamp = (when or self.now).timestamp()
        os.utime(path, (stamp, stamp))
        return path

    def sync(self, *, batches=0, received=None, failed=False):
        self.write("primary-db/replication.json", json.dumps({
            "failed": failed, "received_at": (received or self.now).isoformat(),
        }))
        self.write("cloud-sync.log", str(dict(sync_batches=batches, sync_checks=4, weather_batches=0)))

    def backup(self, checked, age, text=""):
        self.write("primary-db/backup.json", json.dumps({
            "captured_at": (checked - age).isoformat(), "verified_at": (checked - age + timedelta(seconds=5)).isoformat(),
            "identifier": "b" * 64,
        }))
        self.write("cloud-backup.log", text, checked)

    def cli(self, lines, *, action="status", job="data-sync", loaded=True):
        output = StringIO()
        info = subprocess.CompletedProcess([], 0 if loaded else 113, lines, "private-error")
        with patch.object(sys, "argv", [str(SCRIPT), action, "--job", job]), \
                patch.object(sys, "platform", "darwin"), patch.object(Path, "home", return_value=self.root), \
                patch.object(subprocess, "run", return_value=info) as launch, \
                redirect_stdout(output), redirect_stderr(output):
            try:
                code = self.main()
            except SystemExit as exc:
                code = exc.code
        if action == "status":
            launch.assert_called_once()
            self.assertEqual(launch.call_args.args[0][:2], ["launchctl", "print"])
        else:
            launch.assert_not_called()
        return code, output.getvalue()

    def test_status_and_install_reject_missing_broken_or_nonexecutable_python(self):
        for state in ("文件缺失", "软链接目标不可用", "没有执行权限"):
            if state == "软链接目标不可用":
                self.python.symlink_to("gone")
            if state == "没有执行权限":
                self.python.unlink()
                self.python.touch(mode=0o600)
            for action in ("status", "install"):
                with self.subTest(action=action, state=state):
                    code, text = self.cli("\tlast exit code = 0", action=action, job="cloud-sync")
                    self.assertEqual(code, 1)
                    self.assertIn(state, text)
                    self.assertIn("uv sync --python 3.12 --locked", text)

    def test_launchd_load_is_not_execution_success(self):
        self.python.symlink_to(sys.executable)
        self.write("auto-update.log", COMPLETED)
        self.sync()
        self.backup(self.now, timedelta(hours=2))
        for job in ("data-sync", "cloud-sync", "cloud-backup"):
            for fields, expected, description in (
                (SUCCESS, 0, "上次执行成功"),
                ("\tstate = not running\n\truns = 2\n\tlast exit code = 127", 1, "退出码 127"),
                ("\tstate = running\n\tlast exit code = 1", 1, "上次执行失败"),
                ("\tstate = running\n\tlast exit code = 0", 2, "本轮运行中"),
                ("\truns = 0\n\tlast exit code = (never exited)", 2, "尚未执行"),
                ("\truns = 3\n\tlast terminating signal = Killed: 9", 1, "被信号终止"),
                ("\tstate = not running", 2, "尚无可确认的执行结果"),
            ):
                with self.subTest(job=job, status=description):
                    code, text = self.cli(fields, job=job)
                    self.assertEqual(code, expected)
                    self.assertIn(description, text)

    def test_status_never_echoes_job_log_or_environment(self):
        self.python.symlink_to(sys.executable)
        self.write("auto-update.log", COMPLETED)
        for loaded in (True, False):
            code, text = self.cli("\tsecret = private-key\n\tlast exit code = 0", loaded=loaded)
            self.assertEqual(code, 0 if loaded else 1)
            self.assertIn(".local/auto-update.log", text)
            self.assertNotIn("private", text)

    def test_successful_sync_distinguishes_unfinished_hainan_archives(self):
        self.python.symlink_to(sys.executable)
        for result, label in (("incomplete", "缺件"), ("gaps", "有缺口"), ("verified", "已核验"),
                              ("blocked", "受阻")):
            self.write("auto-update.log", COMPLETED.replace("private-log", f"海南日清 2026-12-29 · {result}"))
            code, text = self.cli(SUCCESS)
            self.assertEqual(code, 0)
            self.assertIn(f"海南日清 2026-12-29 {label}", text)

    def test_old_success_cannot_mask_a_missed_slot_for_any_job(self):
        self.python.symlink_to(sys.executable)
        for job, filename, due in (("data-sync", "auto-update", 7), ("cloud-sync", "cloud-sync", 20),
                                   ("cloud-backup", "cloud-backup", 20)):
            with self.subTest(job=job):
                previous = self.now.replace(minute=due, second=0) - timedelta(seconds=1)
                self.write(filename + ".log", COMPLETED, previous)
                code, text = self.cli(SUCCESS, job=job)
                self.assertEqual(code, 2)
                self.assertIn("计划时点后无新记录", text)
                self.assertNotIn("上次执行成功", text)

    def test_update_requires_same_completed_run_and_allows_current_launch_minute(self):
        self.python.symlink_to(sys.executable)
        self.main.__globals__["datetime"].now.return_value = self.now.replace(minute=7, second=59)
        prior = self.now.replace(hour=11, minute=37)
        self.write("auto-update.log", COMPLETED, prior)
        self.assertEqual(self.cli(SUCCESS)[0], 0)
        self.write("auto-update.log", COMPLETED.replace(RUN, "f" * 32, 1), prior)
        self.assertEqual(self.cli(SUCCESS)[0], 2)

    def test_installed_cutoff_is_daily_and_extra_slot_does_not_mask_a_missed_run(self):
        from src.forecast import schedule

        self.python.symlink_to(sys.executable)
        config = self.main.__globals__
        slots, text = config["JOBS"]["data-sync"][2:]
        calendar = config["_forecast_calendar"]
        self.assertEqual(calendar(slots, text), (slots, text))
        schedule.enable(self.root, {"hainan": ["海南零售"]}, "11:00")
        cutoff = datetime(2026, 12, 27, 11, tzinfo=schedule.LOCAL).astimezone()
        config["datetime"].now.return_value = cutoff.astimezone(schedule.LOCAL)
        installed, description = calendar(slots, text)
        self.assertEqual(installed, [{"Minute": 7}, {"Minute": 37}, {"Hour": cutoff.hour, "Minute": cutoff.minute}])
        self.assertIn("11:00", description)
        label = f'local.{config["runtime"].project}.data-sync.plist'
        plist = self.root / "Library/LaunchAgents" / label
        plist.parent.mkdir(parents=True)
        plist.write_bytes(plistlib.dumps({"StartCalendarInterval": installed}))
        self.write("auto-update.log", COMPLETED, cutoff - timedelta(minutes=1))
        for offset, expected in [(0, 0), (1, 2), (61, 0)]:
            with self.subTest(offset=offset):
                config["datetime"].now.return_value = cutoff + timedelta(minutes=offset)
                if offset == 61:
                    self.write("auto-update.log", COMPLETED, cutoff + timedelta(minutes=59))
                self.assertEqual(self.cli(SUCCESS)[0], expected)
        plist.write_bytes(b"broken")
        self.assertEqual(self.cli(SUCCESS)[0], 2)
        local_retry = cutoff.replace(minute=7).astimezone(schedule.LOCAL)
        schedule.set_cutoff(self.root, local_retry.strftime("%H:%M"), now=cutoff - timedelta(hours=1))
        self.assertEqual(calendar(slots, text), (slots, text))

    def test_hainan_noon_study_has_a_second_attempt_before_freeze_deadline(self):
        from src.forecast import schedule
        from tests.hainan_models import hainan_forward
        DEADLINE, NOON = hainan_forward.DEADLINE, hainan_forward.NOON

        config = self.main.__globals__
        slots, text = config["JOBS"]["data-sync"][2:]
        calendar = config["_forecast_calendar"]
        self.write("hainan-forward/settings.json", "{}")
        clock = datetime(2026, 12, 29, 12, 17, tzinfo=schedule.LOCAL)
        self.assertLess(NOON, clock.time())
        self.assertLess(clock.time(), DEADLINE)
        config["datetime"].now.return_value = clock
        local = clock.astimezone()
        retry = {"Hour": local.hour, "Minute": local.minute}
        # A cutoff already covered by an hourly slot must not suppress the study retry.
        scheduled = local.replace(minute=7).astimezone(schedule.LOCAL)
        schedule.enable(self.root, {"hainan": ["海南零售"]}, scheduled.strftime("%H:%M"))
        self.assertEqual(calendar(slots, text)[0], [*slots, retry])
        schedule.set_cutoff(self.root, "12:17", now=clock - timedelta(hours=2))
        self.assertEqual(calendar(slots, text)[0].count(retry), 1)
        self.assertEqual(slots, [{"Minute": 7}, {"Minute": 37}])
        with patch.object(schedule, "load_settings", return_value={
                "portfolios": {"guangdong": ["广东零售"]}, "sync_configured_only": True, "cutoff": "11:00"}):
            self.assertNotIn(retry, calendar(slots, text)[0])

    def test_cloud_poll_distinguishes_zero_batches_from_no_execution_or_failed_receipt(self):
        self.python.symlink_to(sys.executable)
        for count, expected in ((0, "无新增业务批次"), (3, "新增业务批次 3")):
            self.sync(batches=count)
            code, text = self.cli(SUCCESS, job="cloud-sync")
            self.assertEqual(code, 0)
            self.assertIn(expected, text)
        self.sync(received=self.now - timedelta(minutes=5))
        self.assertEqual(self.cli(SUCCESS, job="cloud-sync")[0], 2)
        self.sync(received=self.now - timedelta(minutes=5), failed=True)
        self.assertEqual(self.cli(SUCCESS, job="cloud-sync")[0], 1)

    def test_later_manual_receipt_cannot_certify_scheduled_log(self):
        self.python.symlink_to(sys.executable)
        self.sync()
        self.write("cloud-sync.log", str(dict(sync_batches=4, sync_checks=0, weather_batches=0)),
                   self.now - timedelta(seconds=15))
        code, text = self.cli(SUCCESS, job="cloud-sync")
        self.assertEqual(code, 2)
        self.assertNotIn("新增业务批次", text)

    def test_no_new_batches_still_reports_unresolved_roster_without_customer_data(self):
        self.python.symlink_to(sys.executable)
        self.sync(batches=0)
        self.write("primary-db/replication.json", json.dumps({
            "failed": False, "received_at": self.now.isoformat(),
            "hainan_roster": {"status": "unchanged", "records": 0, "warning": "private",
                              "issues": {"overlap": 1, "active_contract_missing": 2}},
        }))
        code, text = self.cli(SUCCESS, job="cloud-sync")
        self.assertEqual(code, 0)
        self.assertIn("无新增业务批次", text)
        self.assertIn("海南预测名单有 3 户待核", text)
        self.assertNotIn("private", text)

    def test_counted_overlap_is_a_warning_without_pending_users_or_private_details(self):
        self.python.symlink_to(sys.executable)
        self.sync()
        self.write("primary-db/replication.json", json.dumps({
            "failed": False, "received_at": self.now.isoformat(),
            "hainan_roster": {"status": "unchanged", "issues": {}, "overlap_counted_once": 1,
                              "warning": "private"},
        }))
        code, text = self.cli(SUCCESS, job="cloud-sync")
        self.assertEqual(code, 0)
        self.assertIn("海南 1 户跨年合同重叠，负荷预测每户只计一次", text)
        self.assertNotIn("待核", text)
        self.assertNotIn("private", text)

    def test_cloud_transport_does_not_hide_failed_stale_or_lagging_ledger_checks(self):
        self.python.symlink_to(sys.executable)
        self.sync()
        for status, age, through, description in [
            ("failed", 1, "2026-12-24", "逐户采集失败"),
            ("unchanged", 91, "2026-12-24", "逐户检查已超过 90 分钟"),
            ("created", 1, "2026-12-23", "逐户至 12-23，汇总至 12-24"),
            ("unchanged", 1, "2026-12-24", "逐户至 12-24"),
            ("private-error", 1, "private-record", "逐户状态待核"),
        ]:
            with self.subTest(status=status, age=age, through=through):
                self.write("primary-db/replication.json", json.dumps({
                    "failed": False, "received_at": self.now.isoformat(),
                    "hainan_ledger": {"checked_at": (self.now - timedelta(minutes=age)).isoformat(),
                                      "status": status, "through": through, "summary_through": "2026-12-24"},
                }))
                code, text = self.cli(SUCCESS, job="cloud-sync")
                self.assertEqual(code, 0)
                self.assertIn("接收完成", text)
                self.assertIn(description, text)
                self.assertNotIn("private", text)

    def test_backup_skip_depends_on_checked_time_and_cannot_hide_startup_failure(self):
        self.python.symlink_to(sys.executable)
        checked = self.now.replace(minute=20)
        for age, log, expected, description in (
            (timedelta(hours=6) - timedelta(seconds=1), "", 0, "跳过上传"),
            (timedelta(hours=6), "", 2, "未能确认"),
            (timedelta(seconds=10), "b" * 64 + "\n", 0, "新备份已核验"),
            (timedelta(seconds=10), "a" * 64 + "\n", 2, "未能确认"),
            (timedelta(hours=2), "/bin/sh: .venv/bin/python: No such file or directory", 1, "启动失败"),
        ):
            with self.subTest(description=description):
                self.backup(checked, age, log)
                code, text = self.cli(SUCCESS, job="cloud-backup")
                self.assertEqual(code, expected)
                self.assertIn(description, text)
                self.assertNotIn("b" * 64, text)

    def test_backup_receipt_after_workbook_warning_requires_one_matching_final_id(self):
        self.python.symlink_to(sys.executable)
        notice = "private/stylesheet.py:237: UserWarning: Workbook contains no default style\n  warn('style')\n"
        receipt = "b" * 64 + "\n"
        for log, expected in ((notice + receipt, 0), (notice, 2), (receipt + notice, 2),
                              ("a" * 64 + "\n" + receipt, 2), (notice + receipt * 2, 2)):
            with self.subTest(log=log):
                self.backup(self.now, timedelta(seconds=10), log)
                code, text = self.cli(SUCCESS, job="cloud-backup")
                self.assertEqual(code, expected)
                self.assertNotIn("private", text)
                self.assertNotIn("b" * 64, text)
                self.assertEqual("新备份已核验" in text, expected == 0)
        self.backup(self.now, timedelta(minutes=5), notice + receipt)
        self.assertEqual(self.cli(SUCCESS, job="cloud-backup")[0], 2)

    def test_failure_reports_startup_cause_even_after_python_is_restored(self):
        self.python.symlink_to(sys.executable)
        self.backup(self.now, timedelta(hours=2), "/bin/sh: .venv/bin/python: No such file or directory")
        code, text = self.cli("\tlast exit code = 127", job="cloud-backup")
        self.assertEqual(code, 1)
        self.assertIn("退出码 127", text)
        self.assertIn("启动失败", text)
        self.assertNotIn("跳过上传", text)

    def test_missing_untrusted_or_future_evidence_is_unknown(self):
        self.python.symlink_to(sys.executable)
        self.assertEqual(self.cli(SUCCESS)[0], 2)
        self.write("auto-update.log", COMPLETED, self.now + timedelta(minutes=1))
        self.assertEqual(self.cli(SUCCESS)[0], 2)
        self.sync()
        receipt = self.write("primary-db/replication.json", "private-error")
        code, text = self.cli(SUCCESS, job="cloud-sync")
        self.assertEqual(code, 2)
        self.assertNotIn("private", text)
        other = receipt.rename(receipt.with_name("other.json"))
        receipt.symlink_to(other)
        other.write_text(json.dumps({"received_at": self.now.isoformat(), "failed": False}))
        self.assertEqual(self.cli(SUCCESS, job="cloud-sync")[0], 2)

    def test_status_entrypoint_loads_without_site_packages(self):
        command = [sys.executable, "-I", "-B", "-S", str(SCRIPT), "status", "--help"]
        info = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(info.returncode, 0, info.stderr)
        self.assertIn("cloud-backup", info.stdout)
