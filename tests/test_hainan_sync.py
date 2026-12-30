"""Interrupted Hainan archive publication against a disposable database and workbooks."""

from datetime import date, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from openpyxl import Workbook
import psycopg

from src.markets.hainan import store, sync, workbook
from tests.db_fixture import temporary_database


class HainanArchiveFixture(unittest.TestCase):
    def setUp(self):
        self.dsn = self.enterContext(temporary_database("hn_sync"))
        self.workspace = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.write_archive(self.workspace)
        store.import_archive(self.dsn, self.root)

    def write_archive(self, home):
        self.root = home / "private-data/hainan/settlements"
        self.root.mkdir(parents=True)
        self.path = self.root / "原件清单.json"
        (self.root / "daily-exports").mkdir()
        first = self.write_day("2026-12-01", "A")
        self.original = {
            "entries": [{"archive_path": first.relative_to(self.root).as_posix(), "kind": "daily-export",
                         "sha256": sha256(first.read_bytes()).hexdigest(), "primary_sheet": "电力用户日分时电量",
                         "dates": [["2026-12-01"] * 2], "quality": {"rows": 1}}],
            "source_root": str(self.root),
            "coverage": {"2026-12": {key: sync.ranges([date(2026, 12, 1)])
                                     for key in ("dates", "daily_export_dates")}},
            "counts": {"source_workbooks": 1, "unique_sha256": 1, "unique_settlement_dates": 1,
                       "original_bytes": first.stat().st_size, "archived_original_bytes": first.stat().st_size,
                       "file_kinds": {"daily-export": 1}, "distinct_user_codes_in_originals": 1},
            "quality_all_files": {"rows": 1, "complete_24_rows": 1, "extra_rows_with_repeated_key": 0,
                                  "rows_with_confirmation_time": 0},
            "confirmation_status_all_files": {"未确认": 1},
        }
        self.path.write_text(json.dumps(self.original), encoding="utf-8")

    def write_day(self, day, user):
        book = Workbook()
        sheet = book.active
        sheet.title = "电力用户日分时电量"
        sheet.append(["结算日期", *workbook.ID_FIELDS, "确认状态", "结算批次号", "确认时间", "日电量", *workbook.HOURS])
        sheet.append([day, user, user, "账户", "计量点", "表", "未确认", "批次", None, 24, *[1] * 24])
        path = self.root / "daily-exports" / f"{day}-{user}.xlsx"
        book.save(path)
        book.close()
        return path


class HainanSyncRecovery(HainanArchiveFixture):
    def receipt(self):
        with psycopg.connect(self.dsn) as conn:
            return conn.execute("SELECT fingerprint, manifest FROM hn_settlement.archive_import").fetchone()

    def interrupted_import(self):
        class ImportDate(date):
            @classmethod
            def today(cls):
                return date.today() - timedelta(days=1)

        third = self.write_day("2026-12-03", "B")
        with patch.object(sync, "date", ImportDate), patch.object(Path, "replace", side_effect=OSError("发布中断")):
            with self.assertRaisesRegex(OSError, "发布中断"):
                sync.sync(self.root, self.dsn)
        self.assertEqual(json.loads(self.path.read_text()), self.original)
        receipt = self.receipt()
        self.assertEqual(len(receipt[1]["entries"]), 2)
        return third, receipt

    def test_retry_publishes_exact_committed_manifest_once_across_dates(self):
        _, receipt = self.interrupted_import()
        for _ in range(2):
            self.assertEqual(sync.sync(self.root, self.dsn), "2026-12-03")
            self.assertEqual(self.receipt(), receipt)
            self.assertEqual(json.loads(self.path.read_text()), receipt[1])
        self.assertEqual(store.import_archive(self.dsn, self.root),
                         {"status": "unchanged", "revisions": 2, "rows": 2, "dates": 2})
        self.write_day("2026-12-04", "C")
        self.assertEqual(sync.sync(self.root, self.dsn), "2026-12-04")
        manifest = self.receipt()[1]
        self.assertEqual(manifest, json.loads(self.path.read_text()))
        self.assertEqual(len(manifest["entries"]), 3)
        self.assertEqual(manifest["counts"]["distinct_user_codes_in_originals"], 3)

    def test_recovery_preserves_diverging_manifest_for_inspection(self):
        _, receipt = self.interrupted_import()
        self.original["entries"][0]["archive_path"] = "其他底稿.xlsx"
        self.path.write_text(json.dumps(self.original), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "前缀不符"):
            sync.sync(self.root, self.dsn)
        self.assertEqual(json.loads(self.path.read_text()), self.original)
        self.assertEqual(self.receipt(), receipt)

    def test_retry_verifies_committed_original_then_rejects_late_files(self):
        third, receipt = self.interrupted_import()
        content = third.read_bytes()
        third.write_bytes(b"unexpected content")
        with self.assertRaisesRegex(ValueError, "核对原件"):
            sync.sync(self.root, self.dsn)
        self.assertEqual(json.loads(self.path.read_text()), self.original)
        third.write_bytes(content)
        for day in ("2026-12-02", "2026-12-03"):
            late = self.write_day(day, "C")
            with self.assertRaisesRegex(ValueError, "与历史日期重叠"):
                sync.sync(self.root, self.dsn)
            self.assertEqual(json.loads(self.path.read_text()), receipt[1])
            self.assertEqual(self.receipt(), receipt)
            late.unlink()

    def test_backfilled_daily_file_appends_after_late_customer_history(self):
        late_file = self.root / "customer-history" / "历史客户.xlsx"
        late_file.parent.mkdir(parents=True)
        book = Workbook()
        sheet = book.active
        sheet.title = "主表"
        sheet.append(["结算日期", *workbook.ID_FIELDS, "确认状态", "结算批次号", "日电量", *workbook.HOURS])
        sheet.append(["2026-03-01", "H", "历史户", "账户", "计量点", "表", "超时确认", "批次", 24, *[1] * 24])
        book.save(late_file)
        book.close()
        entry = {
            "archive_path": "customer-history/历史客户.xlsx",
            "kind": "customer-history",
            "sha256": sha256(late_file.read_bytes()).hexdigest(),
            "primary_sheet": "主表",
            "dates": [["2026-03-01", "2026-03-01"]],
            "quality": {"rows": 1},
            "available_at": "2026-12-22T10:00:00+08:00",
            "availability_basis": "本机登记晚到历史补件",
        }
        manifest = json.loads(self.path.read_text())
        manifest["entries"].append(entry)
        manifest["counts"]["unique_sha256"] += 1
        manifest["counts"]["unique_settlement_dates"] += 1
        self.path.write_text(json.dumps(manifest), encoding="utf-8")
        store.import_archive(self.dsn, self.root)
        self.write_day("2026-12-19", "C")

        class ReceivedAt(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 22, 12, 0, tzinfo=tz)

        with patch.object(sync, "datetime", ReceivedAt):
            self.assertEqual(sync.sync(self.root, self.dsn), "2026-12-19")
        with psycopg.connect(self.dsn) as conn:
            rows = conn.execute("""
                SELECT revision, kind, available_at FROM hn_settlement.archive_files ORDER BY revision
            """).fetchall()
        self.assertEqual([(row[0], row[1]) for row in rows],
                         [(1, "daily-export"), (2, "customer-history"), (3, "daily-export")])
        self.assertEqual(rows[-1][2], datetime(2026, 12, 22, 4, 0, tzinfo=rows[-1][2].tzinfo))
