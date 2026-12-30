"""Version-aware settlement monitoring acceptance against independently constructed user-day facts."""

from contextlib import redirect_stdout
from io import StringIO
import json
import unittest
from unittest.mock import Mock, patch
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row

from tests.daily_fixture import DailyArchiveFixture
from tests.db_fixture import temporary_database

from src import sample_processing
from src.markets import LOCAL, monitor, inspection, read_snapshot
from src.markets.projections import projection
from src.markets.monitor import comparison_window, profile_windows
from src.markets.guangdong.store import get_catalog


TODAY = date(2026, 11, 27)
YESTERDAY = TODAY - timedelta(days=1)
RULE_DAY = date(2026, 11, 13)


class ScheduledBoard(DailyArchiveFixture):
    def test_only_matching_receipts_are_visible_even_if_the_week_is_unavailable(self):
        _, current, previous = self.deliver_six()
        cutoff = datetime(2026, 12, 3, 10, tzinfo=LOCAL)
        with (patch.object(inspection, "ROOT", self.workspace),
              patch.object(inspection, "local_connection", return_value=self.dsn)):
            before, = inspection._scheduled_load("hainan", cutoff - timedelta(seconds=1))
            after, = inspection._scheduled_load("hainan", cutoff)
            self.assertEqual((before["candidate_id"], after["candidate_id"]), (previous, current))
            self.assertEqual(after["cutoff"], cutoff)
            self.assertNotIn("period_id", after)  # The fixture has only a two-day period.
            with patch("src.daily_archive.scheduled_periods", side_effect=ValueError):
                partial, = inspection._scheduled_load("hainan", cutoff)
            self.assertEqual(partial["candidate_id"], current)
            self.assertIn("period_issue", partial)
            self.assertNotIn("days", partial)
            missing, = inspection._scheduled_load("hainan", cutoff + timedelta(days=1))
            self.assertNotIn("candidate_id", missing)


class BoardRefresh(unittest.TestCase):
    def test_cli_rejects_ignored_filters_before_querying(self):
        for flags in ("--user-code x", "--hour 2", "--view user --account X --user-code A",
                      "--view meters --hour 0", "--view meters --meter X", "--view user --profile",
                      "--view hour --hour 24", "--view hour --hour 1 --offset 2",
                      "--view user --user-code X --user-code Y", "--actuals-at 2026-04-03T11:00:00",
                      "--actuals-at 2099-04-03T11:00:00+08:00", "--view detail --limit 10"):
            argv = ["gridline monitor", "--market", "hainan", *flags.split()]
            with (self.subTest(flags=flags), patch("sys.argv", argv), redirect_stdout(StringIO()) as out,
                  patch.object(inspection, "inspect") as query):
                self.assertEqual(inspection.main(), 64)
                self.assertEqual(json.loads(out.getvalue())["status"], "invalid_arguments")
                query.assert_not_called()

    def test_refresh_reads_the_board_without_running_collection(self):
        with (patch("src.markets.guangdong.sync.sync") as gd,
              patch("src.markets.hainan.sync.sync") as hn,
              patch.object(inspection, "_overview", return_value={"status": "read"}) as overview):
            for market in ("guangdong", "hainan"):
                result = inspection.inspect(inspection.Query(market=market, date=TODAY))
                self.assertEqual(result, {"status": "read"})
                overview.assert_called_with(market, TODAY, None, actuals_at=None, compact=False)
            gd.assert_not_called()
            hn.assert_not_called()


class UsageMonitor(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = cls.enterClassContext(temporary_database("gd_monitor"))
        with psycopg.connect(cls.dsn) as cn:
            cn.execute(Path("src/markets/guangdong/schema.sql").read_text())
            for revision in (1, 2):
                snapshot = f"S{revision}"
                cn.execute("""
                    INSERT INTO archive_snapshots (snapshot_id, date_from, date_to, summary)
                    VALUES (%s, %s, %s, '{}')
                """, (snapshot, RULE_DAY - timedelta(days=30), TODAY + timedelta(days=1)))
                cn.execute("INSERT INTO settlement_batches VALUES (%s,%s)", (snapshot, revision))
                cn.execute("""
                    INSERT INTO settlement_user_names
                    SELECT %s, code, %s || code FROM unnest(ARRAY['partial','paired','zero','new']) AS code
                """, (snapshot, snapshot))
            cn.execute("""
                INSERT INTO semantics_confirmations (confirmation_id, unit, interval_semantics, status)
                VALUES ('hour', 'MWh', 'HOUR_STARTING', 'APPLIED')
            """)

            def user(code, day, values, status="VALID", revision=1):
                cn.execute("""
                    INSERT INTO settlement_day_versions
                    VALUES (%s,%s,%s,NULL,%s,NULL,'{}')
                """, (code, day, revision, status))
                cn.execute("""
                    INSERT INTO settlement_curve_versions
                    VALUES (%s,%s,%s,NULL,%s)
                """, (code, day, revision, [Decimal(v) if v is not None else None for v in values]))

            user("paired", YESTERDAY, [1] * 24)
            user("paired", TODAY, [2] * 24, revision=2)
            user("zero", YESTERDAY, [0] * 24)
            user("zero", TODAY, [0] * 23 + [6], revision=2)
            user("old", YESTERDAY, [100] * 24)
            user("new", TODAY, [200] * 24, revision=2)
            user("partial", YESTERDAY, [1] * 24)
            user("partial", TODAY, [None] + [2] * 23, revision=2)
            user("invalid", TODAY + timedelta(days=1), [10] * 24, status="CONFLICT", revision=2)
            user("no_finite_values", TODAY + timedelta(days=1), [Decimal("NaN")] * 24, revision=2)

            def earlier(days):
                return RULE_DAY - timedelta(days=days)

            for code, value in (("above", 111), ("edge_up", 110), ("edge_down", 90), ("below", 89),
                                ("near", Decimal("110.0000000000000000000000000000000000000001")),
                                ("near_larger", Decimal("110.0000000000000000000000000000000000000002")),
                                ("individual", 130), ("revision_bound", 111), ("short", 110), ("net_zero", 0),
                                ("all_zero", 0), ("base_zero", 1), ("zero_on_zero", 0)):
                for days in (1, 2, 3, 5, 6, 7):
                    if code == "short" and days in (3, 7):
                        continue
                    # Weekend receipts have a different day type.
                    baseline = 900 if days in (5, 6) else 100
                    if code in ("base_zero", "zero_on_zero"):
                        baseline = 0
                    values = [baseline] + [0] * 23
                    if code == "individual" and days == 2:
                        values[-1] = None
                    if code == "revision_bound" and days == 3:
                        user(code, earlier(days), values, revision=2)
                    elif code != "revision_bound" or days != 7:
                        user(code, earlier(days), values)
                user(code, earlier(4), [999] * 24)  # Monday
                current = [1, -1] + [0] * 22 if code == "net_zero" else [value] + [0] * 23
                user(code, RULE_DAY, current)
            user("daily_check", RULE_DAY, [0] * 24, status="PARTIAL")
            user("holiday_peak", date(2026, 10, 10), [8] * 24)  # A make-up working Saturday
            user("holiday_peak", date(2026, 10, 9), [5] * 24)
            user("holiday_peak", date(2026, 10, 8), [5] * 24)
            user("holiday_peak", date(2026, 10, 7), [80] * 24)  # National Day holiday
            user("holiday_peak", date(2026, 9, 30), [5] * 24)

    def test_projection_matches_transaction_visibility_and_returns_private_values(self):
        key = ("fixture", uuid4().hex)
        def read(conn):
            return projection(conn, key, lambda: conn.execute("SELECT val FROM public.projection_test").fetchall())

        with psycopg.connect(self.dsn, autocommit=True) as writer:
            writer.execute("CREATE TABLE public.projection_test (val text)")
            writer.execute("INSERT INTO public.projection_test VALUES ('old')")
            with read_snapshot(self.dsn, "guangdong") as first:
                result = read(first)
                result[0]["val"] = "modified"
                self.assertEqual(read(first), [{"val": "old"}])
                writer.execute("UPDATE public.projection_test SET val='new'")
                self.assertEqual(read(first), [{"val": "old"}])
                with read_snapshot(self.dsn, "guangdong") as later:
                    self.assertEqual(read(later), [{"val": "new"}])

    def test_frozen_projection_only_reuses_committed_visible_writer(self):
        for scenario in ("commit", "open", "rollback"):
            with self.subTest(scenario=scenario), psycopg.connect(self.dsn) as writer:
                key = ("frozen projection", uuid4().hex)
                writer.execute("SET LOCAL search_path TO gd_settlement, pg_catalog")
                with read_snapshot(self.dsn, "guangdong") as reader:
                    reader.execute("SELECT pg_current_snapshot()")
                    projection(writer, key, lambda: "writer result", frozen=True)
                    if scenario == "commit":
                        writer.commit()
                        with read_snapshot(self.dsn, "guangdong") as later:
                            unused = Mock(side_effect=AssertionError("committed calculation was repeated"))
                            self.assertEqual(projection(later, key, unused, frozen=True), "writer result")
                    elif scenario == "rollback":
                        writer.rollback()
                    self.assertEqual(projection(reader, key, lambda: "reader result", frozen=True), "reader result")

    def test_market_totals_follow_all_received_cells(self):
        report = monitor.get_day(self.dsn, TODAY, 2)
        s = report["summary"]
        self.assertEqual((s["current_users"], s["current_complete_users"], s["anomaly_users"]), (4, 3, 1))
        self.assertEqual((s["observed_mwh"], s["status"]), ("4900", "partial"))
        self.assertEqual(len(report["hours"]), 24)
        self.assertEqual(report["hours"][0], {"hour": 0, "mwh": "202", "users": 3})
        self.assertEqual(report["hours"][-1], {"hour": 23, "mwh": "210", "users": 4})
        self.assertEqual(sum(Decimal(h["mwh"]) for h in report["hours"]), Decimal(s["observed_mwh"]))
        users = {u["user_code"]: u for u in report["users"]}
        self.assertEqual(set(users), {"paired", "new", "partial", "zero"})
        self.assertEqual((users["partial"]["flags"], users["partial"]["observed_mwh"]), (["missing_hours"], "46"))
        self.assertIsNone(users["partial"]["current_mwh"])
        self.assertEqual(s["flag_counts"]["missing_hours"], 1)

    def test_board_inspects_guangdong_at_its_native_user_grain(self):
        old = get_catalog(self.dsn)["revisions"][0]
        self.assertTrue(old["available_for_monitor"])
        self.assertFalse(old["available_for_reports"])
        with patch("src.markets.inspection.local_connection", return_value=self.dsn):
            def get(**overrides):
                params = {"view": "meters", "market": "guangdong", "date": RULE_DAY, "revision": 2, **overrides}
                return inspection.inspect(inspection.Query(**params))

            result = get(flag="negative")
            self.assertEqual((result["granularity"], list(result["identity_fields"])), ("settlement_user", ["user_code"]))
            [net] = result["rows"]
            self.assertEqual(net["identity"], {"user_code": "net_zero"})
            self.assertNotIn("zero", net["flags"])
            self.assertEqual(result["summary"]["affected_users"], result["summary"]["flagged_points"])
            detail = get(**net["identity"])["point"]
            self.assertIsNone(detail["reported_mwh"])
            self.assertEqual([Decimal(h["current_mwh"]) for h in detail["hours"]], [1, -1] + [0]*22)
            self.assertEqual(len(detail["reference_days"]), 3)
            self.assertEqual(get(user_code="edge_up")["point"]["flags"], [])
            self.assertEqual(get(user_code="above")["point"]["flags"], ["high"])
            self.assertEqual(get(user_code="revision_bound", revision=1)["point"]["reference_count"], 2)
            invalid = get(user_code="invalid", date=TODAY + timedelta(days=1))["point"]
            self.assertIn("invalid", invalid["flags"])
            self.assertNotIn("zero", invalid["flags"])
            self.assertTrue(all(h["current_mwh"] is None for h in invalid["hours"]))
            with self.assertRaises(ValueError) as bad:
                get(user_code="net_zero", meter="fake")

    def test_hour_page_keeps_global_sort_and_only_names_visible_users_at_pinned_revision(self):
        with patch("src.markets.inspection.local_connection", return_value=self.dsn):
            def read(**options):
                params = dict(view="hour", date=TODAY, hour=0, revision=2, include_unflagged=True)
                return inspection.inspect(inspection.Query(**(params | options)))

            original = read()
            self.assertNotIn("names", original)
            first, last = read(limit=3), read(limit=3, offset=3)
            self.assertEqual(first["users"] + last["users"], original["users"])
            self.assertEqual((first["matching_users"], last["offset"]), (4, 3))
            self.assertEqual(first["users"][0]["user_code"], "partial")
            for page in (first, last):
                self.assertEqual(page["names"], {r["user_code"]: "S2" + r["user_code"] for r in page["users"]})
            self.assertEqual(read(limit=4, include_unflagged=False)["names"], {"partial": "S2partial"})
            self.assertEqual(read(limit=4, date=YESTERDAY, revision=1)["names"]["paired"], "S1paired")
            self.assertEqual(read(limit=4, offset=4)["names"], {})
            for options in ({"offset": 1}, {"limit": 101}, {"limit": 0}):
                with self.assertRaises(ValueError) as error:
                    read(**options)

    def test_market_history_matches_only_complete_pairs_at_requested_revision(self):
        history = comparison_window(self.dsn, "guangdong", TODAY, 2)
        self.assertEqual(len(history["days"]), 14)
        yesterday = history["days"][0]
        self.assertEqual((yesterday["date"], yesterday["users"], yesterday["values"]), (YESTERDAY, 4, ["102"] * 24))
        pair = yesterday["paired"]
        self.assertEqual(pair["users"], 2)  # paired + zero, excluding old/new and today's partial user
        self.assertEqual(pair["actual"], ["2"] * 23 + ["8"])
        self.assertEqual(pair["baseline"], ["1"] * 24)
        self.assertEqual(pair["delta"], ["1"] * 23 + ["7"])
        self.assertEqual(pair["daily_delta"], "30")
        old = comparison_window(self.dsn, "guangdong", TODAY, 1)
        self.assertIsNone(old["days"][0]["paired"])
        missing = comparison_window(self.dsn, "guangdong", TODAY + timedelta(days=3), 2)["days"][0]
        self.assertEqual((missing["status"], missing["values"]), ("no_data", [None] * 24))

    def test_agent_summary_matches_all_hours_and_flags_without_reading_names_or_sorting_users(self):
        for day, revision in ((TODAY, 1), (TODAY, 2), (YESTERDAY, 2), (TODAY + timedelta(days=1), 2)):
            with self.subTest(day=day, revision=revision):
                original = monitor.get_day(self.dsn, day, revision)
                with (patch.object(inspection, "local_connection", return_value=self.dsn),
                      patch.object(inspection.primary, "replication_status", return_value=None),
                      patch.object(monitor, "descending_magnitude", side_effect=AssertionError)):
                    code, compact = inspection.execute(["--market", "guangdong", "--revision", str(revision),
                                                        "--date", str(day)], compact=True)
                self.assertEqual(code, 0)
                self.assertFalse({"users", "names", "user_codes"} & compact.keys())
                self.assertEqual(len(compact["hours"]), 24)
                for key in ("hours", "summary", "revision", "date"):
                    self.assertEqual(compact[key], original[key])
                users = original["users"]
                self.assertEqual(compact["summary"]["current_complete_users"],
                                 sum(u["current_status"] == "complete" for u in users))
                self.assertEqual(compact["summary"]["anomaly_users"], sum(bool(u["flags"]) for u in users))
                for flag, count in compact["summary"]["flag_counts"].items():
                    self.assertEqual(count, sum(flag in u["flags"] for u in users))

    def test_cli_profile_preserves_all_cells_and_revision(self):
        for code, revision, first in (("partial", 2, None), ("zero", 2, "0"), ("zero", 1, None)):
            argv = ["gridline monitor", "--market", "guangdong", "--date", str(TODAY),
                    "--revision", str(revision), "--view", "user", "--user-code", code, "--profile"]
            with (self.subTest(code=code, revision=revision), patch("sys.argv", argv),
                  patch.object(inspection, "local_connection", return_value=self.dsn), redirect_stdout(StringIO()) as out):
                self.assertEqual(inspection.main(), 0)
                received = json.loads(out.getvalue())
                expected = monitor.get_user(self.dsn, code, TODAY, revision, profile=True)
                self.assertEqual(received, json.loads(json.dumps(expected, default=str)))
                self.assertEqual(len(received["days"]), 25)
                self.assertTrue(all(len(d["values"]) == 24 for d in received["days"]))
                self.assertEqual(received["days"][-1]["values"][0], first)
                self.assertEqual(received["hours"][0]["current_mwh"], first)

    def test_profile_gallery_matches_raw_detail_at_selected_revision(self):
        batch = profile_windows(self.dsn, "guangdong", TODAY, 2, ["partial", "zero", "absent"])
        self.assertEqual((batch["start"], batch["end"], batch["revision"]), (TODAY - timedelta(days=24), TODAY, 2))
        self.assertEqual(set(batch["users"]), {"partial", "zero", "absent"})
        self.assertEqual(batch["users"]["absent"], [])
        for code in ("partial", "zero"):
            days = monitor.get_user(self.dsn, code, TODAY, 2, profile=True)["days"]
            expected = {d["date"]: (d["values"], d["status"], d["observed_mwh"]) for d in days if d["status"] != "absent"}
            self.assertEqual({d["date"]: (d["values"], d["status"], d["mwh"]) for d in batch["users"][code]}, expected)
        old = profile_windows(self.dsn, "guangdong", TODAY, 1, ["partial"])
        self.assertNotIn(TODAY, [d["date"] for d in old["users"]["partial"]])

    def test_selected_hour_lists_only_day_flags_and_keeps_missing_distinct(self):
        start = monitor.get_day(self.dsn, TODAY, 2, hour=0)["users"]
        self.assertEqual([(u["user_code"], u["current_mwh"], u["difference_mwh"]) for u in start],
                         [("partial", None, None)])
        later = monitor.get_day(self.dsn, TODAY, 2, hour=1)["users"]
        self.assertEqual((later[0]["current_mwh"], later[0]["reference_mwh"]), ("2", None))
        day = monitor.get_day(self.dsn, RULE_DAY, 2)
        selected = monitor.get_day(self.dsn, RULE_DAY, 2, hour=0)["users"]
        self.assertEqual({u["user_code"] for u in selected}, {u["user_code"] for u in day["users"] if u["flags"]})
        all_users = monitor.get_day(self.dsn, RULE_DAY, 2, hour=0, include_unflagged=True)["users"]
        self.assertEqual({u["user_code"] for u in all_users}, {u["user_code"] for u in day["users"]})
        self.assertTrue(any(not u["flags"] for u in all_users))
        row = next(u for u in selected if u["user_code"] == "individual")
        self.assertEqual((row["current_mwh"], row["reference_mwh"], row["difference_mwh"]), ("130", "100", "30"))

    def test_latest_receipt_includes_unusable_records_and_respects_revision(self):
        report = monitor.get_day(self.dsn)
        self.assertEqual((report["date"], report["revision"], report["latest_observed_date"]), (TODAY + timedelta(days=1), 2, TODAY))
        self.assertEqual(report["summary"]["flag_counts"]["invalid"], 1)
        self.assertEqual(report["summary"]["flag_counts"]["missing_hours"], 1)
        self.assertIsNone(report["summary"]["observed_mwh"])
        self.assertTrue(all(h["users"] == 0 and h["mwh"] is None for h in report["hours"]))
        self.assertEqual(monitor.get_day(self.dsn, revision=1)["date"], YESTERDAY)
        old = monitor.get_day(self.dsn, TODAY, 1)
        self.assertEqual(old["summary"]["status"], "no_data")
        self.assertEqual(old["users"], [])
        self.assertIsNone(old["summary"]["observed_mwh"])
        with self.assertRaisesRegex(ValueError, "未知结算修订号"):
            monitor.get_day(self.dsn, TODAY, 999)

    def test_individual_three_complete_same_type_days_and_strict_threshold(self):
        report = monitor.get_day(self.dsn, RULE_DAY, 2)
        users = {u["user_code"]: u for u in report["users"]}
        self.assertEqual(report["day_type"], "工")
        for code in ("above", "near", "near_larger", "individual", "revision_bound"):
            self.assertEqual(users[code]["flags"], ["high"], code)
        codes = list(users)
        self.assertLess(codes.index("near_larger"), codes.index("near"))
        self.assertEqual(users["below"]["flags"], ["low"])
        self.assertEqual(Decimal(users["below"]["deviation_pct"]), 11)
        for code in ("edge_up", "edge_down"):
            self.assertEqual(users[code]["flags"], [])
            self.assertEqual(Decimal(users[code]["deviation_pct"]), 10)
        self.assertEqual(users["all_zero"]["flags"], ["zero", "low"])
        self.assertEqual(users["net_zero"]["flags"], ["low"])
        self.assertEqual(users["daily_check"]["flags"], ["daily_check", "zero"])
        self.assertEqual(users["zero_on_zero"]["flags"], ["zero"])
        self.assertEqual(users["base_zero"]["flags"], [])
        for code in ("base_zero", "zero_on_zero"):
            self.assertEqual(users[code]["reference_mwh"], "0")
            self.assertIsNone(users[code]["deviation_pct"])
        self.assertEqual(report["summary"]["anomaly_users"], sum(bool(u["flags"]) for u in users.values()))
        for revision, code in ((1, "revision_bound"), (2, "short")):
            profile = monitor.get_user(self.dsn, code, RULE_DAY, revision)
            self.assertEqual(profile["reference_count"], 2)
            self.assertIsNone(profile["reference_mwh"])
            self.assertIsNone(profile["deviation_pct"])
            self.assertEqual(profile["flags"], [])
        individual = monitor.get_user(self.dsn, "individual", RULE_DAY, 2)
        self.assertEqual(individual["flags"], users["individual"]["flags"])
        self.assertEqual([r["date"].day for r in individual["reference_days"]], [12, 10, 6])
        self.assertEqual(individual["hours"][0]["reference_mwh"], "100")
        self.assertEqual(individual["difference_mwh"], "30")
        makeup = monitor.get_user(self.dsn, "holiday_peak", date(2026, 10, 10), 2)
        self.assertEqual(makeup["day_type"], "工")
        self.assertEqual([r["date"] for r in makeup["reference_days"]],
                         [date(2026, 10, 9), date(2026, 10, 8), date(2026, 9, 30)])
        self.assertEqual(makeup["flags"], ["high"])

    def test_profile_heatmap_preserves_raw_hours_through_correction_and_restore(self):
        cell = dict(market="guangdong", revision=2, day=TODAY, user_code="partial", hour=0,
                    actor="核对员", reason="对照原件")

        def window():
            return monitor.get_user(self.dsn, "partial", TODAY, 2, profile=True)["days"]

        days = window()
        self.assertEqual([d["date"] for d in days], [TODAY - timedelta(days=i) for i in reversed(range(25))])
        self.assertTrue(all(len(d["values"]) == 24 for d in days))
        self.assertIsNone(days[-1]["values"][0])
        self.assertEqual(days[-1]["corrections"], {})
        request_id = uuid4()
        sample_processing.save(self.dsn, **cell, value="0", expected=None, request_id=request_id)
        updated = window()[-1]
        self.assertEqual(updated["values"], days[-1]["values"])
        self.assertEqual(updated["corrections"], {0: "0"})
        sample_processing.save(self.dsn, **cell, value=None, expected=request_id, request_id=uuid4())
        self.assertEqual(window()[-1], days[-1])

    def test_user_history_retains_partial_hours_and_absences(self):
        result = monitor.get_user(self.dsn, "partial", TODAY, 2)
        self.assertEqual(len(result["days"]), 14)
        self.assertEqual(result["days"][0]["date"], TODAY - timedelta(days=13))
        self.assertIsNone(result["days"][-1]["mwh"])
        self.assertEqual(result["days"][-1]["observed_mwh"], "46")
        self.assertEqual(result["received_hours"], 23)
        self.assertEqual(len(result["hours"]), 24)
        self.assertIsNone(result["hours"][0]["current_mwh"])
        self.assertEqual(result["hours"][1]["current_mwh"], "2")
        missing = monitor.get_user(self.dsn, "old", TODAY, 2)
        self.assertEqual(missing["current_status"], "absent")
        self.assertIsNone(missing["observed_mwh"])
        self.assertEqual(missing["days"][-2]["status"], "complete")
        invalid = monitor.get_user(self.dsn, "invalid", TODAY + timedelta(days=1), 2)
        self.assertEqual(invalid["record_status"], "CONFLICT")
        self.assertIsNone(invalid["hours"][0]["current_mwh"])
