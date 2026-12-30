"""Read-only source selection, literal hourly fields and content checks for Hainan settlement archives."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

import psycopg
from unittest.mock import patch

from openpyxl import Workbook, load_workbook

from tests.db_fixture import temporary_database

from src.forecast import candidates, periods, review
from src import operations
from src.markets import inspection
from src.markets.hainan import settlements, store, workbook
from src.modeling.datasets import _curve
from src.portfolio.rosters import import_roster
from src.samples import load_sample_page


class HainanSettlementArchive(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.addCleanup(settlements._day_rows.cache_clear)
        mock_root = patch.object(settlements, "ARCHIVE", self.root)
        mock_root.start()
        self.addCleanup(mock_root.stop)
        self.day = date(2026, 11, 27)
        self.day_source = self.write_source("逐日.xlsx", "daily-export", [(self.day, "A", "01", "0.00")])
        self.month_source = self.write_source("整月.xlsx", "monthly-workbook", [
            (self.day, "A", "01", "0.75"), (self.day, "A", "02", None),
            (date(2026, 11, 28), "B", "01", "5.6"),
        ])
        ranges = [["2026-11-27", "2026-11-28"]]
        self.manifest = {"entries": [self.day_source, self.month_source],
                         "counts": {"unique_sha256": 2, "unique_settlement_dates": 2},
                         "coverage": {"2026-11": {"dates": {"count": 2, "ranges": ranges}}},
                         "overlap": {"2026-11": {"dates_with_differences": {"ranges": [[str(self.day)]*2]}}}}
        self.save_manifest()

    def save_manifest(self):
        (self.root / "原件清单.json").write_text(json.dumps(self.manifest), encoding="utf-8")

    def write_source(self, filename, kind, data):
        rows = [[day, code, "用户"+code, "0005", point, "点"+point, 120, first, *range(1,24), "未确认", "批次1"]
                for day, code, point, first in data]
        return self.write_point_rows(filename, kind, rows)

    def write_point_rows(self, filename, kind, data):
        book = Workbook()
        sheet = book.active
        sheet.title = "主表"
        sheet.append(["结算日期", *settlements.ID_FIELDS, "日电量", *settlements.HOURS, "确认状态", "结算批次号"])
        for row in data:
            sheet.append(row)
        path = self.root / filename
        book.save(path)
        book.close()
        digest = sha256(path.read_bytes()).hexdigest()
        dates = sorted({str(row[0]) for row in data})
        return {"archive_path": filename, "sha256": digest, "kind": kind, "primary_sheet": sheet.title,
                "date_count": len(dates), "dates": [[dates[0], dates[-1]]], "bytes": path.stat().st_size,
                "confirmation_status": {"未确认": len(data)}, "quality": {"rows": len(data)}}

    def test_exposes_versions_separately_and_preserves_native_point_rows(self):
        self.assertEqual(settlements.catalog()["date"], "2026-11-28")
        catalog = settlements.catalog(self.day)
        self.assertTrue(catalog["has_differences"])
        self.assertEqual([e["sha256"] for e in catalog["sources"]], [self.day_source["sha256"], self.month_source["sha256"]])
        self.assertEqual(settlements.catalog(date(2026,11,30))["sources"], [])
        daily = settlements.readings(self.day_source["sha256"], self.day)
        self.assertIsNone(daily["unit"])
        self.assertEqual(daily["rows"][0]["hours"], ["0.00", *map(str,range(1,24))])
        monthly = settlements.readings(self.month_source["sha256"], self.day, q="用户A", limit=1, offset=1)
        self.assertEqual((monthly["matching_rows"],monthly["date_rows"]), (2,2))
        [point] = monthly["rows"]
        self.assertEqual((point["source_row"], point["account"], point["meter"], point["hours"][0]), (3,"0005","02",None))
        self.assertEqual(settlements.readings(self.month_source["sha256"], self.day, user_code="A", limit=1)["matching_rows"], 2)
        self.assertEqual(settlements.readings(self.month_source["sha256"], self.day, user_code="0005")["matching_rows"], 0)
        self.assertEqual(settlements.readings(self.month_source["sha256"], self.day, q="不存在")["matching_rows"], 0)
        with self.assertRaises(ValueError) as outside_date:
            settlements.readings(self.day_source["sha256"],date(2026,11,28))

    def fresh_database(self):
        return self.enterContext(temporary_database("hn_quality"))

    def test_board_follows_anomalies_to_exact_point_hour_and_source_at_revision(self):
        dsn = self.fresh_database()

        def reading(day, user, account, daily, hours):
            # Point numbers can repeat across accounts and users.
            return [day, user, "用户"+user, account, "0001", "总表", daily, *hours, "未确认", "批次1"]

        dates = [self.day - timedelta(days=n) for n in (3, 2, 1)]
        history = [reading(day, "A", account, 48, [2]*24) for day in dates for account in ("01", "02")]
        today = [reading(self.day, "A", "01", 72, [3]*24), reading(self.day, "A", "02", 24, [1]*24),
                 reading(self.day, "B", "01", None, [None, -1, *([0]*22)]),
                 reading(self.day, "C", "01", 47, [2]*24), reading(self.day, "D", "01", 0, [0]*24)]
        first = self.write_point_rows("首版.xlsx", "daily-export", history + today)
        second = self.write_point_rows("替换版.xlsx", "monthly-workbook", [reading(self.day, "A", "01", 48, [2]*24)])
        self.manifest["entries"] = [first, second]
        self.save_manifest()
        store.import_archive(dsn, self.root)
        with patch("src.markets.inspection.local_connection", return_value=dsn):
            def get(**params):
                query = {"view": "meters", "market": "hainan", "date": self.day, "revision": 1, **params}
                return inspection.inspect(inspection.Query(**query))

            self.assertEqual(next(u for u in get(view="detail")["users"] if u["user_code"] == "A")["flags"], [])
            result = get()
            self.assertEqual((result["granularity"], list(result["identity_fields"])),
                             ("meter_point", ["user_code", "account", "meter"]))
            with self.assertRaises(ValueError) as incomplete:
                get(user_code="A", meter="0001")
            self.assertEqual((result["summary"]["total_points"], result["summary"]["flagged_points"],
                              result["summary"]["affected_users"]), (5, 5, 4))
            self.assertEqual(get(flag="low", q="用户A")["rows"][0]["account"], "02")
            first_page = get(q="用户A", limit=1)
            second_page = get(q="用户A", limit=1, offset=1)
            self.assertEqual(first_page["matching_points"], 2)
            self.assertNotEqual(first_page["rows"][0]["account"], second_page["rows"][0]["account"])
            identity = {"user_code": "A", "account": "01", "meter": "0001"}
            point = get(**identity)["point"]
            self.assertEqual(point["flags"], ["high"])
            self.assertCountEqual((d["date"] for d in point["reference_days"]), dates)
            self.assertEqual(len(point["hours"]), 24)
            self.assertEqual({(h["hour"], Decimal(h["current_mwh"]), Decimal(h["reference_mwh"]), Decimal(h["difference_mwh"]))
                              for h in point["hours"]}, {(n, 3, 2, 1) for n in range(24)})
            source, = point["sources"]
            self.assertEqual((source["sha256"], source["row"], source["sheet"]),
                             (first["sha256"], 8, "主表"))
            raw = settlements.readings(source["sha256"], self.day, source_row=source["row"], user_code="A")
            self.assertEqual((raw["matching_rows"], raw["rows"][0]["account"], raw["rows"][0]["hours"]),
                             (1, "01", ["3"] * 24))
            self.assertEqual(settlements.readings(source["sha256"], self.day, source_row=8, user_code="B")["rows"], [])
            partial = get(**{**identity, "user_code": "B"})["point"]
            self.assertTrue({"missing_hours", "negative"}.issubset(partial["flags"]))
            self.assertNotIn("zero", partial["flags"])
            self.assertIsNone(partial["hours"][0]["current_mwh"])
            self.assertEqual(Decimal(partial["hours"][2]["current_mwh"]), 0)
            self.assertIsNone(partial["reference_mwh"])
            self.assertIn("daily_check", get(**{**identity, "user_code": "C"})["point"]["flags"])
            self.assertEqual(get(flag="zero")["rows"][0]["user_code"], "D")
            self.assertEqual(get(revision=2)["summary"]["flagged_points"], 0)
            self.assertEqual(get(revision=2, flag="all")["matching_points"], 1)
            self.assertEqual(get(revision=2, **identity)["point"]["sources"][0]["sha256"], second["sha256"])
            with self.assertRaises(ValueError):
                get(revision=2, **{**identity, "account": "02"})

    def test_context_uses_each_snapshot_end_even_after_a_historical_supplement(self):
        dsn = self.fresh_database()
        early, late = date(2020, 1, 10), date(2020, 1, 12)

        def supplement(day, arrival):
            item = self.write_source(f"历史{day}.xlsx", "customer-history", [(date(2020, 1, day), "X", "01", "0")])
            item["available_at"] = f"2020-01-{arrival}T10:00:00+08:00"
            return item

        self.manifest["entries"] = [
            self.write_source("首日.xlsx", "daily-export", [(early, "A", "01", "1")]),
            supplement(1, 12),
            self.write_source("末日.xlsx", "daily-export", [(late, "A", "01", "2")]),
            supplement(2, 14),
        ]
        self.save_manifest()
        store.import_archive(dsn, self.root)
        with patch("src.local_db.local_connection", return_value=dsn):
            for scope in ("monitor", "reports"):
                result = json.loads(json.dumps(operations.context("hainan", revisions=scope), default=str))
                self.assertEqual(result["source"]["date_to"], str(late))
                self.assertEqual(result["revisions"], [
                    {"revision": 4, "date_to": str(late)},
                    {"revision": 3, "date_to": str(late)},
                    {"revision": 2, "date_to": str(early)},
                    {"revision": 1, "date_to": str(early)},
                ])
        records = store.get_catalog(dsn)["revisions"]
        self.assertEqual([r["date_to"] for r in records], ["2020-01-02", str(late), "2020-01-01", str(early)])

    def test_late_customer_history_adds_users_without_replacing_existing_revisions(self):
        dsn = self.fresh_database()
        base = self.write_source("全天.xlsx", "daily-export", [
            (self.day, "A", "01", "1"), (self.day, "B", "01", "1"),
        ])
        late = self.write_source("历史客户.xlsx", "customer-history", [
            (date(2026, 1, 1), "X", "01", "0"),
        ])
        late["dates"] = [["2026-01-01", "2026-01-01"]]
        late["available_at"] = "2026-12-22T10:00:00+08:00"
        late["availability_basis"] = "本机登记晚到历史补件"
        another = self.write_source("另一历史客户.xlsx", "customer-history", [
            (date(2026, 1, 1), "Y", "01", "0"),
        ])
        another["dates"] = [["2026-01-01", "2026-01-01"]]
        another["available_at"] = "2026-12-22T10:01:00+08:00"
        another["availability_basis"] = "本机登记晚到历史补件"
        self.manifest["entries"] = [base, late, another]
        self.save_manifest()

        first = store.import_archive(dsn, self.root)
        self.assertEqual((first["status"], first["revisions"], first["rows"], first["dates"]),
                         ("imported", 3, 4, 2))
        self.assertEqual(store.import_archive(dsn, self.root)["status"], "unchanged")
        self.assertEqual(store.get_catalog(dsn)["latest_date"], str(self.day))
        with store._read(dsn) as conn:
            current = store._snapshot(conn, 3)
            self.assertEqual((current["date_from"], current["date_to"]),
                             ("2026-01-01", str(self.day)))
            self.assertEqual([r["user_code"] for r in store._user_days(conn, self.day, 3)], ["A", "B"])
            self.assertEqual([r["user_code"] for r in store._user_days(conn, date(2026, 1, 1), 3)], ["X", "Y"])
            coverage = store.reference_day_counts(
                conn, 3, date(2026, 1, 1), self.day, self.day + timedelta(days=1), None,
            )
            self.assertEqual(coverage, [
                {"reading_date": self.day, "covered_users": 2},
                {"reading_date": date(2026, 1, 1), "covered_users": 2},
            ])
            self.assertEqual(
                store.reference_day_counts(
                    conn, 2, date(2026, 1, 1), date(2026, 1, 1), date(2026, 1, 2), None,
                ),
                [{"reading_date": date(2026, 1, 1), "covered_users": 1}],
            )
            before = store.cutoff_source(conn, datetime.fromisoformat("2026-12-22T09:59:00+08:00"))
            after = store.cutoff_source(conn, datetime.fromisoformat("2026-12-22T10:02:00+08:00"))
            self.assertEqual((before["revision"], after["revision"]), (1, 3))

        duplicate = self.write_source("重复历史客户.xlsx", "customer-history", [
            (date(2026, 1, 1), "X", "01", "1"),
        ])
        duplicate["dates"] = [["2026-01-01", "2026-01-01"]]
        duplicate["available_at"] = "2026-12-22T10:05:00+08:00"
        duplicate["availability_basis"] = "本机登记晚到历史补件"
        self.manifest["entries"] = [base, late, another, duplicate]
        self.save_manifest()
        with self.assertRaisesRegex(ValueError, "已有实绩重叠"):
            store.import_archive(dsn, self.root)

    def test_portfolio_history_requires_a_batch_choice_even_when_meters_do_not_overlap(self):
        rows = [[self.day, code, code, "01", "02", "点", 24, *([1] * 24), "确认", batch]
                for code, batch in (("A", "旧"), ("B", "新"))]
        item = self.write_point_rows("混批.xlsx", "portfolio-history", rows)
        item["available_at"] = "2026-12-23T12:00:00+08:00"
        self.manifest["entries"] = [item]
        self.save_manifest()
        with self.assertRaisesRegex(ValueError, "多个结算批次"):
            store.import_archive(self.fresh_database(), self.root)

    def test_portfolio_history_preserves_other_customers_and_selects_one_whole_batch(self):
        dsn = self.fresh_database()
        def point(user, batch, value):
            return [self.day, user, user, "01", "02", "点", 24*value, *([value]*24), "确认", batch]
        def supplement(name, kind, points, hour):
            entry = self.write_point_rows(name, kind, points)
            entry["available_at"] = f"2026-12-23T{hour}:00:00+08:00"
            return entry
        a = supplement("A.xlsx", "customer-history", [point("A","新",1)], 10)
        b = supplement("B.xlsx", "customer-history", [point("B","新",2)], 11)
        late = supplement("组合.xlsx", "portfolio-history", [
            point("A","旧",5), point("C","旧",6), point("D","旧",7),
            point("A","新",1), point("C","新",3)], 12)
        late["selected_batches"] = {str(self.day): "新"}
        late["quality"]["excluded_batch_rows"] = 3
        self.manifest["entries"] = [a, b, late]
        self.save_manifest()
        self.assertEqual(store.import_archive(dsn, self.root)["rows"], 4)
        self.assertEqual(store.import_archive(dsn, self.root)["status"], "unchanged")
        self.assertEqual(store.source_for_day(dsn, self.day, 3), late["sha256"])
        with store._read(dsn) as conn:
            for rev, expected in [(2, {"A":24, "B":48}), (3, {"A":24, "B":48, "C":72})]:
                rows = store._user_days(conn, self.day, rev)
                self.assertEqual({r["user_code"]:r["daily_amount"] for r in rows}, expected)
                count, = store.reference_day_counts(conn, rev, self.day, self.day, self.day+timedelta(days=1), None)
                self.assertEqual(count["covered_users"], len(expected))
        late["selected_batches"][str(self.day)] = "旧"
        self.save_manifest()
        with self.assertRaisesRegex(ValueError, "其他海南归档底稿"):
            store.import_archive(dsn, self.root)
        self.manifest["entries"] = [a, supplement("冲突.xlsx", "portfolio-history", [point("A","新",9)], 13)]
        self.save_manifest()
        with self.assertRaisesRegex(ValueError, "客户原件不一致"):
            store.import_archive(self.fresh_database(), self.root)

    def test_first_candidate_period_and_review_note_can_publish_concurrently(self):
        dsn = self.fresh_database()
        del self.manifest["entries"][0]["quality"]["rows"]
        self.save_manifest()
        self.assertEqual(store.import_archive(dsn, self.root)["rows"], 4)
        self.assertEqual(store.import_archive(dsn, self.root)["status"], "unchanged")
        with TemporaryDirectory() as folder:
            path = Path(folder) / "roster.json"
            path.write_text(json.dumps({
                "market": "hainan", "portfolio": "并发测试", "batch_id": "并发基准", "kind": "baseline",
                "baseline_date": "2026-11-01", "known_at": "2026-11-01T09:00:00+08:00",
                "evidence": "构造名单", "known_at_evidence": "构造回执",
                "records": [{"relation_id": user, "version": 1, "user_code": user,
                             "scope": "hainan_user_rollup", "source_row": user,
                             "valid_from": "2026-11-01", "valid_to": None} for user in ("A", "B")],
            }, ensure_ascii=False))
            import_roster(dsn, path)
        common = dict(market="hainan", portfolio="并发测试", scope="roster", lookback_days=7,
                      min_days=1, max_days=1, cutoff=datetime.fromisoformat("2026-11-30T20:00+08:00"))
        barrier = Barrier(3, timeout=10)

        def publish(function, **kwargs):
            barrier.wait()
            return function(dsn, **kwargs)

        with ThreadPoolExecutor(3) as pool:
            candidate = pool.submit(publish, candidates.generate, delivery_date=date(2026, 12, 1), **common)
            period = pool.submit(publish, periods.generate, horizon="multi_day", start_date=date(2026, 12, 1),
                                 end_date=date(2026, 12, 2), **common)
            note = pool.submit(publish, review.save_review_note, review_id="RV_" + "a" * 64, note="核对")
        self.assertEqual(candidates.read(dsn, candidate.result()["candidate_id"]), candidate.result())
        self.assertEqual(periods.read(dsn, period.result()["period_id"]), period.result())
        self.assertEqual((period.result()["reference_start"], period.result()["reference_end"]),
                         ("2026-11-23", "2026-11-29"))
        self.assertEqual(review.review_note(dsn, note.result()["review_id"]), note.result())

    def test_partial_user_days_paging_versions_and_coverage_upgrade(self):
        dsn = self.fresh_database()
        last = self.day + timedelta(days=1)
        # The monthly file replaces all of A's earlier meters and includes a second,
        # all-hours-received user whose declared daily total is still absent.
        monthly = self.write_source("整月.xlsx", "monthly-workbook", [
            (self.day, "A", "01", "0"), (self.day, "A", "02", None),
            (self.day, "零", "01", "0"), (last, "B", "01", "0"),
        ])
        path = self.root / monthly["archive_path"]
        book = load_workbook(path)
        book.active.cell(4, 7).value = None
        book.save(path)
        book.close()
        monthly.update(sha256=sha256(path.read_bytes()).hexdigest(), bytes=path.stat().st_size)
        self.manifest["entries"][1] = monthly
        self.save_manifest()
        self.assertEqual(store.import_archive(dsn, self.root)["revisions"], 2)

        def calendar(revision, codes=None):
            with store._read(dsn) as conn:
                return store.reference_day_counts(conn, revision, self.day, last, last + timedelta(days=1), codes)

        self.assertEqual(calendar(1), [{"reading_date": self.day, "covered_users": 1}])
        expected = [{"reading_date": last, "covered_users": 1}]
        self.assertEqual(calendar(2), expected)
        self.assertEqual(calendar(2, ["A", "零", "B"]), expected)
        current = store.get_day(dsn, self.day, 2)
        self.assertEqual((current["status"], current["valid_users"], current["total_mwh"]), ("partial", 0, None))
        self.assertEqual(current["hours"][0], {"hour": 0, "mwh": "0", "users": 1})
        self.assertEqual(current["hours"][1], {"hour": 1, "mwh": "3", "users": 2})
        first = store.get_interval(dsn, self.day, 2, 0)["rows"]
        self.assertEqual([(r["user_code"], r["status"], r["mwh"]) for r in first],
                         [("A", "no_data", None), ("零", "observed", "0")])
        self.assertEqual(store.get_interval(dsn, self.day, 2, 0, user_code="A")["rows"], first[:1])
        self.assertEqual([(s["meter"], s["row"], s["mwh"]) for s in first[0]["sources"]],
                         [("01", 2, "0"), ("02", 3, None)])
        later, = store.get_interval(dsn, self.day, 2, 1, user_code="A")["rows"]
        self.assertEqual((later["status"], later["mwh"], later["meter_count"]), ("observed", "2", 2))
        earlier, = store.get_interval(dsn, self.day, 1, 0, user_code="A")["rows"]
        self.assertEqual((earlier["mwh"], earlier["sources"][0]["file"]), ("0.00", "逐日.xlsx"))

        query = dict(market="hainan", scope="observed", start_date=self.day, end_date=last,
                     cutoff=datetime.fromisoformat("2026-11-30T10:00+08:00"), limit=1)
        page = load_sample_page(dsn, **query)
        self.assertEqual((page["rows"][0]["user_code"], page["rows"][0]["status"]), ("A", "partial"))
        coverage = load_sample_page(dsn, **query, processed=True, coverage=True)
        self.assertEqual(coverage["days"][0], {"date": str(self.day), "original": 0, "corrected": 0, "exceptions": 2})
        self.assertEqual(coverage["days"][1]["original"], 1)
        self.assertEqual(page["rows"][0]["values"][:2], [None, "2"])
        source = page["source"]
        fields = ("market", "scope", "start_date", "end_date", "cutoff", "user_code", "portfolio", "roster_date", "roster_version")
        identity = ["load_samples_v1", {key: page[key] for key in fields}, source["snapshot_id"],
                    source["revision"], source["semantics_id"], source["semantics_version"]]
        legacy = "LS_" + sha256(json.dumps(identity, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        old = load_sample_page(dsn, **query, expected_version=legacy)
        self.assertEqual((old["sample_version"], old["rows"][0]["status"]), (legacy, "invalid"))
        following = load_sample_page(dsn, **query, cursor=old["next_cursor"])
        self.assertEqual((following["sample_version"], following["rows"][0]["user_code"]), (legacy, "零"))
        with self.assertRaisesRegex(ValueError, "翻页标记"):
            load_sample_page(dsn, **query, cursor=old["next_cursor"], expected_version=page["sample_version"])
        with store._read(dsn) as conn:
            fact, = store._user_days(conn, self.day, 2, user_code="A")
            self.assertEqual(_curve(self.day, "A", fact, None)["values"][:2], [None, "2"])

        # Simulate an installation created before the derived coverage table existed.
        with psycopg.connect(dsn) as conn:
            conn.execute("DROP TABLE hn_settlement.archive_day_coverage")
        self.assertEqual(calendar(2), expected)
        self.assertEqual(store.import_archive(dsn, self.root)["status"], "unchanged")
        self.assertEqual(calendar(2), expected)
        with store._read(dsn) as conn:
            self.assertEqual(conn.execute("SELECT count(*) AS n FROM archive_day_coverage").fetchone()["n"], 3)
        # A later workbook declares a day with no rows. The whole import must roll back.
        future = self.write_source("补件.xlsx", "daily-export", [(last, "C", "1", "9")])
        future["dates"] = [[str(last), str(last + timedelta(days=1))]]
        self.manifest["entries"].append(future)
        self.save_manifest()
        with self.assertRaisesRegex(ValueError, "实有日期"):
            store.import_archive(dsn, self.root)
        self.assertEqual([row["revision"] for row in store.get_catalog(dsn)["revisions"]], [2, 1])
        self.assertEqual(calendar(2), expected)

    def test_workbook_rejects_ambiguous_headers_and_dates(self):
        path = self.root / self.day_source["archive_path"]
        for suffix in (".xls", ".xlsx"):
            with self.subTest(suffix=suffix), self.assertRaisesRegex(ValueError, "无法解析"):
                list(workbook.readings(b"broken", suffix, "主表"))
        with self.assertRaisesRegex(ValueError, "未找到归档主表"):
            list(workbook.readings(path.read_bytes(), ".xlsx", "不存在"))
        book = load_workbook(path)
        self.addCleanup(book.close)
        book.active.cell(2, 1).value = "2026-11-27XYZ"
        book.save(path)
        with self.assertRaisesRegex(ValueError, "第 2 行结算日期无效"):
            list(workbook.readings(path.read_bytes(), ".xlsx", "主表"))
        book.active.cell(1, 9).value = "0时"
        book.save(path)
        with self.assertRaisesRegex(ValueError, "主表列"):
            list(workbook.readings(path.read_bytes(), ".xlsx", "主表"))

    def test_download_and_cached_read_recheck_changed_files_and_containment(self):
        digest = self.day_source["sha256"]
        self.assertEqual(sha256(settlements.retained_workbook(digest).read(digest)).hexdigest(), digest)
        self.assertEqual(settlements.readings(digest, self.day)["matching_rows"], 1)
        (self.root / self.day_source["archive_path"]).write_bytes(b"replaced")
        for fn in (lambda: settlements.retained_workbook(digest).read(digest), lambda: settlements.readings(digest, self.day)):
            with self.assertRaises(ValueError) as changed:
                fn()
        self.day_source["archive_path"] = "../other.xls"
        self.save_manifest()
        with self.assertRaises(FileNotFoundError):
            settlements.retained_workbook(digest).read(digest)
