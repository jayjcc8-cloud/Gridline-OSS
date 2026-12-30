"""Synthetic collector history and settlement files in a disposable PostgreSQL database."""

from datetime import UTC, date, datetime, timedelta
from unittest import TestCase
from unittest.mock import patch

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from src import hainan_readiness as gate
from src.migrations import migrate
from src.modeling.similar_base import WINDOW
from tests.db_fixture import temporary_database


NOW = datetime(2026, 12, 28, 5, tzinfo=UTC)
CUTOFF = NOW.replace(hour=1)  # 09:00 in Beijing
EARLY = CUTOFF - timedelta(days=1)
LATE = CUTOFF + timedelta(minutes=7)
FIRST = date(2026, 12, 28) - timedelta(days=WINDOW)
LAST = date(2026, 12, 24)
DAY = timedelta(days=1)
DECEMBER = date(2026, 12, 31)
JANUARY = date(2027, 1, 1)
CONTRACTS = {"retail_contracts_2026": 3, "retail_contracts_2027": 37}


class Receipt(TestCase):
    def test_only_a_recent_success_with_a_zoned_timestamp_is_usable(self):
        valid = dict(failed=False, received_at=(NOW - timedelta(minutes=5)).isoformat())
        with patch.object(gate.primary, "replication_status", return_value=valid) as status:
            self.assertEqual(gate._receipt(NOW), valid)
            for proof in (None, dict(failed=False), dict(valid, failed=True), dict(valid, failed=0),
                          dict(valid, received_at="private-detail"), dict(valid, received_at="2026-12-28T05:00"),
                          dict(valid, received_at=(NOW - timedelta(seconds=301)).isoformat()),
                          dict(valid, received_at=(NOW + timedelta(seconds=1)).isoformat())):
                status.return_value = proof
                with self.subTest(proof=proof), self.assertRaises(gate.SyncRequired) as caught:
                    gate._receipt(NOW)
                self.assertNotIn("private-detail", str(caught.exception))


class HainanReadiness(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = cls.enterClassContext(temporary_database("hn_ready"))
        migrate(cls.dsn)

    def setUp(self):
        self.conn = self.enterContext(psycopg.connect(self.dsn))
        self.enterContext(self.conn.transaction(force_rollback=True))
        self.conn.execute("SET LOCAL search_path TO hn_settlement, upstream_data, pg_catalog")
        self.weather = self.enterContext(patch.object(gate, "require_published",
                                                     return_value={"observations": 26, "forecasts": 30}))
        self.proof = dict(received_at=NOW.isoformat(), failed=False, hainan_ledger=dict(
            status="unchanged", checked_at=NOW.isoformat(), through=str(LAST), summary_through=str(LAST)))
        self.conn.execute("""
            INSERT INTO semantics_confirmations
              (confirmation_id,version,status,confirmation_status,imported_at,unit,measure_type,
               interval_semantics,time_zone_status,availability_status,details)
            VALUES ('test','1','APPLIED','INFERRED',%s,'MWh','ENERGY','HOUR_STARTING','TEST','TEST','{}')
        """, (EARLY,))
        self.conn.execute("""
            INSERT INTO archive_files
              (revision,sha256,kind,archive_path,primary_sheet,dates,date_from,date_to,available_at,
               availability_basis,confirmation_status,quality,checks,row_count,imported_at)
            VALUES (1,'test','daily-export','fixture','sheet','[]',%s,%s,%s,'fixture','{}','{}','{}',1,%s)
        """, (FIRST, LAST - 2 * DAY, EARLY, EARLY))
        self.conn.execute("""
            INSERT INTO archive_day_coverage
            SELECT 1,d::date,2 FROM generate_series(%s::timestamp,%s::timestamp,'1 day') d
        """, (FIRST, LAST - 2 * DAY))
        self.summary = [dict(date=str(FIRST + i * DAY), hours=[3] * 24) for i in range((LAST - FIRST).days + 1)]
        self.batch(16, "customer_hourly", self.summary[:-1], EARLY, FIRST, LAST - DAY)
        self.batch(34, "customer_hourly", self.summary, LATE, FIRST, LAST)
        users = [dict(user_code=code, hours=[n] * 24, total=24 * n) for code, n in (("A", 1), ("B", 2))]
        self.batch(17, "user_hourly", users, EARLY, LAST - DAY, LAST - DAY, summary=16)
        self.batch(36, "user_hourly", users, LATE, LAST, LAST, summary=34)
        for at, summary, ledger in ((CUTOFF, 16, 17), (NOW, 34, 36)):
            self.check("customer_hourly", summary, at)
            self.check("user_hourly", ledger, at)

    def batch(self, identifier, dataset, payload, fetched, first=None, last=None, *, summary=None):
        self.conn.execute("""
            INSERT INTO sync_batches
              (id,dataset,endpoint,fetched_at,source_filename,raw_sha256,content_sha256,row_count,
               date_from,date_to,checks,payload)
            VALUES (%s,%s,'fixture',%s,'fixture',repeat('a',64),repeat('b',64),%s,%s,%s,%s,%s)
        """, (identifier, dataset, fetched, len(payload), first, last,
              Jsonb(dict(unit="MWh", summary_batch_id=summary)), Jsonb(payload)))

    def check(self, dataset, batch, at, status="unchanged", *, age=60):
        updated = at - timedelta(seconds=age) if age is not None else None
        self.conn.execute("""
            INSERT INTO sync_checks(dataset,checked_at,platform_updated_at,status,batch_id)
            VALUES (%s,%s,%s,%s,%s)
        """, (dataset, at, updated, status, batch))

    def verify(self, cutoff=None, through=DECEMBER):
        return gate._verify(self.conn, self.proof, NOW, cutoff, through)

    def test_preview_verifies_its_own_snapshot_and_restores_row_factory_even_on_failure(self):
        info = self.conn.info
        dsn = f"host=127.0.0.1 port={info.port} dbname=gridline_business"
        self.conn.row_factory = dict_row
        # Only the test database identity is paired. All reads use the real fixture transaction.
        with (patch.object(gate.primary, "local_business", return_value=True),
              patch.object(gate, "runtime", db_port=info.port),
              patch.object(type(info), "host", "127.0.0.1"),
              patch.object(gate, "_receipt", return_value=self.proof),
              patch.object(gate, "datetime", wraps=datetime) as clock,
              patch.object(gate.psycopg, "connect", side_effect=AssertionError("不能另开快照"))):
            clock.now.return_value = NOW
            with self.assertRaisesRegex(gate.SyncRequired, "数据库不一致"):
                gate.require_synced(dsn, cutoff=CUTOFF, through=DECEMBER, snapshot=self.conn)
            with patch.object(type(info), "dbname", "gridline_business"):
                result = gate.require_synced(dsn, cutoff=CUTOFF, through=DECEMBER, snapshot=self.conn)
                self.assertEqual(result["batches"]["customer_hourly"], 16)
                self.assertIs(self.conn.row_factory, dict_row)
                with self.assertRaises(gate.SyncRequired):
                    gate.require_synced(dsn, cutoff=NOW + DAY, through=DECEMBER, snapshot=self.conn)
                self.assertIs(self.conn.row_factory, dict_row)

    def test_recent_download_cannot_mask_stale_missing_or_future_platform_time(self):
        for age in (5401, None, -1, 5400):
            self.check("customer_hourly", 16, CUTOFF, age=age)
            if age == 5400:
                self.assertEqual(gate._checks(self.conn, CUTOFF, False)["customer_hourly"], 16)
            else:
                with self.subTest(age=age), self.assertRaises(gate.SyncRequired):
                    gate._checks(self.conn, CUTOFF, False)

    def test_latest_failed_or_empty_check_wins_and_later_success_cannot_repair_cutoff(self):
        for status in ("failed", "no_data"):
            with self.subTest(status=status), self.conn.transaction(force_rollback=True):
                self.check("user_hourly", None, CUTOFF, status)
                with self.assertRaises(gate.SyncRequired):
                    self.verify(CUTOFF)
        self.assertEqual(self.verify()["through"], str(LAST))
        self.check("customer_hourly", None, NOW, "failed")
        with self.assertRaises(gate.SyncRequired):
            self.verify()

    def test_newer_check_cannot_point_to_an_empty_or_not_yet_fetched_batch(self):
        self.batch(42, "customer_hourly", [], EARLY)
        for batch in (42, 34):
            with self.subTest(batch=batch), self.conn.transaction(force_rollback=True):
                self.check("customer_hourly", batch, CUTOFF)
                with self.assertRaises(gate.SyncRequired):
                    gate._checks(self.conn, CUTOFF, False)

    def test_frozen_summary_uses_its_own_ledger_dates_despite_a_newer_receipt(self):
        early = self.verify(CUTOFF)
        self.assertEqual(early["batches"], {"customer_hourly": 16, "user_hourly": 17})
        self.assertEqual((early["through"], early["ledger_days"]), (str(LAST - DAY), 1))
        latest = self.verify()
        self.assertEqual((latest["through"], latest["ledger_days"]), (str(LAST), 2))
        self.assertEqual(latest["weather"], self.weather.return_value)
        with self.assertRaises(gate.SyncRequired):
            self.verify(NOW + DAY)

    def test_cross_year_uses_both_contract_snapshots_and_the_actual_roster_receipt(self):
        self.verify(through=DECEMBER)
        for dataset, batch in CONTRACTS.items():
            with self.assertRaises(gate.SyncRequired):
                self.verify(through=JANUARY)
            self.batch(batch, dataset, [{}], EARLY)
            self.check(dataset, batch, NOW)
        roster = dict(status="unchanged", issues={}, receipts=CONTRACTS)
        for bad in (dict(status="held"), dict(status="failed"), dict(issues={"unconfirmed": 1}), dict(receipts={})):
            self.proof["hainan_roster"] = roster | bad
            with self.subTest(bad=bad), self.assertRaises(gate.SyncRequired):
                self.verify(through=JANUARY)
        self.proof["hainan_roster"] = roster | dict(issues={"overlap": 1}, warning="private-detail")
        self.verify(through=DECEMBER)
        with self.assertRaisesRegex(gate.ContractOverlap, "合同.*重叠") as blocked:
            self.verify(through=JANUARY)
        self.assertIsInstance(blocked.exception, gate.SyncRequired)
        self.assertEqual(blocked.exception.first_day, JANUARY)
        self.assertNotIn("private-detail", str(blocked.exception))
        self.proof["hainan_roster"]["receipts"] = {}
        with self.assertRaisesRegex(gate.SyncRequired, "未对齐"):
            self.verify(through=JANUARY)
        self.proof["hainan_roster"] = roster
        self.assertEqual(self.verify(through=JANUARY)["batches"]["retail_contracts_2027"], 37)
        with self.assertRaises(gate.SyncRequired):
            self.verify(CUTOFF, JANUARY)

    def test_failed_weather_or_misaligned_ledger_cannot_pass(self):
        ledger = self.proof["hainan_ledger"]
        for bad in (dict(status="failed"), dict(summary_through=str(LAST - DAY)), dict(through=None),
                    dict(through=str(LAST - DAY), summary_through=str(LAST - DAY))):
            self.proof["hainan_ledger"] = ledger | bad
            with self.subTest(bad=bad), self.assertRaises(gate.SyncRequired):
                self.verify()
        self.proof["hainan_ledger"] = ledger
        self.weather.side_effect = ValueError("气象未发布")
        with self.assertRaises(gate.SyncRequired):
            self.verify()

    def test_same_daily_total_and_latest_date_do_not_hide_an_older_hourly_revision(self):
        self.summary[-2]["hours"] = [4, 2] + [3] * 22
        self.batch(40, "customer_hourly", self.summary, NOW, FIRST, LAST)
        with self.assertRaisesRegex(gate.SyncRequired, "逐户"):
            gate._coverage(self.conn, NOW, 40)

    def manual_day(self, day):
        self.conn.execute("""
            INSERT INTO archive_files
              (revision,sha256,kind,archive_path,primary_sheet,dates,date_from,date_to,available_at,
               availability_basis,confirmation_status,quality,checks,row_count,imported_at)
            VALUES (2,'manual','daily-export','manual','sheet','[]',%s,%s,%s,'fixture','{}','{}','{}',2,%s)
        """, (day, day, LATE, LATE))
        self.conn.execute("INSERT INTO archive_day_coverage VALUES (2,%s,2)", (day,))
        self.conn.execute("""
            INSERT INTO meter_day_versions
                (reading_date,user_code,account,meter,first_revision,status,daily_amount,amounts,source_file,source_row)
            SELECT %s,code,code,code,2,'未确认',24*n,array_fill(n::numeric,array[24]),'manual',n
            FROM (VALUES ('A',1),('B',2)) t(code,n)
        """, (day,))

    def test_manual_detail_covers_lagging_ledger_only_after_hourly_reconciliation(self):
        self.conn.execute("UPDATE sync_batches SET fetched_at=%s WHERE id=36", (NOW + DAY,))
        self.check("user_hourly", 17, NOW)
        self.proof["hainan_ledger"]["through"] = str(LAST - DAY)
        with self.assertRaises(gate.SyncRequired):
            self.verify()
        self.manual_day(LAST)
        result = self.verify()
        self.assertEqual((result["through"], result["ledger_days"]), (str(LAST), 1))
        self.assertEqual(self.verify(CUTOFF)["through"], str(LAST - DAY))
        with self.assertRaises(gate.SyncRequired):
            gate._coverage(self.conn, CUTOFF, 34)
        self.conn.execute("UPDATE meter_day_versions SET amounts[1]=2,amounts[2]=0 WHERE user_code='A'")
        with self.assertRaisesRegex(gate.SyncRequired, "人工补件与分时汇总"):
            self.verify()
        self.conn.execute("UPDATE meter_day_versions SET amounts[1]=NULL WHERE user_code='A'")
        with self.assertRaisesRegex(gate.SyncRequired, "逐户分时不完整"):
            self.verify()

    def test_whole_manual_day_ahead_of_summary_advances_cutoff_without_changing_the_ledger(self):
        self.manual_day(LAST + DAY)
        self.assertEqual(self.verify()["through"], str(LAST + DAY))
        self.conn.execute("UPDATE archive_files SET kind='customer-history' WHERE revision=2")
        self.assertEqual(self.verify()["through"], str(LAST))

    def test_hole_before_latest_ledger_day_cannot_be_ignored(self):
        self.conn.execute("UPDATE sync_batches SET fetched_at=%s WHERE id=17", (NOW + DAY,))
        with self.assertRaises(gate.SyncRequired):
            gate._coverage(self.conn, NOW, 34)

    def test_missing_history_and_supplements_cannot_prove_daily_coverage(self):
        self.batch(41, "customer_hourly", self.summary[:5] + self.summary[6:], NOW, FIRST, LAST)
        with self.assertRaises(gate.SyncRequired):
            gate._coverage(self.conn, NOW, 41)
        self.conn.execute("UPDATE archive_files SET kind='customer-history'")
        with self.assertRaises(gate.SyncRequired):
            gate._coverage(self.conn, NOW, 34)
        self.conn.execute("UPDATE archive_files SET kind='daily-export', imported_at=%s", (LATE,))
        with self.assertRaises(gate.SyncRequired):
            gate._coverage(self.conn, CUTOFF, 16)
