"""Offline workbook contracts, protected auth loading, and idempotent snapshots."""

from datetime import datetime
from hashlib import sha256
from io import BytesIO
import re
from zipfile import ZipFile
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from openpyxl import Workbook
import psycopg

from src.migrations import migrate
from src.upstream import datasets
from src.upstream.client import Downloaded, UpstreamClient, UpstreamError, UpstreamNoData, load_target
from src.upstream.store import restore_batch, snapshot
from src.upstream.sync import import_file, sync_all
from tests.db_fixture import temporary_database

CLOCK = [f"{hour:02d}:00" for hour in range(24)]


def book(headers, rows, title="数据"):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = title
    sheet.append(headers)
    for row in rows:
        sheet.append(row)
    stream = BytesIO()
    workbook.save(stream)
    workbook.close()
    return stream.getvalue()


def customer_workbook(rows=None):
    rows = rows or [
        [datetime(2026, 1, 1), 24, *([1] * 24)],
        [datetime(2026, 1, 3), 48, *([2] * 24)],
    ]
    return book(["日期", "总电量", *CLOCK], rows, "中能天枢-海南_客户分时负荷汇总")


def market_workbook():
    prices = [-57.0, *([100.0] * 23)]
    energy = [*([5000.0] * 24)]
    return book(
        ["日期", "电价", *CLOCK, "电量", *CLOCK],
        [[datetime(2026, 1, 1), None, *prices, None, *energy]],
        "海南全市场电量电价数据",
    )


CONTRACT_2026_HEADERS = [
    "售电公司名称", "零售用户名称", "统一社会信用代码", "合同开始日期", "合同结束日期",
    "零售合同编号", "合同名称", "合同状态", "签订日期", "合同申报人", "申报时间", "变更次数",
    "解除状态", "解除生效日期", "零售用户编码", "固定电价", "联动标的", "固价比例", "联动比例",
    "服务费", "服务费比例", "合同电量（兆瓦时）", "现货联动电价模式", "是否参与绿电",
]
CONTRACT_2027_HEADERS = [
    "售电公司名称", "零售用户编码", "零售用户名称", "统一社会信用代码", "合同开始日期",
    "合同结束日期", "交易总电量", "是否参与绿电", "绿色电力环境价值偏差补偿价格",
    "绿色环境价值偏差补偿比例", "中长期合同价格权重x", "现货市场价格权重y", "固定价格权重z",
    "浮动价差", "固定价格均价", *(f"{hour}时" for hour in range(24)),
    "零售合同编号", "合同名称", "合同状态", "签订日期", "合同申报人", "申报时间", "变更次数",
    "解除状态", "解除生效日期",
]


def contract_2026_workbook():
    row = [
        "测试售电公司", "测试用户", "TESTCODE", datetime(2026, 1, 1), datetime(2026, 12, 31),
        "LSHT-2026-1", "测试合同", "已确认", datetime(2025, 12, 1), None, None, 1,
        None, None, "U0001", 420.0, "日前综合", 0.9, None, None, None, 100.0,
        "日前市场出清加权平均价", "否",
    ]
    return book(CONTRACT_2026_HEADERS, [row], "2026中能天枢-海南_合同数据")


def contract_2027_workbook():
    row = [
        "测试售电公司", "U0002", "测试用户二", "TESTCODE2", datetime(2027, 1, 1),
        datetime(2027, 12, 31), 200.0, "否", None, None, 20.0, 20.0, 60.0,
        4.0, 430.0, *([430.0] * 24),
        "LSHT-2027-1", "测试合同二", "已确认", datetime(2026, 12, 17, 12, 30),
        "测试员", datetime(2026, 12, 17, 12, 20), 1, None, None,
    ]
    return book(CONTRACT_2027_HEADERS, [row], "中能天枢-海南_2027零售合同")


class DatasetContracts(TestCase):
    def test_customer_hourly_checks_sum_gap_and_unit_uncertainty(self):
        batch = datasets.parse_dataset("customer_hourly", customer_workbook(), "客户.xlsx")
        self.assertEqual(batch.row_count, 2)
        self.assertEqual(batch.checks["missing_dates"], ["2026-01-02"])
        self.assertTrue(batch.checks["total_matches_hourly_sum"])
        self.assertEqual(batch.checks["unit_status"], "NOT_STATED")
        self.assertEqual(batch.payload[1]["hours"], [2.0] * 24)
        with self.assertRaisesRegex(datasets.DatasetFormatError, "不一致"):
            datasets.parse_dataset(
                "customer_hourly",
                customer_workbook([[datetime(2026, 1, 1), 25, *([1] * 24)]]),
                "错误.xlsx",
            )
        with self.assertRaisesRegex(datasets.DatasetFormatError, "重复日期"):
            datasets.parse_dataset(
                "customer_hourly",
                customer_workbook([[datetime(2026, 1, 1), 24, *([1] * 24)]] * 2),
                "重复.xlsx",
            )

    def test_dates_must_parse_in_full(self):
        content = customer_workbook([["2026-01-04坏值", 24, *([1] * 24)]])
        with self.assertRaisesRegex(datasets.DatasetFormatError, "不是有效日期"):
            datasets.parse_dataset("customer_hourly", content, "客户.xlsx")

    def test_missing_or_understated_dimension_never_truncates_a_snapshot(self):
        original = customer_workbook()
        for dimension in (b"", b'<dimension ref="A1:Z2"/>'):
            stream = BytesIO()
            with ZipFile(BytesIO(original)) as source, ZipFile(stream, "w") as target:
                for name in source.namelist():
                    content = source.read(name)
                    if name == "xl/worksheets/sheet1.xml":
                        content, count = re.subn(rb"<dimension [^>]+/>", dimension, content)
                        self.assertEqual(count, 1)
                    target.writestr(name, content)
            batch = datasets.parse_dataset("customer_hourly", stream.getvalue(), "客户.xlsx")
            self.assertEqual(batch.row_count, 2)

    def test_corrupt_retained_file_cannot_back_a_new_receipt(self):
        root = Path(self.enterContext(TemporaryDirectory())) / "originals"
        root.mkdir()
        content = customer_workbook()
        target = root / (sha256(content).hexdigest() + ".xlsx")
        target.write_bytes(content[:80])
        with self.assertRaisesRegex(datasets.DatasetFormatError, "指纹不一致"):
            datasets_file = root.parent / "download.xlsx"
            datasets_file.write_bytes(content)
            import_file(None, "customer_hourly", datasets_file, root=root)
        self.assertEqual(target.read_bytes(), content[:80])

    def test_market_keeps_negative_prices_and_rejects_changed_columns(self):
        batch = datasets.parse_dataset("market_price_volume", market_workbook(), "市场.xlsx")
        self.assertEqual(batch.checks["negative_price_cells"], 1)
        self.assertEqual(batch.checks["missing_dates"], [])
        self.assertEqual(batch.payload[0]["prices"][0], -57.0)
        self.assertEqual(batch.checks["price_unit_status"], "NOT_STATED")
        broken = book(["日期", "电价", *CLOCK], [[datetime(2026, 1, 1), *([1] * 24)]], "海南全市场电量电价数据")
        with self.assertRaisesRegex(datasets.DatasetFormatError, "列结构变更"):
            datasets.parse_dataset("market_price_volume", broken, "错误.xlsx")

    def test_contracts_have_explicit_identities_and_hourly_prices(self):
        old = datasets.parse_dataset("retail_contracts_2026", contract_2026_workbook(), "2026.xlsx")
        new = datasets.parse_dataset("retail_contracts_2027", contract_2027_workbook(), "2027.xlsx")
        self.assertEqual(old.payload[0]["contract_no"], "LSHT-2026-1")
        self.assertEqual(old.payload[0]["fixed_price"], 420.0)
        self.assertEqual(old.checks["contract_energy_unit"], "MWh")
        self.assertEqual(new.payload[0]["hourly_prices"], [430.0] * 24)
        self.assertEqual(new.checks["energy_unit_status"], "NOT_STATED")
        self.assertEqual(new.payload[0]["declared_at"], "2026-12-17T12:20:00")

    def test_content_hash_ignores_export_time_but_tracks_values(self):
        first = datasets.parse_dataset("customer_hourly", customer_workbook(), "a.xlsx")
        second = datasets.parse_dataset("customer_hourly", customer_workbook(), "b.xlsx")
        changed = datasets.parse_dataset(
            "customer_hourly",
            customer_workbook([[datetime(2026, 1, 4), 24, *([1] * 24)]]),
            "c.xlsx",
        )
        self.assertEqual(first.content_sha256, second.content_sha256)
        self.assertNotEqual(first.content_sha256, changed.content_sha256)

    def test_wrong_province_workbook_with_identical_headers_is_rejected(self):
        wrong = book(["日期", "总电量", *CLOCK], [[datetime(2026, 1, 1), 24, *([1] * 24)]],
                     "江苏逸吉邦_客户分时负荷汇总")
        with self.assertRaisesRegex(datasets.DatasetFormatError, "工作表归属不符"):
            datasets.parse_dataset("customer_hourly", wrong, "异省.xlsx")


class AuthAndClient(TestCase):
    def target_file(self, payload, mode=0o600):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "ses-auth.json"
        path.write_text(json.dumps(payload))
        os.chmod(path, mode)
        return path

    def test_local_auth_requires_private_file_and_https(self):
        path = self.target_file({"target": {
            "base_url": "https://upstream.example.invalid", "headers": {"Authorization": "Bearer test-only"},
        }})
        target = load_target(path)
        self.assertEqual(target.base_url, "https://upstream.example.invalid")
        self.assertEqual(target.headers, (("Authorization", "Bearer test-only"),))
        with self.assertRaisesRegex(UpstreamError, "权限过宽"):
            load_target(self.target_file({"target": {
                "base_url": "https://upstream.example.invalid", "headers": {"Cookie": "x"},
            }}, 0o644))
        with self.assertRaisesRegex(UpstreamError, "HTTPS"):
            load_target(self.target_file({"target": {
                "base_url": "http://upstream.example.invalid", "headers": {"Cookie": "x"},
            }}))

    def test_client_refuses_unreviewed_paths_before_network(self):
        target = load_target(self.target_file({"target": {
            "base_url": "https://upstream.example.invalid", "headers": {"Authorization": "Bearer test-only"},
        }}))
        client = UpstreamClient(target)
        for path in ("/prod-api/../admin", "https://evil.invalid/prod-api/x", "/prod-api/x?y=1", "/other", "/prod-api/unlisted"):
            with self.subTest(path=path), self.assertRaisesRegex(UpstreamError, "路径"):
                client._request(path, accept="application/json", limit=100)

    def test_redirect_never_forwards_auth_or_follows_another_download(self):
        client = UpstreamClient(load_target(self.target_file({"target": {
            "base_url": "https://example.invalid", "headers": {"Cookie": "local-only"},
        }})))
        with patch("urllib.request.HTTPSHandler.https_open") as transport:
            transport.return_value = response = BytesIO()
            response.code = response.status = 302
            response.msg = "Found"
            response.info = lambda: {"location": "https://other.invalid/file"}
            with self.assertRaisesRegex(UpstreamError, "HTTP 302"):
                client.download("/prod-api/sys/data-dl/ea")
            transport.assert_called_once()

    def test_download_classifies_business_empty_data_and_keeps_other_errors(self):
        target = load_target(self.target_file({"target": {
            "base_url": "https://upstream.example.invalid", "headers": {"Authorization": "Bearer test-only"},
        }}))
        client = UpstreamClient(target)
        with patch.object(client, "_request", return_value=(
                json.dumps({"code": 500, "msg": "没有2027年度合同数据"}).encode(), {}, 200)):
            with self.assertRaises(UpstreamNoData):
                client.download("/prod-api/sys/data-dl/retail-contract")
        with patch.object(client, "_request", return_value=(
                json.dumps({"code": 500, "msg": "数据库连接失败"}).encode(), {}, 200)):
            with self.assertRaises(UpstreamError) as error:
                client.download("/prod-api/sys/data-dl/retail-contract")
            self.assertNotIsInstance(error.exception, UpstreamNoData)
            self.assertNotIn("数据库连接失败", str(error.exception))
        for payload in ({"code": 401, "msg": "没有权限访问数据"}, {"code": 200, "msg": "异常"}):
            with patch.object(client, "_request", return_value=(json.dumps(payload).encode(), {}, 200)):
                with self.assertRaises(UpstreamError) as error:
                    client.download("/prod-api/sys/data-dl/retail-contract")
                self.assertNotIsInstance(error.exception, UpstreamNoData)


class FakeClient:
    def __init__(self, files):
        self.files = files
        self.calls = []

    def download(self, path):
        self.calls.append(path)
        content, filename = self.files[path]
        if content is None:
            raise UpstreamNoData("上游当前没有该数据集")
        return Downloaded(content, filename, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


class SnapshotIntegration(TestCase):
    def test_sync_is_paced_idempotent_and_replaces_current_rows_atomically(self):
        dsn = self.enterContext(temporary_database("upstream"))
        migrate(dsn)
        files = {
            "/prod-api/sys/data-dl/ea": (customer_workbook(), "客户.xlsx"),
            "/prod-api/sys/data-dl/eap": (market_workbook(), "市场.xlsx"),
            "/prod-api/sys/data-dl/retail-contract": (contract_2026_workbook(), "2026.xlsx"),
            "/prod-api/hn/data-dl/retail-contract-2027": (contract_2027_workbook(), "2027.xlsx"),
        }
        fake = FakeClient(dict(files))
        root = Path(self.enterContext(TemporaryDirectory())) / "originals"
        slept = []
        first = sync_all(dsn, client=fake, root=root, sleep=slept.append)
        self.assertEqual([item["status"] for item in first], ["created"] * 4)
        self.assertEqual(slept, [3.0, 3.0, 3.0])
        self.assertEqual(len(fake.calls), 4)
        self.assertEqual(len(list(root.iterdir())), 4)
        snap = snapshot(dsn)
        with patch("src.upstream.store.projection", side_effect=AssertionError("摘要不应载入明细")):
            summary = snapshot(dsn, details=False)
        self.assertEqual(summary["datasets"], snap["datasets"])
        self.assertNotIn("retail_contracts", summary)
        self.assertEqual(len(snap["customer_hourly"]), 2)
        self.assertEqual(len(snap["market_hourly"]), 1)
        self.assertEqual(len(snap["retail_contracts"]["2026"]), 1)
        self.assertEqual(len(snap["retail_contracts"]["2027"]), 1)
        self.assertEqual(snap["customer_hourly"][0]["total"], 24.0)

        with self.assertRaises(psycopg.errors.ForeignKeyViolation), psycopg.connect(dsn) as conn:
            conn.execute("""
                UPDATE upstream_data.customer_hourly
                SET batch_id = (SELECT batch_id FROM upstream_data.market_hourly LIMIT 1)
            """)

        second = sync_all(dsn, client=fake, root=root, sleep=lambda _: None)
        self.assertEqual([item["status"] for item in second], ["unchanged"] * 4)
        self.assertEqual(len(list(root.iterdir())), 4)

        # A later snapshot removes a date no longer supplied upstream; historical payload remains.
        fake.files["/prod-api/sys/data-dl/ea"] = (
            customer_workbook([[datetime(2026, 1, 4), 24, *([1] * 24)]]), "客户-新.xlsx")
        changed = sync_all(dsn, client=fake, only=["customer_hourly"], root=root, sleep=lambda _: None)
        self.assertEqual(changed[0]["status"], "updated")
        snap = snapshot(dsn)
        self.assertEqual([row["date"] for row in snap["customer_hourly"]], ["2026-01-04"])
        with psycopg.connect(dsn) as conn:
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM upstream_data.sync_batches WHERE dataset='customer_hourly'"
            ).fetchone()[0], 2)

        # A business-level "no data" response is recorded without erasing the verified snapshot.
        fake.files["/prod-api/sys/data-dl/eap"] = (None, None)
        absent = sync_all(dsn, client=fake, only=["market_price_volume"], root=root, sleep=lambda _: None)
        self.assertEqual(absent[0]["status"], "no_data")
        self.assertEqual(len(snapshot(dsn)["market_hourly"]), 1)

        # Offline recovery uses the same parser, hash identity, and original retention.
        source = Path(self.enterContext(TemporaryDirectory())) / "recovered.xlsx"
        source.write_bytes(customer_workbook())
        imported = import_file(dsn, "customer_hourly", source, root=root)
        self.assertEqual(imported["status"], "updated")
        self.assertEqual([row["date"] for row in snapshot(dsn)["customer_hourly"]], ["2026-01-01", "2026-01-03"])
        restored = restore_batch(dsn, "customer_hourly", changed[0]["batch_id"])
        self.assertEqual(restored["status"], "restored")
        self.assertEqual([row["date"] for row in snapshot(dsn)["customer_hourly"]], ["2026-01-04"])

        wrong = book(["日期", "总电量", *CLOCK], [[datetime(2026, 1, 1), 24, *([1] * 24)]],
                     "江苏逸吉邦_客户分时负荷汇总")
        fake.files["/prod-api/sys/data-dl/ea"] = (wrong, "异省.xlsx")
        refused = sync_all(dsn, client=fake, only=["customer_hourly"], root=root, sleep=lambda _: None)
        self.assertEqual(refused[0]["status"], "failed")
        self.assertIn("工作表归属不符", refused[0]["message"])
        rejected = sha256(wrong).hexdigest() + ".xlsx"
        self.assertFalse((root / rejected).exists())
        self.assertEqual((root.parent / "quarantine" / rejected).read_bytes(), wrong)
        self.assertEqual([row["date"] for row in snapshot(dsn)["customer_hourly"]], ["2026-01-04"])

        active = next(item for item in snapshot(dsn)["datasets"] if item["key"] == "customer_hourly")
        self.assertEqual(active["batch_id"], restored["batch_id"])
        self.assertEqual(active["rows"], 1)
        self.assertEqual(active["date_from"], "2026-01-04")
        # Deduplicate against the restored data, even if the latest receipt differs.
        replay = import_file(dsn, "customer_hourly", source, root=root)
        self.assertEqual(replay["status"], "updated")
        self.assertEqual(len(snapshot(dsn)["customer_hourly"]), 2)
        self.assertEqual(import_file(dsn, "customer_hourly", source, root=root)["status"], "unchanged")

    def test_invalid_refresh_keeps_the_last_verified_snapshot(self):
        dsn = self.enterContext(temporary_database("upstream_refresh"))
        migrate(dsn)
        before = snapshot(dsn)
        self.assertEqual(before["datasets"], [])
        self.assertEqual(before["customer_hourly"], [])
        root = Path(self.enterContext(TemporaryDirectory()))
        source = root / "customer.xlsx"
        source.write_bytes(customer_workbook())
        result = import_file(dsn, "customer_hourly", source, root=root / "originals")
        self.assertEqual(result["status"], "created")
        verified = snapshot(dsn)
        self.assertEqual([str(row["date"]) for row in verified["customer_hourly"]],
                         ["2026-01-01", "2026-01-03"])
        source.write_bytes(customer_workbook([[datetime(2026, 1, 4), 24, *([1] * 23)]]))
        with self.assertRaises(ValueError):
            import_file(dsn, "customer_hourly", source, root=root / "originals")
        self.assertEqual(snapshot(dsn), verified)
