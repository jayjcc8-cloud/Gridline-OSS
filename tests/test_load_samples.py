"""Model-independent, cutoff-aware load samples from an isolated settlement database."""

import json
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4
from unittest.mock import patch
from src.forecast import candidates, decisions, evidence, periods
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import psycopg

from tests.db_fixture import temporary_database

from src.forecast.reference_days import available_dates, roster_preview
from src.portfolio.rosters import import_roster
from src.samples import iter_sample_pages, load_sample_page


FIRST = date(2026, 11, 22)
LAST = date(2026, 11, 23)
AT_TEN = datetime.fromisoformat("2026-11-25T10:00:00+08:00")
AT_NOON = datetime.fromisoformat("2026-11-25T12:00:00+08:00")
PORTFOLIO = "样本边界验收"


class IndependentSamples(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = cls.enterClassContext(temporary_database("load_samples"))
        with psycopg.connect(cls.dsn) as cn:
            cn.execute(Path("src/markets/guangdong/schema.sql").read_text())
            cn.execute("""
                INSERT INTO semantics_confirmations
                  (confirmation_id, imported_at, unit, measure_type, interval_semantics, status, version)
                VALUES ('hour','2026-11-20T08:00:00+08:00','MWh','ENERGY','HOUR_STARTING','APPLIED','1')
            """)
            for revision, clock in [(1, "09:00"), (2, "11:00")]:
                cn.execute("""
                    INSERT INTO archive_snapshots(snapshot_id, ingested_at, date_from, date_to, summary)
                    VALUES (%s, %s, %s, %s, '{}')
                """, (f"S{revision}", f"2026-11-25T{clock}:00+08:00", FIRST, LAST))
                cn.execute("INSERT INTO settlement_batches VALUES (%s,%s)", (f"S{revision}", revision))
            facts = [
                ("A", FIRST, 1, 2, "VALID", [0] * 24),
                ("A", FIRST, 2, None, "VALID", [7] * 24),
                ("A", LAST, 1, None, "VALID", [2] * 24),
                ("B", FIRST, 1, None, "VALID", [3] * 24),
                ("OUTSIDE", LAST, 1, None, "VALID", [9] * 24),
                ("PARTIAL", FIRST, 1, None, "VALID", [4] * 23 + [None]),
                ("INVALID", LAST, 1, None, "INVALID", [None] * 24),
            ]
            for user, day, revision, next_revision, status, amounts in facts:
                cn.execute("INSERT INTO settlement_day_versions VALUES (%s,%s,%s,%s,%s,NULL,'{}')",
                           (user, day, revision, next_revision, status))
                cn.execute("INSERT INTO settlement_curve_versions VALUES (%s,%s,%s,%s,%s)",
                           (user, day, revision, next_revision, amounts))

        def relation(code, key):
            return {"user_code": code, "scope": "settlement_user", "relation_id": key,
                    "source_row": key, "valid_from": "2026-11-01", "version": 1}

        base = {"market": "guangdong", "portfolio": PORTFOLIO, "batch_id": "baseline", "kind": "baseline",
                "baseline_date": "2026-11-01", "evidence": "构造名单", "known_at_evidence": "构造的接收回执",
                "known_at": "2026-11-25T08:00:00+08:00",
                "records": [relation("A", "a"), relation("B", "b1"), relation("B", "b2"), relation("C", "c")]}
        change = {key: value for key, value in base.items() if key != "baseline_date"}
        change.update(batch_id="addition", kind="change", known_at="2026-11-25T11:05:00+08:00",
                      baseline_id="baseline", records=[relation("OUTSIDE", "new")])
        with TemporaryDirectory() as tmp:
            file = Path(tmp) / "roster.json"
            for batch in (base, change):
                file.write_text(json.dumps(batch, ensure_ascii=False))
                import_roster(cls.dsn, file)

    @staticmethod
    def user(**changes):
        return {"market": "guangdong", "scope": "user", "user_code": "A",
                "start_date": FIRST, "end_date": LAST, "cutoff": AT_TEN, **changes}

    @staticmethod
    def roster(**changes):
        return {"market": "guangdong", "scope": "roster", "portfolio": PORTFOLIO, "roster_date": AT_TEN.date(),
                "start_date": FIRST, "end_date": LAST, "cutoff": AT_TEN, **changes}

    def test_direct_user_samples_and_zero_without_any_forecast(self):
        with psycopg.connect(self.dsn) as cn:
            self.assertIsNone(cn.execute("SELECT to_regnamespace('forecast')").fetchone()[0])
        early = load_sample_page(self.dsn, **self.user())
        by_date = {row["date"]: row for row in early["rows"]}
        self.assertEqual(set(by_date), {FIRST.isoformat(), LAST.isoformat()})
        self.assertEqual(by_date[FIRST.isoformat()]["status"], "complete")
        self.assertEqual(by_date[FIRST.isoformat()]["values"], ["0"] * 24)
        self.assertEqual(by_date[LAST.isoformat()]["values"], ["2"] * 24)
        later = load_sample_page(self.dsn, **self.user(cutoff=AT_NOON))
        later_by_date = {row["date"]: row["values"] for row in later["rows"]}
        self.assertEqual(later_by_date[FIRST.isoformat()], ["7"] * 24)
        missing = load_sample_page(self.dsn, **self.user(user_code="C"))
        self.assertEqual(len(missing["rows"]), 2)
        for row in missing["rows"]:
            self.assertEqual(row["user_code"], "C")
            self.assertEqual(row["values"], [None] * 24)
            self.assertEqual(row["status"], "missing")

    def test_reference_date_picker_uses_same_cutoff_scope_and_full_curves(self):
        query = {"market": "guangdong", "portfolio": PORTFOLIO, "scope": "roster",
                 "delivery_date": date(2026, 11, 26), "cutoff": AT_TEN}
        selection = available_dates(self.dsn, **query)
        self.assertEqual((selection["revision"], selection["months"]), (1, ["2026-11"]))
        self.assertEqual(selection["days"], [{"date": LAST.isoformat(), "covered_users": 1, "day_type": "一"},
                                             {"date": FIRST.isoformat(), "covered_users": 1, "day_type": "日"}])
        later = available_dates(self.dsn, **(query | {"cutoff": AT_NOON}))
        self.assertEqual((later["revision"], later["days"][0]["covered_users"]), (2, 2))
        self.assertEqual(available_dates(self.dsn, **query, year_month="2026-10")["days"], [])

    def test_calendar_reuses_counts_across_months_and_invalidates_after_commit(self):
        from src.markets.guangdong import store
        query = dict(market="guangdong", portfolio=PORTFOLIO, scope="roster",
                     delivery_date=date(2026, 11, 26), cutoff=AT_TEN)
        # Transactions in other databases also advance pg_current_snapshot().
        # Use separate readers of one exported snapshot for the cache-hit assertions.
        read = store._read

        @contextmanager
        def same_snapshot(dsn):
            with read(dsn) as conn:
                conn.execute(psycopg.sql.SQL("SET TRANSACTION SNAPSHOT {}").format(psycopg.sql.Literal(snapshot)))
                yield conn

        with patch.object(store, "reference_day_counts", wraps=store.reference_day_counts) as counts:
            with read(self.dsn) as source, patch.object(store, "_read", same_snapshot):
                snapshot = source.execute("SELECT pg_export_snapshot() AS id").fetchone()["id"]
                first = available_dates(self.dsn, **query)
                first["days"].clear()
                available_dates(self.dsn, **query, year_month="2026-10")
                self.assertEqual(len(available_dates(self.dsn, **query)["days"]), 2)
                self.assertEqual(counts.call_count, 1)
            with psycopg.connect(self.dsn) as writer:
                writer.execute("SELECT pg_current_xact_id()")
            self.assertEqual(len(available_dates(self.dsn, **query)["days"]), 2)
            self.assertEqual(counts.call_count, 2)

    def test_fixed_roster_grid_scope_conflict_and_late_joiner(self):
        page = load_sample_page(self.dsn, **self.roster())
        rows = {(r["user_code"], r["date"]): r for r in page["rows"]}
        self.assertEqual(set(rows), {(u, d.isoformat()) for u in ["A", "B", "C"] for d in [FIRST, LAST]})
        conflict = rows["B", FIRST.isoformat()]
        self.assertEqual(conflict["values"], [None] * 24)
        self.assertEqual(conflict["status"], "scope_conflict")
        self.assertTrue(conflict["scope_issue"])
        self.assertEqual(rows["C", FIRST.isoformat()]["status"], "missing")
        later = load_sample_page(self.dsn, **self.roster(cutoff=AT_NOON))
        self.assertEqual({r["user_code"] for r in later["rows"]}, {"A", "B", "C", "OUTSIDE"})
        self.assertNotEqual(page["roster_version"], later["roster_version"])

    def test_observed_paging_and_source_quality(self):
        request = {"market": "guangdong", "scope": "observed", "start_date": FIRST,
                   "end_date": LAST, "cutoff": AT_TEN}
        full = load_sample_page(self.dsn, **request)
        pages = list(iter_sample_pages(self.dsn, **request, limit=1, expected_version=full["sample_version"]))
        self.assertEqual([row for page in pages for row in page["rows"]], full["rows"])
        self.assertEqual({page["sample_version"] for page in pages}, {full["sample_version"]})
        rows = {(r["date"], r["user_code"]): r for r in full["rows"]}
        self.assertNotIn((FIRST.isoformat(), "C"), rows)
        partial = rows[FIRST.isoformat(), "PARTIAL"]
        self.assertEqual(partial["status"], "partial")
        self.assertEqual(partial["values"], ["4"] * 23 + [None])
        self.assertEqual(rows[LAST.isoformat(), "INVALID"]["status"], "invalid")
        coverage = load_sample_page(self.dsn, **request, coverage=True, processed=True)
        for day in coverage["days"]:
            statuses = [r["status"] for r in full["rows"] if r["date"] == day["date"]]
            self.assertEqual(day["original"], statuses.count("complete"))
            self.assertEqual(day["exceptions"], len(statuses) - statuses.count("complete"))
        with self.assertRaises(ValueError):
            load_sample_page(self.dsn, **{**request, "cutoff": AT_NOON}, expected_version=full["sample_version"])

    def test_library_counts_zero_absence_and_scope_conflicts_and_filters_before_paging(self):
        args = self.roster(processed=True)
        coverage = load_sample_page(self.dsn, **args, coverage=True)
        self.assertEqual(coverage["days"], [{"date": d.isoformat(), "original": 1, "corrected": 0, "exceptions": 2}
                                           for d in (FIRST, LAST)])
        pages = list(iter_sample_pages(self.dsn, **(args | {"end_date": FIRST}), quality="exceptions", limit=1))
        self.assertEqual([(p["rows"][0]["user_code"], p["rows"][0]["status"]) for p in pages],
                         [("B", "scope_conflict"), ("C", "missing")])
        with self.assertRaises(ValueError):
            load_sample_page(self.dsn, **(args | {"end_date": FIRST}), quality="original", cursor=pages[0]["next_cursor"])
        self.assertEqual(load_sample_page(self.dsn, **(args | {"end_date": FIRST}), quality="original")
                         ["rows"][0]["values"], ["0"] * 24)

    def test_paging_matches_single_read_and_rejects_cursor_reuse(self):
        request = self.roster()
        all_rows = load_sample_page(self.dsn, **request)["rows"]
        pages = list(iter_sample_pages(self.dsn, limit=2, **request))
        self.assertEqual([r for p in pages for r in p["rows"]], all_rows)
        self.assertEqual([len(p["rows"]) for p in pages], [2, 2, 2])
        self.assertIsNone(pages[-1]["next_cursor"])
        cursor = pages[0]["next_cursor"]
        self.assertTrue(cursor)
        with self.assertRaisesRegex(ValueError, "翻页标记"):
            load_sample_page(self.dsn, cursor="!" + cursor, **request)
        with self.assertRaises(ValueError):
            load_sample_page(self.dsn, limit=2, cursor=cursor, **self.roster(start_date=LAST))
        with self.assertRaises(ValueError):
            load_sample_page(self.dsn, limit=2, cursor=cursor, **self.roster(cutoff=AT_NOON))

    def test_processed_hour_freezes_evidence_records_generation_and_restores(self):
        from src.sample_processing import Changed, cell_history, save
        with self.assertRaisesRegex(ValueError, "小时"):
            cell_history(self.dsn, "guangdong", 2, FIRST, "A", -1)
        # Use real entry points and an isolated clock window in this fixture's settlement history.
        cell = dict(market="guangdong", revision=2, day=FIRST, user_code="A", hour=4)
        query = self.user(cutoff=AT_NOON)
        run = dict(market="guangdong", portfolio=PORTFOLIO, scope="roster", delivery_date=AT_NOON.date()+timedelta(days=1),
                   cutoff=AT_NOON, method="selected_days_mean_v1", reference_basis="核对样本修正",
                   reference_dates=[FIRST], min_days=1, max_days=1, actor="测试交易员")
        original = candidates.generate(self.dsn, **run)
        request_id = uuid4()
        command = {**cell, "reason":"核对异常小时", "actor":"测试交易员", "value":"0",
                   "expected":None, "request_id":request_id}
        for field in ("hour", "revision"):
            with self.assertRaises(ValueError):
                save(self.dsn, **{**command, field: True})
        self.assertEqual(save(self.dsn, **command), {"id": request_id})
        self.assertEqual(save(self.dsn, **command), {"id": request_id})
        with self.assertRaises(Changed):
            save(self.dsn, **{**command, "request_id": uuid4()})
        self.assertEqual(load_sample_page(self.dsn, processed=True, **query)["rows"][0]["values"][4], "7")
        with psycopg.connect(self.dsn) as conn:
            conn.execute("UPDATE forecast.sample_changes SET applied_at=%s WHERE id=%s",
                         (AT_NOON-timedelta(minutes=1), request_id))
        processed = load_sample_page(self.dsn, processed=True, **query)
        self.assertEqual(processed["rows"][0]["values"], ["7"]*4 + ["0"] + ["7"]*19)
        self.assertEqual(load_sample_page(self.dsn, **query)["rows"][0]["values"], ["7"]*24)
        self.assertEqual(load_sample_page(self.dsn, **query, processed=True, coverage=True)["days"][0],
                         {"date": FIRST.isoformat(), "original": 0, "corrected": 1, "exceptions": 0})
        for at, value, total, corrected in ((AT_NOON-timedelta(minutes=2), "7", "168", 0), (AT_NOON, "0", "161", 1)):
            preview = roster_preview(self.dsn, market="guangdong", portfolio=PORTFOLIO, cutoff=at,
                                     delivery_date=run["delivery_date"], reference_dates=[FIRST, LAST], comparison=True)
            first = next(day for day in preview["days"] if day["date"] == FIRST.isoformat())
            self.assertEqual((preview["common_users"], first["hours"][4], first["daily_mwh"], first["corrected_cells"]),
                             (1, value, total, corrected))
        sunday = date(2027, 1, 3)
        for horizon, start, end in (("multi_day", sunday, sunday+timedelta(days=1)),
                                    ("monthly", date(2027, 1, 1), date(2027, 1, 31)),
                                    ("annual", date(2027, 1, 1), date(2027, 12, 31))):
            args = dict(horizon=horizon, start_date=start, end_date=end, market="guangdong",
                        portfolio=PORTFOLIO, scope="roster", lookback_days=14, min_days=1, max_days=1)
            for at, expected in ((AT_NOON-timedelta(minutes=2), "7"), (AT_NOON, "0")):
                forecast = periods.generate(self.dsn, **args, cutoff=at)
                day = periods.day_detail(self.dsn, forecast["period_id"], sunday)
                user = next(u for u in day["users"] if u["user_code"] == "A")
                self.assertEqual(user["reference_dates"], [FIRST.isoformat()])
                self.assertEqual(user["values"][4], expected)
                if expected == "0":
                    self.assertEqual(user["sample_changes"][FIRST.isoformat()][0]["id"], str(request_id))
                library = self.roster(processed=True, cutoff=at, roster_date=start,
                                      roster_version=day["roster_version"], expected_snapshot=forecast["input"]["snapshot_id"])
                coverage = load_sample_page(self.dsn, **library, coverage=True)
                self.assertEqual(coverage["days"][0]["corrected"], int(expected == "0"))
                with self.assertRaises(ValueError):
                    load_sample_page(self.dsn, **(library | {"expected_snapshot": "different"}), coverage=True)
        rid = str(uuid4())
        new = candidates.generate(self.dsn, request_id=rid, **run)
        self.assertEqual(candidates.generate(self.dsn, request_id=rid, **run)["candidate_id"], new["candidate_id"])
        with self.assertRaises(candidates.ForecastInputsChanged):
            candidates.generate(self.dsn, request_id=rid, **{**run,"actor":"第二人"})
        desk = decisions.draft(self.dsn, new["candidate_id"], workflow=True)
        self.assertEqual([g["request_id"] for g in desk["workflow"]["generations"]], [rid])
        self.assertEqual(desk["workflow"]["adoptions"], [])
        with psycopg.connect(self.dsn) as conn:
            self.assertIsNone(conn.execute("SELECT to_regclass('forecast.adoptions')").fetchone()[0])
        self.assertNotEqual(new["candidate_id"], original["candidate_id"])
        restore = {**command, "expected": request_id, "value": None, "request_id": uuid4()}
        self.assertEqual(save(self.dsn, **restore)["id"], restore["request_id"])
        history = cell_history(self.dsn, "guangdong", 2, FIRST, "A", 4)
        self.assertEqual([r["value"] for r in history["history"]], [None, "0"])
        self.assertEqual(history["raw"], "7")
        latest = load_sample_page(self.dsn, processed=True, **self.user(cutoff=datetime.now(timezone.utc)))
        self.assertEqual(latest["rows"][0]["values"][4], "7")
        for candidate, expected in [(original,"7"),(new,"0")]:
            calc = evidence.calculation(self.dsn,candidate,"A")
            self.assertTrue(calc["hours"][4]["matches"])
            self.assertEqual(calc["hours"][4]["calculated_mwh"], expected)

    def test_unfinished_local_day_is_unavailable(self):
        with self.assertRaises(ValueError):
            load_sample_page(self.dsn, **self.user(end_date=AT_TEN.date()))
