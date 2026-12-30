"""Local, single-file Guangdong receipts and recovery against an isolated database."""

import json
import os
from contextlib import redirect_stderr
from datetime import date
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import psycopg

from src import update_data
from src.markets.guangdong import store, sync
from src.markets.registry import sync_market
from tests.db_fixture import temporary_database
from tests.test_guangdong_corrections import seed, workbook


class ManualSettlement(TestCase):
    def setUp(self):
        self.app = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = self.app / "private-data/guangdong"
        seed(self.root)
        self.inbox = self.app / "inbox"
        (self.inbox / "settlements/files").mkdir(parents=True)
        self.file = workbook(self.inbox, "one.xlsx", ("20261102", 2))
        self.dest = self.root / "settlements/files" / self.file.name
        self.pending = self.root / ".pending-settlement"
        self.enterContext(patch.object(update_data, "ROOT", self.app))
        self.enterContext(patch.object(update_data.primary, "CONFIG", None))
        self.other = self.enterContext(patch.object(update_data, "_sync_inputs"))
        self.command = self.enterContext(patch.object(update_data, "_command"))
        self.enterContext(redirect_stderr(StringIO()))

    def database(self):
        self.dsn = self.enterContext(temporary_database("gd_manual"))
        store.import_exports(self.dsn, self.root)
        self.enterContext(patch.object(update_data, "local_connection", return_value=self.dsn))

    def run_file(self, *flags, path=None):
        args = ["update-data", "--settlement-file", str(path or self.file), *flags]
        with patch("sys.argv", args):
            update_data.main()

    def test_only_selected_original_imported_and_retry_after_rename_keeps_revision(
        self,
    ):
        self.database()
        other = workbook(self.root, "untouched.xlsx", ("20261103", 8))
        original = self.file.read_bytes()
        self.run_file("--market", "guangdong", "--review")
        self.command.assert_called_once_with(
            "forward_validation",
            "--guangdong-review",
            "--score-only-market=guangdong",
        )
        self.other.assert_not_called()
        self.assertEqual(self.dest.read_bytes(), original)
        self.assertEqual(self.file.read_bytes(), original)
        self.assertTrue(other.exists())
        if os.name == "posix":  # Windows uses the destination directory's inherited ACL.
            self.assertEqual(self.dest.stat().st_mode & 0o777, 0o600)
        self.assertNotEqual(self.dest.stat().st_ino, self.file.stat().st_ino)
        renamed = self.file.rename(self.file.with_name("renamed.xlsx"))
        self.run_file("--market", "guangdong", "--review", path=renamed)
        self.assertFalse(self.dest.with_name(renamed.name).exists())
        self.assertEqual(self.command.call_count, 2)
        with psycopg.connect(self.dsn) as db:
            row = db.execute("""
                SELECT f.details->>'source_path', a.summary->>'input_directory'
                FROM gd_settlement.source_files f JOIN gd_settlement.archive_snapshots a USING(snapshot_id)
                WHERE f.source_file='one.xlsx'
            """).fetchall()
            self.assertEqual(row, [(str(self.dest), str(self.dest.parent))])
        self.assertEqual(store.get_catalog(self.dsn)["latest_date"], "2026-11-02")
        self.assertEqual(len(store.get_catalog(self.dsn)["revisions"]), 2)
        self.assertEqual(store.import_exports(self.dsn, self.root)["status"], "unchanged")

    def test_modified_registered_file_is_rejected_before_parsing(self):
        self.database()
        original = self.root / "settlements/files/initial.xlsx"
        original.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "已登记原件被修改"):
            sync.sync(self.root, self.dsn)
        self.assertFalse(self.pending.exists())
        self.assertEqual(len(store.get_catalog(self.dsn)["revisions"]), 1)

    def test_reject_incomplete_or_conflicting_input_without_staging_or_scoring(self):
        self.database()
        missing = workbook(self.inbox, "missing.xlsx", ("20261102", None))
        collision = workbook(self.inbox, "initial.xlsx", ("20261102", 9))
        link = self.file.with_name("link.xlsx")
        link.symlink_to(self.file)
        for path, reason in (
            (missing, "缺值或电量无效"),
            (collision, "同名文件"),
            (link, "手工导出"),
            (self.file.with_suffix(".csv"), "手工导出"),
        ):
            with (
                self.subTest(path=path),
                self.assertLogs(update_data.logger, "ERROR") as log,
                self.assertRaises(SystemExit),
            ):
                self.run_file("--market", "guangdong", "--review", path=path)
            self.assertIn(reason, log.output[-1])
        self.command.assert_not_called()
        self.other.assert_not_called()
        self.assertFalse(self.pending.exists())
        self.assertEqual([p.name for p in self.dest.parent.iterdir()], ["initial.xlsx"])
        self.assertEqual(
            json.loads((self.root / "资料保留清单.json").read_text())["current_snapshot"],
            "s1",
        )

    def test_recover_same_receipt_before_and_after_commit(self):
        self.database()
        with (
            patch.object(store, "_check_versions", side_effect=RuntimeError("before commit")),
            self.assertRaises(RuntimeError),
        ):
            sync.sync(self.root, self.dsn, workbook=self.file)
        self.assertTrue(self.pending.exists())
        self.assertEqual(len(store.get_catalog(self.dsn)["revisions"]), 1)
        other = workbook(self.inbox, "another.xlsx", ("20261103", 8))
        with self.assertRaisesRegex(ValueError, "待恢复"):
            sync.sync(self.root, self.dsn, workbook=other)
        self.assertEqual(len(store.get_catalog(self.dsn)["revisions"]), 1)
        sync.publish(self.root, self.pending, self.dsn)  # Process stopped between commit and cleanup.
        self.assertEqual(len(store.get_catalog(self.dsn)["revisions"]), 2)
        recovered = sync.sync(self.root, self.dsn, workbook=self.file)
        self.assertEqual((recovered["status"], recovered["revision"]), ("recovered", 2))
        self.assertFalse(self.pending.exists())
        self.assertEqual(len(store.get_catalog(self.dsn)["revisions"]), 2)
        self.assertEqual(self.dest.read_bytes(), self.file.read_bytes())
        self.assertEqual(Decimal(store.get_day(self.dsn, date(2026, 11, 2), 2)["total_mwh"]), 48)
        self.assertFalse(self.dest.with_name(other.name).exists())

    def test_receipt_separates_corrections_and_duplicates_and_rejects_stale_catalog(self):
        self.database()
        revision = workbook(self.inbox, "correction.xlsx", ("20261101", 3), ("20261102", 0))
        saved = sync.sync(self.root, self.dsn, workbook=revision)
        self.assertEqual(
            (saved["status"], saved["through"], saved["revision"]), ("imported", "2026-11-02", 2)
        )
        self.assertEqual(
            (saved["added_user_days"], saved["corrected_user_days"], saved["unchanged_user_days"]), (1, 1, 0)
        )
        same = sync.sync(self.root, self.dsn, workbook=revision)
        self.assertEqual(
            (same["status"], same["revision"], same["sha256"]), ("duplicate", 2, saved["sha256"])
        )
        with patch.object(store, "get_catalog", return_value={"revisions": [{"snapshot_id": "stale"}]}):
            for path in (revision, self.file):
                with self.subTest(path=path), self.assertRaisesRegex(ValueError, "修订不一致"):
                    sync.sync(self.root, self.dsn, workbook=path)
        self.assertFalse(self.pending.exists())
        self.assertFalse(self.dest.exists())

    def test_manual_only_local_only_and_guangdong_only(self):
        for flags in (
            [],
            ["--market", "guangdong"],
            ["--market", "hainan", "--review"],
            ["--market", "guangdong", "--review", "--scheduled"],
            ["--market", "guangdong", "--review", "--only", "weather"],
        ):
            with self.subTest(flags=flags), self.assertRaises(SystemExit):
                self.run_file(*flags)
        with (
            patch.object(update_data.primary, "CONFIG", True),
            patch.object(update_data.primary, "local_business", return_value=False),
            self.assertRaises(SystemExit),
        ):
            self.run_file("--market", "guangdong", "--review")
        with self.assertRaisesRegex(ValueError, "仅用于广东"):
            sync_market("hainan", self.root, "unused", workbook=self.file)
        self.other.assert_not_called()
        self.command.assert_not_called()
        self.assertFalse((self.app / ".local/update-runs").exists())
