"""Upgrade real PostgreSQL schemas, including those initialized before the ledger existed."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import psycopg

from src import migrations
from tests.db_fixture import temporary_database


class Upgrades(TestCase):
    def setUp(self):
        self.dsn = self.enterContext(temporary_database("upgrade"))

    def test_read_only_check_concurrent_bootstrap_upgrade_and_retry(self):
        with self.assertRaisesRegex(ValueError, "尚未迁移"):
            migrations.migrate(self.dsn, check=True)
        with patch.object(migrations, "_STEPS", migrations._STEPS[:1]), ThreadPoolExecutor(2) as workers:
            self.assertEqual(list(workers.map(migrations.migrate, [self.dsn] * 2)), [1, 1])
        with self.assertRaisesRegex(ValueError, "待执行"):
            migrations.migrate(self.dsn, check=True)
        final = len(migrations._STEPS)
        for check in (False, False, True):
            self.assertEqual(migrations.migrate(self.dsn, check=check), final)
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM public.gridline_migrations").fetchone(), (final,))
            conn.execute("UPDATE public.gridline_migrations SET checksum='changed' WHERE version=1")
        with self.assertRaisesRegex(ValueError, "指纹"):
            migrations.migrate(self.dsn)

    def test_adopt_legacy_rows_and_reject_later_drift(self):
        with psycopg.connect(self.dsn) as conn:
            conn.execute(Path("src/forecast/candidates.sql").read_text())
            conn.execute("INSERT INTO forecast.candidates(candidate_id,payload) VALUES ('old','{}')")
        migrations.migrate(self.dsn)
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(conn.execute("SELECT candidate_id FROM forecast.candidates").fetchone(), ("old",))
            conn.execute("DROP INDEX forecast.candidates_business_day")
        with self.assertRaisesRegex(ValueError, "forecast.candidates"):
            migrations.migrate(self.dsn, check=True)

    def test_bad_legacy_structure_rolls_back_even_the_ledger(self):
        with psycopg.connect(self.dsn) as conn:
            conn.execute("CREATE SCHEMA forecast; CREATE TABLE forecast.review_notes (note text)")
        with self.assertRaisesRegex(ValueError, "forecast.review_notes"):
            migrations.migrate(self.dsn)
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(conn.execute("""
                SELECT to_regclass('public.gridline_migrations'), to_regnamespace('gd_settlement')
            """).fetchone(), (None, None))
