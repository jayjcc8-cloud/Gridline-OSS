"""Exercise successive Guangdong replacement files through the staging and publication path."""

from datetime import date
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from openpyxl import Workbook
import psycopg

from src.markets import HOURS
from src.markets.guangdong import build_exports as exports, store, sync
from tests.db_fixture import temporary_database


def workbook(root, name, *entries):
    book = Workbook()
    sheet = book.active
    sheet.title = Path(name).stem
    sheet.append(["电力用户编码", "电力用户名称", "日期", *HOURS])
    for day, amount in entries:
        sheet.append(["A", "测试户", day, *([amount] * 24)])
    path = root / "settlements/files" / name
    book.save(path)
    return path


def seed(root, *, missing_curve=False):
    (root / "settlements/files").mkdir(parents=True)
    source = workbook(root, "initial.xlsx", ("20261101", 1))
    digest = exports.sha256_file(source)
    manifest = {"current_snapshot": "s1", "settlement_batches": [{"revision": 1, "date_from": "2026-11-01", "inputs": []}],
                "settlement_files": [{"registered_sha256": digest,
                                      "file": {"sha256": digest, "path": "settlements/files/initial.xlsx"}}]}
    (root / "资料保留清单.json").write_text(json.dumps(manifest))
    day = "2026-11-01"
    key = dict(electricity_user_code="A", reading_date=day, first_revision="1", next_revision="")
    initial = {
        "archive_snapshots": dict(snapshot_id="s1", generated_at="", ingested_at="", date_from=day, date_to=day, summary="{}"),
        "settlement_batches": dict(snapshot_id="s1", revision="1"),
        "source_files": dict(snapshot_id="s1", source_file=source.name, sha256=digest, details="{}"),
        "settlement_day_versions": dict(**key, record_status="VALID", value_sum_raw="24", details="{}"),
        "settlement_curve_versions": dict(**key, amounts="{" + ",".join(["1"] * 24) + "}"),
        "semantics_confirmations": dict(confirmation_id="c1", scope="baseline", unit="MWh", measure_type="ENERGY",
                                       interval_semantics="HOUR_STARTING", status="APPLIED", details="{}", imported_at="",
                                       version="v1", supersedes="", superseded_by=""),
        "user_profiles": dict(snapshot_id="s1", electricity_user_code="A", company_name="测试户", first_seen=day,
                              last_seen=day, observed_days="1", latest_day_present="t", attributes="{}"),
    }
    tables = []
    if missing_curve:
        initial["settlement_day_versions"].update(record_status="INVALID", value_sum_raw="")
    for name, row in initial.items():
        folder = "users" if name == "user_profiles" else "settlements"
        file = f"{folder}/database/{name}.csv.gz"
        (root / file).parent.mkdir(parents=True, exist_ok=True)
        rows = [] if missing_curve and name == "settlement_curve_versions" else [row]
        exports.write_gz_csv(root / file, row, rows)
        tables.append({"文件": file, "字段": list(row), "行数": len(rows), "解压后SHA256": exports.decompressed_sha(root / file)})
    (root / "数据库导出清单.json").write_text(json.dumps({"数据表": tables}))


class GuangdongCorrections(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()

    def test_reissue_keeps_archive_end_and_retries_without_duplicating_semantics(self):
        seed(self.root)
        dsn = self.enterContext(temporary_database("gd_reissue"))
        store.import_exports(dsn, self.root)
        for i, (day, amount) in enumerate([("20261102", 2), ("20261101", 3), ("20261102", 4), ("20261102", 4)]):
            workbook(self.root, f"{i}.xlsx", (day, amount))
            self.assertEqual(sync.sync(self.root, dsn), "2026-11-02")
            with psycopg.connect(dsn) as conn:
                active = conn.execute("SELECT scope FROM gd_settlement.semantics_confirmations WHERE status='APPLIED'").fetchall()
                self.assertEqual(conn.execute("SELECT max(revision) FROM gd_settlement.settlement_batches").fetchone()[0], i + 2)
                self.assertEqual(conn.execute("SELECT count(*) FROM gd_settlement.semantics_confirmations").fetchone()[0], 2)
            self.assertEqual(active, [("ALL_CURRENT_SOURCE_WORKBOOKS_2026-11-01_TO_2026-11-02",)])
        self.assertEqual(sync.sync(self.root, dsn), "2026-11-02")
        self.assertEqual(store.import_exports(dsn, self.root)["status"], "unchanged")
        for day, revision, amount in ((1, 1, 1), (1, 3, 3), (2, 2, 2), (2, 4, 4), (2, 5, 4)):
            actual = store.get_day(dsn, date(2026, 11, day), revision)
            self.assertEqual(Decimal(actual["total_mwh"]), amount * 24)
        self.assertFalse((self.root / ".pending-settlement").exists())

    def test_missing_curve_can_be_replaced_without_duplicate_day_versions(self):
        seed(self.root, missing_curve=True)
        dsn = self.enterContext(temporary_database("gd_missing"))
        store.import_exports(dsn, self.root)
        workbook(self.root, "new.xlsx", ("20261102", -1))
        sync.sync(self.root, dsn)
        with psycopg.connect(dsn) as conn:
            summary = conn.execute("""SELECT summary FROM gd_settlement.archive_snapshots
                JOIN gd_settlement.settlement_batches USING(snapshot_id) WHERE revision=2""").fetchone()[0]
        manifest = json.loads((self.root / "数据库导出清单.json").read_text())
        entry = next(t for t in manifest["数据表"] if t["文件"].endswith("user_profiles.csv.gz"))
        profile = json.loads(exports.read_gz_csv(self.root / entry["文件"], entry["字段"])[-1]["attributes"])
        self.assertEqual((summary["invalid_days"], summary["negative_points"], summary["hourly_observations"]), (1, 24, 24))
        self.assertEqual((profile["observed_days"], profile["valid_daily_records"], profile["mean_daily_value"]), (2, 1, "-24"))
        workbook(self.root, "received.xlsx", ("20261101", 2))
        sync.sync(self.root, dsn)
        with psycopg.connect(dsn) as conn:
            versions = conn.execute("""SELECT first_revision, next_revision, record_status
                FROM gd_settlement.settlement_day_versions WHERE reading_date='2026-11-01' ORDER BY first_revision""").fetchall()
        self.assertEqual(versions, [(1, 3, "INVALID"), (3, None, "VALID")])
        self.assertEqual(Decimal(store.get_day(dsn, date(2026, 11, 1), 3)["total_mwh"]), 48)

    def test_duplicate_days_fail_before_the_bundle_is_published(self):
        seed(self.root)
        file = workbook(self.root, "repeat.xlsx", ("20261102", 2), ("20261102", 3))
        with self.assertRaisesRegex(ValueError, "重复户日"):
            exports.parse_workbook(file)

    def test_empty_or_incomplete_workbooks_cannot_supply_zero_readings(self):
        seed(self.root)
        for rows in [(), (("20261102", None),), (("20261102", "NaN"),)]:
            with self.subTest(rows=rows), self.assertRaisesRegex(ValueError, "缺少结算数据行|缺值或电量无效"):
                exports.parse_workbook(workbook(self.root, "incomplete.xlsx", *rows))
        with self.assertRaisesRegex(ValueError, "日期无效"):
            exports.parse_workbook(workbook(self.root, "short.xlsx", ("2026112", 1)))
