"""Versioned Hainan settlement storage using synthetic fixtures.

Run against the local PostgreSQL service: uv run --no-sync python -m unittest tests.test_hainan_store
"""

from datetime import date
from decimal import Decimal
import unittest

import psycopg
from psycopg.rows import dict_row

from tests.db_fixture import temporary_database

from src.markets.hainan import store


class HainanCatalog(unittest.TestCase):
    def test_backfill_keeps_file_dates_and_does_not_rewind_snapshot(self):
        dsn = self.enterContext(temporary_database("hn_catalog"))
        with psycopg.connect(dsn, row_factory=dict_row) as conn:
            conn.execute("CREATE SCHEMA hn_settlement")
            conn.execute("SET search_path TO hn_settlement, pg_catalog")
            conn.execute("""CREATE TABLE archive_files (
                revision int PRIMARY KEY, sha256 text, available_at timestamptz DEFAULT now(),
                availability_basis text, date_from date, date_to date, row_count int, alternate_paths jsonb)""")
            conn.execute("""CREATE TABLE semantics_confirmations (
                confirmation_id int, imported_at timestamptz, status text, unit text,
                confirmation_status text, interval_semantics text, time_zone_status text)""")
            self.assertIsNone(store.catalog_in_snapshot(conn)["latest_date"])
            for rev, start, end, through in (
                (1, "2026-11-05", "2026-11-06", "2026-11-06"),
                (2, "2026-11-01", "2026-11-02", "2026-11-06"),
                (3, "2026-11-07", "2026-11-07", "2026-11-07"),
            ):
                conn.execute("""INSERT INTO archive_files (revision, sha256, date_from, date_to)
                                VALUES (%s, %s, %s, %s)""", (rev, str(rev) * 64, start, end))
                catalog = store.catalog_in_snapshot(conn)
                latest = catalog["revisions"][0]
                self.assertEqual((latest["date_from"], latest["date_to"]), (start, end))
                self.assertEqual(latest["snapshot_date_to"], through)
                self.assertEqual(catalog["latest_date"], through)
            self.assertEqual([r["snapshot_date_to"] for r in catalog["revisions"]],
                             ["2026-11-07", "2026-11-06", "2026-11-06"])


class HainanNameDirectory(unittest.TestCase):
    def test_names_follow_revision_latest_named_day_and_meter_order(self):
        dsn = self.enterContext(temporary_database("hainan_names"))
        with psycopg.connect(dsn, row_factory=dict_row) as conn:
            conn.execute("""CREATE TEMP TABLE meter_day_versions
                         (user_code text, user_name text, reading_date date, first_revision int,
                          next_revision int, account text, meter text)""")
            conn.execute("""INSERT INTO meter_day_versions VALUES
                ('a','retired','2026-11-08',1,2,'01','01'),
                ('a','new','2026-11-04',2,NULL,'01','01'),
                ('a','other','2026-11-04',2,NULL,'01','02'),
                ('a','   ','2026-11-07',2,NULL,'01','01'),
                ('b',NULL,'2026-11-05',1,NULL,'01','01'),
                ('c','future','2026-11-09',3,NULL,'01','01')""")
            self.assertEqual(store._names(conn, {}, 1, None), {"a": "retired"})
            self.assertEqual(store.name_directory(conn, 2), [{"user_code": "a", "company_name": "new"},
                                                             {"user_code": "b", "company_name": None}])
            self.assertEqual(store._names(conn, {}, 2, iter(["a", "b", "missing", "a"])), {"a": "new"})
            self.assertEqual(store.name_directory(conn, 3, []), [])
            self.assertEqual(store._names(conn, {}, 3, ["c"]), {"c": "future"})


class HainanAccountRollup(unittest.TestCase):
    def test_account_days_group_meters_and_keep_missing_account_partial(self):
        dsn = self.enterContext(temporary_database("hainan_accounts"))
        with psycopg.connect(dsn) as conn:
            conn.execute("""CREATE TEMP TABLE meter_day_versions
                         (user_code text, reading_date date, first_revision int, next_revision int,
                          account text, meter text, daily_amount numeric, amounts numeric[])""")
            conn.execute("""INSERT INTO meter_day_versions VALUES
                ('u','2026-12-18',1,NULL,'A1','M1',1,array_fill(1::numeric,array[24])),
                ('u','2026-12-18',1,NULL,'A1','M2',2,array_fill(2::numeric,array[24])),
                ('u','2026-12-18',1,NULL,'A2','M3',4,array_fill(4::numeric,array[24])),
                ('u','2026-12-18',1,NULL,'A3','M4',NULL,array_fill(1::numeric,array[24])),
                ('v','2026-12-18',1,NULL,'A1','M5',8,array_fill(8::numeric,array[24]))""")
            rows = store._account_days(conn, date(2026, 12, 18), 1, user_codes=["u"])
        by_account = {row["account"]: row for row in rows}
        self.assertEqual(set(by_account), {"A1", "A2", "A3"})
        self.assertEqual(by_account["A1"]["daily_amount"], Decimal(3))
        self.assertEqual(by_account["A1"]["amounts"], [Decimal(3)] * 24)
        self.assertEqual(by_account["A1"]["record_status"], "VALID")
        self.assertEqual(by_account["A3"]["record_status"], "PARTIAL")
        self.assertIsNone(by_account["A3"]["daily_amount"])
