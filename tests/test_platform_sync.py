from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, call, patch

from src.collector import collect_upstream
from src.migrations import migrate
from src.upstream.client import UpstreamClient, UpstreamError
from src.upstream.datasets import SPEC_BY_KEY
from src.upstream.ledger import collect as collect_ledger
from src.upstream.platform import JOBS, LOCAL, completed_at, refresh
from src.upstream.store import snapshot
from tests.db_fixture import temporary_database
from tests.test_ledger import archive, page, user
from tests.test_upstream import (FakeClient, contract_2026_workbook, contract_2027_workbook,
                                 customer_workbook, market_workbook)


def rows(at, status="同步完成"):
    return [dict(name=job.name, status=status, updateTime=at.strftime("%Y-%m-%d %H:%M:%S"),
                 opts=[dict(opt="syn", synApi="/sys/data-syn/" + job.action)] +
                      [dict(opt="download", dlApi=SPEC_BY_KEY[key].endpoint) for key in job.datasets])
            for job in JOBS]


class PlatformRefresh(TestCase):
    now = datetime(2026, 12, 25, 12, tzinfo=LOCAL)
    old = now - timedelta(hours=8)

    def test_upstream_calendar_keeps_hourly_refresh_and_only_one_pre_cutoff_slot(self):
        path = Path(__file__).resolve().parents[1] / "deploy/gridline-collector@upstream.timer.d/hourly.conf"
        settings = path.read_text().splitlines()
        self.assertEqual([line for line in settings if line.startswith("OnCalendar=")], [
            "OnCalendar=", "OnCalendar=*-*-* *:11:00 Asia/Shanghai", "OnCalendar=*-*-* 10:45:00 Asia/Shanghai",
        ])
        self.assertIn("RandomizedDelaySec=0", settings)

    def test_supplement_only_refreshes_load_and_uses_the_same_summary_for_catchup(self):
        dsn = self.enterContext(temporary_database("supplement"))
        migrate(dsn)
        home = Path(self.enterContext(TemporaryDirectory()))
        url = "/prod-api" + SPEC_BY_KEY["customer_hourly"].endpoint
        client = FakeClient({})
        client.job_status = Mock()
        client.trigger = Mock()
        customers = page()
        for item in customers["list"][1:]:
            item["lastestDataDate"] = "2026-01-05"
        client.ledger_page = Mock(return_value=customers)
        client.ledger_export = Mock(return_value=archive([
            user(name, value, f"202601{day:02}") for day in (3, 4, 5) for name, value in (("A", 2), ("B", 0))
        ]))
        with (patch("src.collector.ledger.collect", wraps=partial(collect_ledger, wait=lambda _: None)),
              patch("src.collector.refresh", partial(refresh, now=self.now, wait=lambda _: None))):
            for time, days, expected, exports in [
                ("10:45:00+08:00", (3,), "created", 1),
                ("02:46:01+00:00", (3, 4, 5), "created", 2),
                ("10:59:59+08:00", (3, 4, 5), "unchanged", 1),
            ]:
                with self.subTest(time=time):
                    client.files[url] = (customer_workbook([
                        [datetime(2026, 1, day), 48] + [2] * 24 for day in days
                    ]), "load.xlsx")
                    client.job_status.side_effect = [rows(self.old), rows(self.now)]
                    started = datetime.fromisoformat("2026-12-28T" + time)
                    summary, ledger = collect_upstream(dsn, home, client, manual=False, started=started)
                    self.assertEqual(summary["dataset"], "customer_hourly")
                    self.assertEqual(ledger["date"], f"2026-01-{days[-1]:02}")
                    self.assertEqual(ledger["status"], expected)
                    self.assertEqual(client.ledger_export.call_count, exports)
                    self.assertEqual(client.calls, [url])
                    client.trigger.assert_called_once_with("hour-data")
                    client.trigger.reset_mock()
                    client.ledger_export.reset_mock()
                    client.calls.clear()

    def test_auth_failure_cannot_trigger_ledger_download_or_retry_other_jobs_in_supplement(self):
        home = Path(self.enterContext(TemporaryDirectory()))
        with (patch("src.collector.sleep"), patch("src.collector.record_checks") as record,
              patch("src.collector.refresh", side_effect=UpstreamError("认证失效（401）")) as trigger,
              patch("src.collector.sync_all") as sync, patch("src.collector.ledger.collect") as collect,
              patch("builtins.print")):
            for time, manual, n in [("08:45", False, 3), ("10:11", False, 3), ("10:44", False, 3),
                                    ("10:45", False, 1), ("10:45", True, 3),
                                    ("11:00", False, 3), ("11:11", False, 3)]:
                with self.subTest(time=time, manual=manual):
                    started = datetime.fromisoformat(f"2026-12-28T{time}:00+08:00")
                    items = collect_upstream("dsn", home, Mock(), manual=manual, started=started)
                    self.assertEqual(trigger.call_count, n)
                    self.assertEqual(record.call_count, n + 1)
                    self.assertEqual(len(items), 2 if n == 1 else 5)
                    self.assertTrue(all(item["status"] == "failed" for item in items))
                    self.assertEqual(items[-1]["dataset"], "user_hourly")
                    collect.assert_not_called()
                    sync.assert_not_called()
                    trigger.reset_mock()
                    record.reset_mock()

    def run_job(self, client):
        return refresh(client, JOBS[2], minimum_age=timedelta(minutes=30), now=self.now, wait=lambda _: None)

    def test_waits_for_new_completed_timestamp_and_never_repeats_submit(self):
        client = Mock()
        client.job_status.side_effect = [rows(self.old), rows(self.old, "同步中"), rows(self.old), rows(self.now)]
        self.assertEqual(self.run_job(client), self.now)
        client.trigger.assert_called_once_with("retail-contract")
        client = Mock()
        client.job_status.return_value = rows(self.old)
        with self.assertRaisesRegex(UpstreamError, "重复提交"):
            self.run_job(client)
        client.trigger.assert_called_once()

    def test_gateway_timeout_polls_without_repeating_the_contract_action(self):
        client = Mock()
        error = UpstreamError("gateway timeout")
        error.__cause__ = TimeoutError()
        client.trigger.side_effect = error
        client.job_status.side_effect = [rows(self.old), rows(self.old, "同步中"), rows(self.now)]
        self.assertEqual(self.run_job(client), self.now)
        client.trigger.assert_called_once_with("retail-contract")

    def test_failed_hourly_job_can_restart_once_but_only_a_new_completion_is_usable(self):
        failed = rows(self.old)
        failed[0]["status"] = "同步失败"
        self.assertIsNone(completed_at(failed, JOBS[0]))
        client = Mock()
        error = UpstreamError("gateway timeout")
        error.__cause__ = TimeoutError()
        client.trigger.side_effect = error
        client.job_status.side_effect = [failed, failed, rows(self.old, "同步中"), rows(self.old), rows(self.now)]
        stamp = refresh(client, JOBS[0], minimum_age=timedelta(0), now=self.now, wait=lambda _: None)
        self.assertEqual(stamp, self.now)
        client.trigger.assert_called_once_with("hour-data")
        self.assertEqual(client.job_status.call_count, 5)

    def test_hourly_failure_recovery_respects_scope_cooldown_and_unconfirmed_states(self):
        client = Mock()
        for at, status in ((self.old, "同步中"), (self.old, "未知"), (self.now, "同步失败"),
                           (self.now - timedelta(minutes=29), "同步失败"),
                           (self.now + timedelta(minutes=1), "同步失败"), (self.old, "同步失败")):
            payload = rows(at)
            payload[0]["status"] = status
            if at == self.old and status == "同步失败":
                payload[1]["opts"][0]["synApi"] = "/other"
            client.job_status.return_value = payload
            with self.subTest(at=at, status=status), self.assertRaises(UpstreamError):
                refresh(client, JOBS[0], minimum_age=timedelta(0), now=self.now, wait=lambda _: None)
        payload = rows(self.old, "同步失败")
        client.job_status.return_value = payload
        with self.assertRaises(UpstreamError):
            self.run_job(client)
        payload[0]["updateTime"] = "bad time"
        with self.assertRaises(UpstreamError):
            refresh(client, JOBS[0], minimum_age=timedelta(0), now=self.now, wait=lambda _: None)
        client.trigger.assert_not_called()

    def test_new_failure_during_recovery_never_counts_as_success_or_repeats_the_request(self):
        for response in (rows(self.now, "同步失败"), rows(self.now + timedelta(seconds=1))):
            client = Mock()
            client.job_status.side_effect = [rows(self.old, "同步失败"), response]
            with self.assertRaisesRegex(UpstreamError, "本轮不重复提交"):
                refresh(client, JOBS[0], minimum_age=timedelta(minutes=30), now=self.now, wait=lambda _: None)
            client.trigger.assert_called_once_with("hour-data")

    def test_changed_scope_unfinished_or_fresh_never_triggers(self):
        client = Mock()
        client.job_status.return_value = rows(self.now)
        self.assertEqual(self.run_job(client), self.now)
        changed = rows(self.old)
        changed[-1]["opts"][0]["synApi"] = "/other"
        for payload in (changed, rows(self.now + timedelta(seconds=5)), rows(self.old, "同步中"),
                        rows(self.old)[:-1], rows(self.old) * 2):
            client.job_status.return_value = payload
            with self.assertRaises(UpstreamError):
                self.run_job(client)
        client.trigger.assert_not_called()
        with self.assertRaises(UpstreamError):
            UpstreamClient(None).download("/prod-api/sys/data-syn/hour-data")
        with self.assertRaises(UpstreamError):
            UpstreamClient(None).trigger("not-reviewed")

    def test_four_downloads_and_ledger_share_three_jobs_and_preserve_the_last_snapshot(self):
        dsn = self.enterContext(temporary_database("platform"))
        migrate(dsn)
        home = Path(self.enterContext(TemporaryDirectory()))
        books = (customer_workbook, market_workbook, contract_2026_workbook, contract_2027_workbook)
        client = FakeClient({"/prod-api" + spec.endpoint: (book(), "test.xlsx")
                             for spec, book in zip(SPEC_BY_KEY.values(), books, strict=True)})
        recent = rows(self.now - timedelta(minutes=5))
        client.job_status = Mock(return_value=recent)
        client.trigger = Mock()
        client.ledger_page = Mock(return_value=page())
        client.ledger_export = Mock(return_value=archive([user("A", 2), user("B", 0)]))
        with (patch("src.collector.sleep"), patch("src.collector.sync_all", wraps=self.fast_download),
              patch("src.collector.ledger.collect", wraps=partial(collect_ledger, wait=lambda _: None)),
              patch("src.collector.refresh", partial(refresh, now=self.now, wait=lambda _: None))):
            collect_upstream(dsn, home, client, manual=True)
            self.assertEqual(client.job_status.call_count, 3)
            client.trigger.assert_not_called()
            client.job_status.side_effect = [recent, rows(self.now)] * 3
            results = collect_upstream(dsn, home, client, manual=False, started=self.now)
            self.assertEqual(results[-1]["dataset"], "user_hourly")
            self.assertEqual(results[-1]["status"], "unchanged")
            self.assertEqual(client.ledger_export.call_count, 2)
            self.assertEqual(client.trigger.call_args_list,
                             [call("hour-data"), call("syn-eap"), call("retail-contract")])
            before = snapshot(dsn)
            self.assertEqual(before["user_hourly"]["date"], "2026-01-03")
            self.assertEqual(before["user_hourly"]["total"], 48)
            self.assertEqual(before["user_hourly"]["rows"][1]["hours"], [0] * 24)
            self.assertEqual(before["ledger_check"]["status"], "unchanged")
            self.assertEqual({d["key"] for d in before["datasets"]}, set(SPEC_BY_KEY))
            for dataset in before["datasets"]:
                check = dataset["last_check"]
                self.assertEqual(check["status"], "unchanged")
                self.assertEqual(check["batch_id"], dataset["batch_id"])
                self.assertEqual(datetime.fromisoformat(check["platform_updated_at"]), self.now)
            client.job_status.side_effect = None
            client.job_status.return_value = []
            with patch("builtins.print"):
                collect_upstream(dsn, home, client, manual=False, started=self.now)
            self.assertEqual(client.ledger_export.call_count, 2)
            # Refresh status must come from the new check even when the four
            # immutable batches are served from the same validated projection.
            with patch("src.upstream.store._current_rows", side_effect=AssertionError("不应重读未变的批次")):
                after = snapshot(dsn)
            self.assertEqual(before["customer_hourly"], after["customer_hourly"])
            self.assertEqual(after["ledger_check"]["status"], "failed")
            self.assertEqual(after["user_hourly"], before["user_hourly"])
            self.assertEqual([r["last_check"]["status"] for r in after["datasets"]], ["failed"] * 4)

    @staticmethod
    def fast_download(*args, **kwargs):
        from src.upstream.sync import sync_all
        return sync_all(*args, min_interval=0, **kwargs)
