from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from zipfile import ZipFile

import psycopg

from src import migrations
from src.forecast import report_context
from src.markets import LOCAL, monitor, read_snapshot
from src.markets.hainan import forecast_load
from src.modeling import settlement_clock, similar_base, similar_pairs
from src.upstream import ledger
from src.upstream.client import Target, UpstreamClient, UpstreamError
from src.upstream.datasets import DatasetFormatError
from src.upstream.sync import import_file
from tests.db_fixture import temporary_database
from tests.test_upstream import book, customer_workbook


def archive(rows):
    buf = BytesIO()
    with ZipFile(buf, "w") as z:
        z.writestr("客户分时负荷数据.xlsx", book(list(ledger._HEADER), rows, "客户分时负荷数据"))
    return buf.getvalue()


def user(code, hour, day="20260103"):
    return [code, "客户" + code, day, str(24 * hour)] + [str(hour)] * 24


def page():
    return dict(total=3, list=[
        dict(id="1", code="A", dataStartDate="2025-01-01", lastestDataDate="2025-12-31"),
        dict(id="2", code="A", dataStartDate="2026-01-01", lastestDataDate="2026-01-03"),
        dict(id="3", code="B", dataStartDate="2026-01-01", lastestDataDate="2026-01-03"),
    ])


class Ledger(TestCase):
    def setUp(self):
        self.dsn = self.enterContext(temporary_database("ledger"))
        self.root = Path(self.enterContext(TemporaryDirectory()))
        with patch.object(migrations, "_STEPS", migrations._STEPS[:6]):
            migrations.migrate(self.dsn)
        self.summary = self.load_summary(3)
        migrations.migrate(self.dsn)
        self.client = Mock()
        self.client.ledger_page.return_value = page()

    def load_summary(self, *days):
        file = self.root / "summary.xlsx"
        file.write_bytes(customer_workbook([[datetime(2026, 1, day), 48] + [2] * 24 for day in days]))
        return import_file(self.dsn, "customer_hourly", file, root=self.root)["batch_id"]

    def collect(self, rows):
        self.client.ledger_export.return_value = archive(rows)
        return ledger.collect(self.dsn, self.client, self.root / "ledger", self.summary, wait=lambda _: None)

    def test_contract_month_must_not_hide_users_with_readings_on_the_requested_day(self):
        records = page()["list"]
        # The platform has moved B into a later contract month, but its
        # current ID still contains the requested day's original readings.
        records[2]["contractStartMonth"] = "202602"
        records.append(dict(id="4", code="C", dataStartDate="2026-02-01", lastestDataDate="2026-02-02"))

        def customer_list(month, number):
            if month:
                return dict(total=2, list=records[:2])
            return dict(total=4, list=records[2 * (number - 1):2 * number])

        self.client.ledger_page.side_effect = customer_list
        result = self.collect([user("A", 2), user("B", 0)])
        self.assertEqual(result["rows"], 2)
        self.client.ledger_export.assert_called_once_with("2026-01", ["2", "3"])

    def test_exact_batch_idempotency_multi_day_and_no_partial_overwrite(self):
        rows = [user("B", 0), user("A", 2), user("A", 5, "20260102")]
        first = self.collect(rows)
        self.client.ledger_export.assert_called_once_with("2026-01", ["2", "3"])
        self.assertEqual(first["rows"], 2)
        self.assertEqual(self.collect(rows[::-1])["status"], "unchanged")
        self.assertEqual(len(list((self.root / "ledger").iterdir())), 1)
        for invalid in ([user("A", 2)], rows + [user("B", 0)], [user("A", 2), user("B", 1)],
                        [user("A", 2), user("B", 0)[:-1]], [user("A", 2), user("B", 0)[:-1]+["1"]]):
            with self.assertRaises(DatasetFormatError):
                self.collect(invalid)
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(conn.execute("SELECT count(*), min(batch_id),max(batch_id) FROM upstream_data.user_hourly").fetchone(),
                             (2, first["batch_id"], first["batch_id"]))
        self.assertEqual(self.collect([user("A", 1), user("B", 1)])["status"], "updated")
        self.summary = self.load_summary(4)
        self.client.ledger_page.return_value["list"][1]["lastestDataDate"] = "2026-01-04"
        with self.assertRaisesRegex(DatasetFormatError, "覆盖减少"):
            self.collect([user("A", 2, "20260104")])
        self.client.ledger_page.return_value["list"][2]["lastestDataDate"] = "2026-01-04"
        self.collect([user("A", 2, "20260104"), user("B", 0, "20260104")])
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(conn.execute("SELECT count(*), sum(total_mwh) FROM upstream_data.user_hourly").fetchone(),
                             (4, 96))

    def test_forecast_uses_received_user_revision_and_preserves_pre_revision_samples(self):
        d = date(2026, 1, 3)
        early = datetime(2026, 1, 7, 9, tzinfo=LOCAL)
        late = early + timedelta(hours=1)
        first = self.collect([user("A", 2), user("B", 0)])["batch_id"]
        second = self.collect([user("A", 1), user("B", 1)])["batch_id"]
        with psycopg.connect(self.dsn) as conn:
            for batch, at in ((first, early), (second, late)):
                conn.execute("UPDATE upstream_data.sync_batches SET fetched_at=%s WHERE id=%s", (at, batch))
        source = dict(revision=1, unit="MWh", snapshot_id="file", meter_scope="hainan_user_rollup",
                      date_to="2026-01-02", available_at="2026-01-06T12:00+08:00")
        roster = dict(members=["A", "B", "missing"], roster_version="test", conflicts={},
                      scopes=dict.fromkeys(["A", "B", "missing"], source["meter_scope"]))
        with (read_snapshot(self.dsn, "hainan") as conn,
              patch.object(settlement_clock, "cutoff_source", return_value=source),
              patch.object(similar_base.pattern_inputs.rosters, "resolve", return_value=roster),
              patch.object(similar_base.pattern_inputs, "_directory", return_value=("test", {})),
              patch.object(similar_base, "_weather", return_value=({}, {}))):
            self.assertEqual(forecast_load.batches(conn, d, early - timedelta(seconds=1), 1), {})
            with self.assertRaisesRegex(ValueError, "晚于资料截止"):
                forecast_load.readings(conn, {str(d): second}, early)
            for at, batch, value in ((early, first, 2), (late, second, 1)):
                window = similar_base.prepare(conn, "hainan", "海南零售", date(2026, 1, 8), at,
                                              operational=True, version=similar_base.VERSION)
                self.assertEqual(window.end, d)
                self.assertEqual(window.origin["user_hourly_batches"], {str(d): batch})
                self.assertEqual(window.absent, ["missing"])
                self.assertEqual(window.history["A"][d]["amounts"], [value] * 24)
                self.assertNotIn("meter_count", window.history["A"][d])
                label, actual, gaps = similar_pairs.received_labels(conn, "hainan", d, at,
                                                                    source["meter_scope"], roster["members"])
                self.assertEqual(label["user_hourly_batch"], batch)
                self.assertEqual(gaps, {"missing": "未到件"})
                self.assertEqual(actual["B"], [2 - value] * 24)
            old = forecast_load.readings(conn, {str(d): first}, late, ["A", "missing"])
            self.assertEqual(set(old[d]), {"A"})
            self.assertEqual(old[d]["A"]["daily_amount"], 48)
            # Restoring an older forecast must not discover the revised projection,
            # even when its published timestamp would now make it eligible.
            with patch.object(forecast_load, "batches", side_effect=AssertionError):
                def replay(pins):
                    return similar_base.prepare(conn, "hainan", "海南零售", date(2026, 1, 8), late,
                                                operational=True, version=similar_base.VERSION, pinned_batches=pins)

                restored = replay({str(d): first})
                self.assertEqual(restored.history["A"][d]["amounts"], [2] * 24)
                self.assertEqual(restored.origin["user_hourly_batches"], {str(d): first})
                with self.assertRaisesRegex(similar_base.decision.NoReference, "没有可用"):
                    replay({})
                with self.assertRaisesRegex(ValueError, "日期与冻结批次"):
                    replay({"2026-01-02": first})
            self.assertEqual(settlement_clock.receipt_times("hainan", conn, early - timedelta(hours=1),
                             late + timedelta(hours=1), delivery=d)[1:-1], [early, late])
            self.assertFalse(conn.execute("SELECT 1 FROM hn_settlement.meter_day_versions").fetchone())

    def test_report_uses_only_pinned_user_days_and_respects_intraday_cutoff(self):
        day = date(2026, 1, 3)
        other = day - timedelta(days=1)
        early = datetime(2026, 1, 7, 9, tzinfo=LOCAL)
        late = early + timedelta(hours=1)
        first = self.collect([user("A", 2), user("B", 0)])["batch_id"]
        second = self.collect([user("A", 1), user("B", 1)])["batch_id"]
        with psycopg.connect(self.dsn) as conn:
            for batch, at in ((first, early), (second, late)):
                conn.execute("UPDATE upstream_data.sync_batches SET fetched_at=%s WHERE id=%s", (at, batch))

        def compare(batch, at, fixed=False):
            pins = {str(day): batch, "2026-01-01": -1} if batch else {}
            doc = dict(market="hainan", settlement_revision=1,
                       reference_source={"origin": {"user_hourly_batches": pins}})
            return report_context._load_comparison(self.dsn, doc, at, [other], [day, other],
                                                   {"A", "missing"}, fixed=fixed)

        def files(store, conn, dates, revision, codes):
            return {d: {"A": [3] * 24, "missing": [4] * 24} for d in dates}

        with (patch.object(report_context, "frozen_source_id", return_value="source"),
              patch.object(report_context, "_complete_days", side_effect=files)):
            coverage, common, month, curves, _ = compare(first, late)
            self.assertEqual((coverage, common, month), ({day: 1, other: 2}, {"A"}, [other]))
            self.assertEqual(curves, {day: ["2"] * 24, other: ["3"] * 24})
            self.assertEqual(compare(second, late)[3][day], ["1"] * 24)
            with self.assertRaisesRegex(ValueError, "晚于资料截止"):
                compare(second, early)
            self.assertEqual(compare(None, late)[3][day], ["7"] * 24)
            self.assertNotIn(day, compare(first, late, fixed=True)[3])

    def test_board_uses_received_user_days_without_changing_the_file_revision(self):
        day = date(2026, 1, 3)
        early = datetime(2026, 1, 7, 9, tzinfo=LOCAL)
        first = self.collect([user("A", 2), user("B", 0)])["batch_id"]
        with psycopg.connect(self.dsn) as conn:
            conn.execute("""
                INSERT INTO hn_settlement.semantics_confirmations
                  (confirmation_id,version,status,confirmation_status,imported_at,unit,measure_type,
                   interval_semantics,time_zone_status,availability_status,details)
                VALUES ('test','1','APPLIED','INFERRED','2025-12-20','MWh','ENERGY','HOUR_STARTING','TEST','TEST','{}')
            """)
            conn.execute("""
                INSERT INTO hn_settlement.archive_files
                  (revision,sha256,kind,archive_path,primary_sheet,dates,date_from,date_to,available_at,
                   availability_basis,confirmation_status,quality,checks,row_count)
                VALUES (1,'test','daily-export','fixture','sheet','[]','2026-01-02','2026-01-02',
                        '2026-01-05','fixture','{}','{}','{}',2)
            """)
            conn.execute("INSERT INTO hn_settlement.archive_day_coverage VALUES (1,'2026-01-02',2)")
            conn.execute("UPDATE upstream_data.sync_batches SET fetched_at=%s WHERE id=%s", (early, first))

        live = monitor.get_day(self.dsn, market="hainan")
        self.assertEqual((live["date"], live["latest_received_date"], live["user_hourly_batch"]), (day, day, first))
        self.assertEqual(live["latest_file_date"], date(2026, 1, 2))
        self.assertEqual(live["summary"]["current_complete_users"], 2)
        self.assertEqual(float(live["summary"]["observed_mwh"]), 48)
        self.assertEqual([float(h["mwh"]) for h in live["hours"]], [2] * 24)
        for selected, revision in ((day, 1), (day + timedelta(days=1), None)):
            empty = monitor.get_day(self.dsn, selected, revision, market="hainan")
            self.assertEqual(empty["summary"]["status"], "no_data")
            self.assertIsNone(empty["summary"]["observed_mwh"])
        latest = self.collect([user("A", 1), user("B", 1)])["batch_id"]
        with psycopg.connect(self.dsn) as conn:
            conn.execute("UPDATE upstream_data.sync_batches SET fetched_at=%s WHERE id=%s",
                         (early + timedelta(hours=1), latest))
        for cutoff, batch, expected in ((early, first, 2), (None, latest, 1)):
            pin = dict(market="hainan", revision=1 if cutoff else None, actuals_at=cutoff)
            detail = monitor.get_user(self.dsn, "A", day, **pin)
            self.assertEqual(detail["user_hourly_batch"], batch)
            self.assertEqual(float(detail["current_mwh"]), expected * 24)
            hour = monitor.get_day(self.dsn, day, hour=13, include_unflagged=True, **pin)
            self.assertEqual({u["user_code"]: float(u["current_mwh"]) for u in hour["users"]},
                             {"A": expected, "B": 2 - expected})
        previous = monitor.comparison_window(self.dsn, "hainan", day + timedelta(days=1), 1, actuals_at=early)
        self.assertEqual(float(previous["days"][0]["observed_mwh"]), 48)

    def test_only_a_newer_whole_day_file_supersedes_an_hourly_export(self):
        d = date(2026, 1, 3)
        batch = self.collect([user("A", 2), user("B", 0)])["batch_id"]
        cutoff = datetime(2026, 1, 7, 10, tzinfo=LOCAL)
        with psycopg.connect(self.dsn) as conn:
            conn.execute("UPDATE upstream_data.sync_batches SET fetched_at=%s WHERE id=%s", (cutoff, batch))
            for rev, kind in enumerate(("daily-export", "customer-history", "daily-export"), 1):
                at = cutoff + timedelta(minutes=rev * 2 - 3)
                conn.execute("""
                    INSERT INTO hn_settlement.archive_files
                    (revision,sha256,kind,archive_path,primary_sheet,dates,date_from,date_to,available_at,
                     availability_basis,confirmation_status,quality,checks,row_count,imported_at)
                    VALUES (%s,%s,%s,'fixture','sheet','[]',%s,%s,%s,'test','{}','{}','{}',2,%s)
                """, (rev, str(rev), kind, d, d, at, at))
                conn.execute("INSERT INTO hn_settlement.archive_day_coverage VALUES (%s,%s,2)", (rev, d))
        with read_snapshot(self.dsn, "hainan") as conn:
            self.assertEqual(forecast_load.batches(conn, d, cutoff, 1), {str(d): batch})
            later = cutoff + timedelta(minutes=4)
            self.assertEqual(forecast_load.batches(conn, d, later, 2), {str(d): batch})
            self.assertEqual(forecast_load.batches(conn, d, later, 3), {})

    def test_late_summary_fills_a_gap_after_bootstrap_without_rewinding_the_latest_day(self):
        def rows(day):
            return [user("A", 2, f"202601{day:02}"), user("B", 0, f"202601{day:02}")]

        for customer in self.client.ledger_page.return_value["list"][1:]:
            customer["lastestDataDate"] = "2026-01-06"
        self.summary = self.load_summary(1, 3)
        self.collect(rows(3))
        self.summary = self.load_summary(1, 3, 5)
        self.collect(rows(5))
        self.summary = self.load_summary(1, 3, 4, 5, 6)
        # Day 6 commits independently even if the late day 4 export is incomplete.
        with self.assertRaises(DatasetFormatError):
            self.collect(rows(6))
        self.assertEqual(self.collect(rows(6) + rows(4))["status"], "unchanged")
        with psycopg.connect(self.dsn) as conn:
            days = conn.execute("""
                SELECT observed_date, count(*) FROM upstream_data.user_hourly
                GROUP BY observed_date ORDER BY observed_date
            """).fetchall()
        self.assertEqual([(day.day, n) for day, n in days], [(3, 2), (4, 2), (5, 2), (6, 2)])
        self.client.ledger_export.reset_mock()
        self.collect(rows(6))
        self.client.ledger_export.assert_called_once()

    def test_pre_cutoff_catch_up_commits_each_date_once_and_resumes_after_a_partial_day(self):
        def rows(day):
            return [user("A", 2, f"202601{day:02}"), user("B", 0, f"202601{day:02}")]

        def supplement():
            return ledger.collect(self.dsn, self.client, self.root / "ledger", self.summary,
                                  wait=lambda _: None, catch_up=True)

        def batches():
            with psycopg.connect(self.dsn) as conn:
                return conn.execute("""SELECT date_to, id FROM upstream_data.sync_batches
                                       WHERE dataset='user_hourly' ORDER BY date_to""").fetchall()

        self.collect(rows(3))
        for customer in self.client.ledger_page.return_value["list"][1:]:
            customer["lastestDataDate"] = "2026-01-07"
        self.summary = self.load_summary(3, 4, 5, 6, 7)
        self.client.ledger_export.side_effect = [archive(rows(4)), archive(rows(5)[:1])]
        with self.assertRaisesRegex(DatasetFormatError, "缺户"):
            supplement()
        saved = batches()
        self.assertEqual([day.day for day, _ in saved], [3, 4])
        self.client.ledger_export.side_effect = [archive(rows(5)), archive(rows(6))]
        self.assertEqual(supplement()["date"], "2026-01-06")
        self.assertEqual(batches()[:2], saved)
        self.assertEqual([day.day for day, _ in batches()], [3, 4, 5, 6])
        self.client.ledger_export.side_effect = [archive(rows(7)), archive(rows(7))]
        self.assertEqual(supplement()["date"], "2026-01-07")
        self.assertEqual(supplement()["status"], "unchanged")
        self.assertEqual([day.day for day, _ in batches()], [3, 4, 5, 6, 7])

    def test_previous_day_revision_when_the_summary_advances(self):
        first = self.collect([user("A", 2), user("B", 0)])
        file = self.root / "revision.xlsx"
        # Total is unchanged, but the hourly distribution has been revised.
        file.write_bytes(customer_workbook([
            [datetime(2026, 1, 3), 48, 1, 3] + [2] * 22,
            [datetime(2026, 1, 4), 48] + [2] * 24,
        ]))
        self.summary = import_file(self.dsn, "customer_hourly", file, root=self.root)["batch_id"]
        for customer in self.client.ledger_page.return_value["list"][1:]:
            customer["lastestDataDate"] = "2026-01-04"
        latest = [user("A", 2, "20260104"), user("B", 0, "20260104")]
        with self.assertRaises(DatasetFormatError):
            self.collect(latest)
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(conn.execute("SELECT DISTINCT observed_date,batch_id FROM upstream_data.user_hourly "
                                          "ORDER BY observed_date").fetchall()[0][1], first["batch_id"])
        corrected = user("A", 2)
        corrected[4:6] = ["1", "3"]
        self.assertEqual(self.collect(latest + [corrected, user("B", 0)])["status"], "unchanged")
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(conn.execute("SELECT hours_mwh[1:2] FROM upstream_data.user_hourly "
                                          "WHERE user_code='A' ORDER BY observed_date").fetchall(),
                             [([1, 3],), ([2, 2],)])
        self.client.ledger_export.reset_mock()
        self.collect(latest)
        self.client.ledger_export.assert_called_once()

    def test_authentication_error_is_identifiable_without_echoing_the_response(self):
        client = UpstreamClient(None)
        with patch.object(client, "_request", return_value=(b'{"code":401,"msg":"private"}', {}, 200)):
            with self.assertRaisesRegex(UpstreamError, "认证失效") as caught:
                client.job_status()
        self.assertNotIn("private", str(caught.exception))

    def test_changed_pagination_and_overlapping_ids_are_rejected(self):
        for key, value in [("id", "2"), ("code", "A")]:
            self.client.ledger_page.return_value = page()
            self.client.ledger_page.return_value["list"][2][key] = value
            with self.assertRaises(DatasetFormatError):
                self.collect([user("A", 2)])
        self.client.ledger_export.assert_not_called()

    def test_export_is_scoped_and_cannot_be_invoked_via_download(self):
        client = UpstreamClient(Target("https://example.invalid", ()))
        with self.assertRaises(UpstreamError):
            client.ledger_export("2026-01", [])
        with self.assertRaises(UpstreamError):
            client.download("/prod-api/custom/load-book/export-all")
        with patch.object(client._opener, "open") as opened:
            opened.return_value.__enter__.return_value.read.return_value = b"zip"
            self.assertEqual(client.ledger_export("2026-01", ["42"]), b"zip")
        req = opened.call_args.args[0]
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.data, b"idList%5B0%5D=42&month=2026-01")
