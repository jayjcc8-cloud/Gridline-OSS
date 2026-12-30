"""Check period forecasts with two known settlement snapshots in an isolated database."""

from datetime import date, datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import psycopg
from psycopg.rows import dict_row

from tests.db_fixture import temporary_database

from src.forecast import candidates, decisions, inputs, periods, recent_load
from src.forecast.reference_days import roster_preview
from src.portfolio.rosters import import_roster
from src.markets import read_snapshot


CUTOFF = datetime.fromisoformat("2023-12-25T10:00:00+08:00")
LATE_CUTOFF = datetime.fromisoformat("2023-12-25T15:00:00+08:00")
FIRST = date(2023, 12, 11)
DAY = timedelta(days=1)


class PeriodForecastTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = cls.enterClassContext(temporary_database("periods"))
        with psycopg.connect(cls.dsn) as conn:
            conn.execute(
                (Path(__file__).resolve().parents[1] / "src/markets/guangdong/schema.sql").read_text()
            )
            for revision, at in ((1, 7), (2, 13)):
                conn.execute(
                    """
                    INSERT INTO archive_snapshots(snapshot_id, ingested_at, date_from, date_to, summary)
                    VALUES (%s, %s, '2023-12-10', '2023-12-25', '{}')
                """,
                    (f"test-{revision}", CUTOFF.replace(hour=at)),
                )
                conn.execute(
                    "INSERT INTO settlement_batches VALUES (%s,%s)", (f"test-{revision}", revision)
                )
            conn.execute(
                """
                INSERT INTO semantics_confirmations
                    (confirmation_id, imported_at, unit, measure_type, interval_semantics, status, version)
                VALUES ('hourly',%s,'MWh','ENERGY','HOUR_STARTING','APPLIED','1')
            """,
                (CUTOFF.replace(hour=6),),
            )
            for offset in range(-1, 15):
                d = FIRST + offset * DAY
                rate = d.weekday() + 1 if 0 <= offset < 14 else 900
                readings = {"A": [0] + [rate] * 22 + [2 * rate], "B": [1] * 24, "Z": [0] * 24}
                # Only one complete Thursday for P. One NULL invalidates this entire reference day.
                if d.weekday() == 3:
                    readings["P"] = [None if offset == 3 else 10] + [10] * 23
                for user, values in readings.items():
                    conn.execute(
                        "INSERT INTO settlement_day_versions VALUES (%s,%s,1,NULL,'VALID',NULL,'{}')",
                        (user, d),
                    )
                    revised = user == "A" and offset == 0
                    conn.execute(
                        "INSERT INTO settlement_curve_versions VALUES (%s,%s,1,%s,%s)",
                        (user, d, 2 if revised else None, values),
                    )
                    if revised:
                        conn.execute(
                            "INSERT INTO settlement_curve_versions VALUES (%s,%s,2,NULL,%s)",
                            (user, d, [20] * 24),
                        )

    def test_weekday_preview_is_read_only_and_rechecks_exact_inputs_at_save(self):
        self.roster("base", CUTOFF.replace(hour=7), [self.member("A"), self.member("MISSING")])
        args = {"market": "guangdong", "portfolio": self._testMethodName, "delivery_date": date(2023, 12, 26),
                "cutoff": CUTOFF, "max_days": 4}
        with read_snapshot(self.dsn, "guangdong") as conn:
            preview = candidates.preview_weekday(conn, **args)
        self.assertEqual(preview["coverage"], {"members": 2, "covered": 1, "missing": 1})
        self.assertIsNone(preview["total_mwh"])
        self.assertEqual(preview["gaps"][0]["user_code"], "MISSING")
        self.assertEqual(candidates.list_candidates(self.dsn, portfolio=self._testMethodName), [])
        command = dict(**args, scope="roster", min_days=1, method=candidates.METHOD, lookback_days=28,
                       request_id=self._testMethodName, expected_candidate_id=preview["expected_candidate_id"])
        self.roster("correction", CUTOFF.replace(hour=8), [self.member("B")])
        with self.assertRaises(candidates.ForecastInputsChanged):
            candidates.generate(self.dsn, **command)
        self.assertEqual(candidates.list_candidates(self.dsn, portfolio=self._testMethodName), [])
        with read_snapshot(self.dsn, "guangdong") as conn:
            fresh = candidates.preview_weekday(conn, **args)
        command["expected_candidate_id"] = fresh["expected_candidate_id"]
        saved = candidates.generate(self.dsn, **command)
        self.assertEqual(saved["candidate_id"], fresh["expected_candidate_id"])
        receipt, = inputs.trace(self.dsn, candidate_id=saved["candidate_id"])
        self.assertEqual(receipt["origin"], "recorded")
        self.assertEqual(receipt["inputs"]["roster_version"], saved["roster_version"])
        self.assertEqual(receipt["inputs"]["input"]["snapshot_id"], saved["input"]["snapshot_id"])
        self.assertFalse(saved["adoptable"])
        self.assertEqual(candidates.generate(self.dsn, **command), saved)

    def test_no_automatic_rollover_to_next_year(self):
        self.roster("base", CUTOFF.replace(hour=7), [dict(self.member("A"), valid_to="2024-01-01")])
        args = {"market": "guangdong", "portfolio": self._testMethodName, "delivery_date": date(2024, 1, 1),
                "cutoff": CUTOFF, "max_days": 1}
        with read_snapshot(self.dsn, "guangdong") as conn, self.assertRaisesRegex(ValueError, "没有有效代理关系"):
            candidates.preview_weekday(conn, **args)
        with self.assertRaisesRegex(ValueError, "没有有效代理关系"):
            candidates.generate(self.dsn, **args, scope="roster", min_days=1)
        self.assertEqual(candidates.list_candidates(self.dsn, portfolio=self._testMethodName), [])

    def forecast(self, horizon, start, end, **kwargs):
        args = dict(
            cutoff=CUTOFF,
            market="guangdong",
            portfolio=self._testMethodName,
            scope="roster",
            lookback_days=14,
            max_days=2,
            min_days=2,
        )
        return periods.generate(
            self.dsn, horizon=horizon, start_date=start, end_date=end, **(args | kwargs)
        )

    def roster(self, batch, known, records, *, portfolio=None):
        data = dict(
            market="guangdong",
            portfolio=portfolio or self._testMethodName,
            batch_id=batch,
            known_at=known.isoformat(),
            evidence="合成名单",
            known_at_evidence="合成回执",
            records=records,
        )
        if batch == "base":
            data.update(kind="baseline", baseline_date="2023-12-01")
        else:
            data.update(kind="change", baseline_id="base")
        with TemporaryDirectory() as folder:
            path = Path(folder) / "roster.json"
            path.write_text(json.dumps(data, ensure_ascii=False))
            import_roster(self.dsn, path)

    @staticmethod
    def member(user, start="2023-12-01", end=None):
        return dict(
            user_code=user,
            relation_id=user,
            version=1,
            scope="settlement_user",
            source_row="测试行",
            valid_from=start,
            valid_to=end,
        )

    def test_selected_reference_curves_share_complete_users_across_all_days(self):
        self.roster("base", CUTOFF.replace(hour=7), [self.member(code) for code in ("A", "P", "Z")])
        dates = [FIRST, FIRST + 3*DAY, FIRST + 10*DAY]
        options = dict(market="guangdong", portfolio=self._testMethodName, delivery_date=CUTOFF.date()+DAY,
                       cutoff=CUTOFF, comparison=True)
        preview = roster_preview(self.dsn, reference_dates=dates + [FIRST], **options)
        self.assertEqual(preview["common_users"], 2)
        self.assertEqual([(d["covered"], Decimal(d["hours"][1])) for d in preview["days"]], [(3, 4), (2, 4), (2, 1)])
        self.assertEqual([Decimal(v) for v in preview["mean_hours"]], [0] + [3]*22 + [6])
        with self.assertRaisesRegex(ValueError, "截止前结束"):
            roster_preview(self.dsn, reference_dates=[*dates, CUTOFF.date()], **options)

    def test_reference_mean_without_complete_users_is_missing(self):
        self.roster("base", CUTOFF.replace(hour=7), [self.member("P")])
        preview = roster_preview(self.dsn, market="guangdong", portfolio=self._testMethodName,
                                 delivery_date=CUTOFF.date()+DAY, cutoff=CUTOFF, comparison=True,
                                 reference_dates=[FIRST, FIRST + 3*DAY, FIRST + 10*DAY])
        self.assertEqual((preview["common_users"], preview["mean_hours"]), (0, [None]*24))
        self.assertTrue(all(day["hours"] == [None]*24 for day in preview["days"]))

    def test_cross_month_roster_and_late_updates(self):
        self.roster(
            "base",
            CUTOFF.replace(hour=7),
            [self.member("A", end="2024-02-01") | {"profile": {"source_names": ["原用户"]}},
             self.member("B", start="2024-02-01") | {"profile": {"source_names": ["新用户"]}}, self.member("Z")],
        )
        self.roster("late", CUTOFF.replace(hour=13), [self.member("P", start="2024-02-01")])
        start, end = date(2024, 1, 31), date(2024, 2, 2)
        morning = self.forecast("multi_day", start, end, scope="roster")
        self.assertEqual((morning["reference_start"], morning["reference_end"]), ("2023-12-11", "2023-12-24"))
        self.assertEqual(morning["settlement_revision"], 1)
        self.assertEqual([d["date"] for d in morning["days"]], ["2024-01-31", "2024-02-01", "2024-02-02"])
        self.assertEqual([Decimal(d["total_mwh"]) for d in morning["days"]], [72, 24, 24])
        self.assertEqual([Decimal(m["total_mwh"]) for m in morning["months"]], [72, 48])
        self.assertEqual(Decimal(morning["summary"]["total_mwh"]), 120)
        before = periods.day_detail(self.dsn, morning["period_id"], start)
        after = periods.day_detail(self.dsn, morning["period_id"], end)
        self.assertNotIn("names", before)
        for day, names in ((start, {"A": "原用户"}), (end, {"B": "新用户"})):
            self.assertEqual(periods.day_detail(self.dsn, morning["period_id"], day, include_context=True)["names"], names)
        self.assertEqual({u["user_code"] for u in before["users"]}, {"A", "Z"})
        self.assertEqual({u["user_code"] for u in after["users"]}, {"B", "Z"})
        self.assertEqual(Decimal(before["hours"][0]["total_mwh"]), 0)
        self.assertEqual(Decimal(before["hours"][-1]["total_mwh"]), 6)
        late = self.forecast("multi_day", start, end, scope="roster", cutoff=LATE_CUTOFF)
        self.assertEqual(late["settlement_revision"], 2)
        frozen, = inputs.trace(self.dsn, period_id=morning["period_id"])
        self.assertEqual(frozen["inputs"]["settlement_revision"], 1)
        self.assertEqual([d["roster_version"] for d in frozen["inputs"]["days"]],
                         [d["roster_version"] for d in morning["days"]])
        self.assertIsNone(late["summary"]["total_mwh"])
        self.assertEqual([d["members"] for d in late["days"]], [2, 3, 3])
        self.assertEqual(late["summary"]["complete_days"], 1)
        self.assertEqual(Decimal(late["summary"]["observed_mwh"]), 120)
        self.assertEqual(periods.read(self.dsn, morning["period_id"]), morning)
        self.assertEqual(self.forecast("multi_day", start, end, scope="roster"), morning)
        self.assertEqual(periods.list_periods(self.dsn, "multi_day", market="hainan"), [])
        self.assertEqual(periods.list_periods(self.dsn, market="guangdong", portfolio="另一盘"), [])
        self.assertIn(morning["period_id"], {p["period_id"] for p in periods.list_periods(
            self.dsn, "multi_day", market="guangdong")})
        self.assertEqual(
            {
                p["period_id"]
                for p in periods.list_periods(self.dsn, "multi_day", market="guangdong", portfolio=self._testMethodName)
            },
            {morning["period_id"], late["period_id"]},
        )

    def test_leap_year_month_rollup_and_frozen_reference_values(self):
        self.roster("base", CUTOFF.replace(hour=7),
                    [self.member("A"), self.member("B"), self.member("Z"), self.member("P")])
        start, end = date(2024, 1, 1), date(2024, 12, 31)
        year = self.forecast("annual", start, end)
        self.assertEqual(len(year["days"]), 366)
        self.assertEqual(len(year["months"]), 12)
        self.assertEqual(year["summary"]["covered_member_days"], 3 * 366)
        self.assertEqual(year["summary"]["member_days"], 4 * 366)
        self.assertIsNone(year["summary"]["total_mwh"])
        self.assertEqual([(r["user_code"], r["days"], r["first"]) for r in year["coverage_gaps"]["users"]],
                         [("P", 366, "2024-01-01")])
        with psycopg.connect(self.dsn) as conn:
            conn.execute("UPDATE forecast.periods SET calendar=calendar-'coverage_gaps' WHERE period_id=%s",
                         (year["period_id"],))
        self.assertEqual(periods.read(self.dsn, year["period_id"]), year)
        self.assertEqual(year["summary"]["complete_days"], 0)
        expected = sum(24 * (1 + (start + n * DAY).isoweekday()) for n in range(366))
        self.assertEqual(Decimal(year["summary"]["observed_mwh"]), expected)
        self.assertEqual(sum(Decimal(r["observed_mwh"]) for r in year["months"]), expected)
        month = self.forecast("monthly", date(2024, 2, 1), date(2024, 2, 29))
        self.assertEqual(month["summary"]["day_count"], 29)
        self.assertEqual(month["summary"]["observed_mwh"], year["months"][1]["observed_mwh"])
        leap_day = date(2024, 2, 29)
        detail = periods.day_detail(self.dsn, year["period_id"], leap_day)
        users = {u["user_code"]: u for u in detail["users"]}
        self.assertEqual(users["A"]["reference_dates"], ["2023-12-21", "2023-12-14"])
        self.assertEqual(list(map(Decimal, users["Z"]["values"])), [0] * 24)
        self.assertEqual(users["P"]["values"], [None] * 24)
        self.assertEqual(users["P"]["reference_dates"], ["2023-12-21"])
        self.assertEqual([r["date"] for r in users["P"]["rejected_dates"]], ["2023-12-14"])
        self.assertEqual(Decimal(detail["hours"][0]["observed_mwh"]), 1)
        self.assertEqual(Decimal(detail["hours"][-1]["observed_mwh"]), 9)
        later = self.forecast("annual", start, end, cutoff=LATE_CUTOFF)
        self.assertNotEqual(later["period_id"], year["period_id"])
        # Only the Monday template changes: old A totals 24 MWh/day, new (24+480)/2.
        mondays = sum((start + n * DAY).weekday() == 0 for n in range(366))
        self.assertEqual(Decimal(later["summary"]["observed_mwh"]), expected + 228 * mondays)
        self.assertEqual(periods.day_detail(self.dsn, year["period_id"], leap_day), detail)

    def test_empty_membership_and_period_boundaries(self):
        self.roster("base", CUTOFF.replace(hour=7), [self.member("Z", end="2024-01-02")])
        start = date(2024, 1, 1)
        forecast = self.forecast("multi_day", start, date(2024, 1, 2), scope="roster")
        first, empty = forecast["days"]
        self.assertEqual((first["members"], Decimal(first["total_mwh"])), (1, 0))
        self.assertEqual((empty["members"], empty["covered"]), (0, 0))
        self.assertIsNone(empty["observed_mwh"])
        self.assertIsNone(empty["total_mwh"])
        self.assertIsNone(forecast["summary"]["total_mwh"])
        self.assertEqual(forecast["coverage_gaps"], {"users": [], "empty_dates": ["2024-01-02"]})
        pid = forecast["period_id"]
        self.assertEqual(periods.day_detail(self.dsn, pid, start + DAY)["users"], [])
        for read in (periods.day_detail, periods.recent_for_day):
            with self.assertRaisesRegex(LookupError, "交付日不在"):
                read(self.dsn, pid, start - DAY)
            with self.assertRaisesRegex(LookupError, "版本不存在"):
                read(self.dsn, "absent", start)
        for horizon, begin, end in (
            ("multi_day", start, start - DAY),
            ("monthly", date(2024, 2, 1), date(2024, 2, 28)),
            ("annual", date(2024, 1, 2), date(2024, 12, 31)),
            ("monthly", date(2023, 12, 1), date(2023, 12, 31)),
        ):
            with self.subTest(horizon=horizon, begin=begin, end=end), self.assertRaises(ValueError):
                self.forecast(horizon, begin, end)

    def test_single_day_reads_do_not_transfer_the_other_templates(self):
        from contextlib import nullcontext
        from unittest.mock import patch
        from psycopg.types.json import set_json_loads

        self.roster("base", CUTOFF.replace(hour=7), [self.member("A")])
        monday = date(2024, 1, 1)
        pid = self.forecast("multi_day", monday, monday + DAY)["period_id"]

        def decode(data):
            if b"2023-12-19" in bytes(data):
                raise AssertionError("查询周一详情时不应传输周二的参考日")
            return json.loads(data)

        with psycopg.connect(self.dsn) as conn, patch.object(periods, "read_connection", return_value=nullcontext(conn)):
            set_json_loads(decode, conn)
            detail = periods.day_detail(self.dsn, pid, monday)
            self.assertEqual(detail["reference_window_dates"], ["2023-12-18", "2023-12-11"])
            self.assertEqual(periods.recent_for_day(self.dsn, pid, monday)["settlement_revision"], 1)

    def test_recent_daily_means_are_read_only_and_day_ahead_confirmation_is_per_user(self):
        self.roster("base", CUTOFF.replace(hour=7),
                    [self.member("A"), self.member("B"), self.member("Z")])
        delivery = date(2023, 12, 26)
        forecast = candidates.generate(self.dsn, market="guangdong", portfolio=self._testMethodName, scope="roster",
                                       delivery_date=delivery, cutoff=CUTOFF, reference_dates=[FIRST])
        cid = forecast["candidate_id"]
        report = recent_load.assess(self.dsn, forecast, forecast["users"])
        self.assertEqual((report["latest_date"], report["settlement_revision"]), ("2023-12-24", 1))
        flags = {f["user_code"]: f for f in report["flags"]}
        self.assertEqual(list(flags), ["Z", "A"])
        self.assertEqual(flags["Z"]["kind"], "recent_zero")
        self.assertEqual(flags["A"]["dates"], ["2023-12-22", "2023-12-23", "2023-12-24"])
        self.assertEqual(list(map(Decimal, flags["A"]["daily_mwh"])), [120, 144, 168])
        self.assertEqual([Decimal(flags["A"][k]) for k in ("mean_mwh","reference_mwh","deviation_pct")], [144, 24, 500])
        self.assertEqual(decisions.draft(self.dsn, cid)["revision"], 0)
        chosen = flags["A"]
        command = dict(expected_revision=0, request_id="one-user", actor="值班员", reason="逐户核过近三日",
                       source="结算修订 1", items=[dict(kind="user_target", hour=h, user_code="A", value=v)
                                                   for h, v in enumerate(chosen["suggested_hours"])])
        final = decisions.edit(self.dsn, cid, **command)
        self.assertEqual(decisions.edit(self.dsn, cid, **command), final)
        users = {u["user_code"]: u for u in final["users"]}
        self.assertEqual(users["A"]["final"], chosen["suggested_hours"])
        self.assertEqual(Decimal(users["A"]["values"][-1]), 2)
        self.assertEqual(users["B"]["final"], users["B"]["values"])
        self.assertEqual(Decimal(final["total_mwh"]), 168)
        # A second user's edit and a lost-response retry must preserve the first 24 cells.
        targets = ["3.2", *flags["Z"]["suggested_hours"][1:]]
        second = dict(command, expected_revision=1, request_id="next-user", reason="复核零电量用户",
                      items=[dict(kind="user_target", hour=h, user_code="Z", value=v) for h, v in enumerate(targets)])
        saved = decisions.edit(self.dsn, cid, **second)
        self.assertEqual(decisions.edit(self.dsn, cid, **second), saved)
        self.assertEqual(saved["revision"], 2)
        self.assertEqual([row["items"] for row in saved["adjustments"]], [command["items"], second["items"]])
        self.assertEqual([row["reason"] for row in saved["adjustments"]], [command["reason"], second["reason"]])
        after = {user["user_code"]: user["final"] for user in saved["users"]}
        self.assertEqual(after, {"A": chosen["suggested_hours"], "B": users["B"]["values"], "Z": targets})
        other = "乙盘 + 2"
        self.roster("base", CUTOFF.replace(hour=7), [self.member("B")], portfolio=other)
        distinct = candidates.generate(self.dsn, market="guangdong", portfolio=other, scope="roster",
                                       delivery_date=delivery, cutoff=CUTOFF, reference_dates=[FIRST])
        listed, = candidates.list_candidates(self.dsn, "guangdong", other, delivery)
        self.assertEqual(listed["candidate_id"], distinct["candidate_id"])
        self.assertNotEqual(listed["candidate_id"], cid)
        untouched = decisions.draft(self.dsn, listed["candidate_id"])
        self.assertEqual((untouched["portfolio"], untouched["revision"], len(untouched["users"])), (other, 0, 1))
        late = candidates.generate(self.dsn, market="guangdong", portfolio=self._testMethodName, scope="roster",
                                  delivery_date=delivery, cutoff=LATE_CUTOFF, reference_dates=[FIRST])
        late_a = next(f for f in recent_load.assess(self.dsn, late, late["users"])["flags"] if f["user_code"] == "A")
        self.assertEqual(Decimal(late_a["reference_mwh"]), 480)
        self.assertEqual(recent_load.assess(self.dsn, forecast, forecast["users"]), report)

    def test_recent_threshold_gaps_and_measured_zero(self):
        end = FIRST + 10 * DAY
        user = {"user_code": "x", "values": ["10"] + ["0"] * 23}
        def readings(n, offsets=(2, 1, 0)):
            return [(end - i * DAY, [Decimal(n)] + [Decimal(0)] * 23) for i in offsets]
        for value in ("9", "11", "10.0001"):
            self.assertEqual(recent_load._assess(user, readings(value), end)[0], "within_threshold")
        for value in ("11.00001", "8.99999"):
            self.assertEqual(recent_load._assess(user, readings(value), end)[0], "deviation")
        self.assertEqual(recent_load._assess(user, readings("0"), end)[0], "recent_zero")
        self.assertEqual(recent_load._assess(user, readings("0", (3, 1, 0)), end)[0], "deviation")
        self.assertEqual(recent_load._assess(user, readings("0", (2, 1)), end)[0], "insufficient_days")
        balanced = [(d, [Decimal(-1), Decimal(1)] + curve[2:]) for d,curve in readings("0")]
        self.assertEqual(recent_load._assess(user, balanced, end)[0], "deviation")
        for reference in (["0"]*24, [None]*24):
            self.assertEqual(recent_load._assess(dict(user, values=reference), readings("2"), end)[0],
                             "no_comparable_reference")

    def test_recent_window_skips_invalid_days_for_mean_but_never_for_continuous_zero(self):
        from src.markets.guangdong import store

        code = "gap-window"
        with psycopg.connect(self.dsn, row_factory=dict_row) as conn:
            conn.execute("SET LOCAL search_path TO gd_settlement, pg_catalog")
            for age in range(4):
                day = CUTOFF.date() - (age + 1) * DAY
                conn.execute("INSERT INTO settlement_day_versions VALUES (%s,%s,1,NULL,'VALID',NULL,'{}')", (code, day))
                conn.execute("INSERT INTO settlement_curve_versions VALUES (%s,%s,1,NULL,%s)",
                             (code, day, ([None] if age == 1 else [0]) + [0]*23))
            latest, days = recent_load._window(store, conn, "guangdong", CUTOFF.date(), 1, [code])
            self.assertEqual([d for d,_ in days[code]], [CUTOFF.date()-n*DAY for n in (1,3,4)])
            self.assertEqual(recent_load._assess({"user_code":code, "values":["1"]*24}, days[code], latest)[0],
                             "deviation")
            conn.rollback()

    def test_missing_day_total_disqualifies_a_full_zero_curve_from_recent_shutdown(self):
        from unittest.mock import Mock
        from src.markets import interval_bounds
        last = date(2026, 11, 27)
        conn, market = Mock(), Mock()
        conn.execute.return_value.fetchone.return_value = {"first": last - 2 * DAY, "last": last}
        market._user_days.return_value = [
            {"user_code": "A", "reading_date": last - i * DAY, "record_status": "PARTIAL" if i == 1 else "VALID",
             "amounts": [Decimal(0)] * 24} for i in (2, 1, 0)
        ]
        _, by_user = recent_load._window(market, conn, "hainan", last + DAY, 1, ["A"])
        self.assertEqual([day for day, _ in by_user["A"]], [last, last - 2 * DAY])
        self.assertEqual(recent_load._assess({"values": ["0"] * 24}, by_user["A"], last), ("insufficient_days", None))
        self.assertEqual(interval_bounds(date(2024, 2, 29), 23)["interval_end"], "2024-03-01T00:00:00+08:00")
        with self.assertRaisesRegex(ValueError, "超出可表示范围"):
            interval_bounds(date.max, 23)

    def test_confirmed_multi_day_curve_is_frozen_for_one_user_and_delivery_day(self):
        self.roster("base", CUTOFF.replace(hour=7),
                    [self.member("A"), self.member("B"), self.member("Z"), self.member("P")])
        start = date(2024, 1, 31)
        base = self.forecast("multi_day", start, start+2*DAY)
        pid = base["period_id"]
        evidence = periods.recent_for_day(self.dsn, pid, start)
        self.assertEqual(evidence["counts"]["insufficient_days"], 1)
        for flag in evidence["flags"]:
            self.assertTrue(all(d < CUTOFF.date().isoformat() for d in flag["dates"]))
        initial = periods.day_detail(self.dsn, pid, start)
        target = dict(user_code="A", values=["0.000"]*24, actor="测试交易员", reason="逐户确认停用", source="固定结算版本")
        adjusted = periods.adjust_user(self.dsn, pid, start, **target)
        new = adjusted["period_id"]
        self.assertEqual(adjusted["parent_period_id"], pid)
        self.assertEqual(periods.adjust_user(self.dsn, pid, start, **target), adjusted)
        self.assertEqual(periods.read(self.dsn, pid), base)
        self.assertEqual(periods.day_detail(self.dsn, pid, start), initial)
        detail = periods.day_detail(self.dsn, new, start)
        old_users = {u["user_code"]: u for u in initial["users"]}
        for user in detail["users"]:
            if user["user_code"] == "A":
                self.assertEqual(user["values"], old_users["A"]["values"])
                self.assertEqual(user["final"], target["values"])
                self.assertEqual(user["adjustment"]["reason"], target["reason"])
            else:
                self.assertEqual(user, old_users[user["user_code"]])
        self.assertEqual([Decimal(h["observed_mwh"]) for h in detail["hours"]], [1]*24)
        self.assertEqual(adjusted["days"][1:], base["days"][1:])
        self.assertEqual(adjusted["months"][1:], base["months"][1:])
        self.assertEqual(Decimal(base["summary"]["observed_mwh"]) - Decimal(adjusted["summary"]["observed_mwh"]), 72)
        self.assertEqual(periods.recent_for_day(self.dsn, new, start), evidence)
        # A later confirmation retains earlier decisions and the same date on the parent version stays auditable.
        second = periods.adjust_user(self.dsn, new, start+DAY, **dict(target,user_code="B"))
        self.assertEqual(second["days"][0], adjusted["days"][0])
        self.assertNotEqual(second["days"][1], adjusted["days"][1])
        for invalid in (dict(user_code="outside"),dict(values=["0"]*23),dict(values=["NaN"]*24),dict(actor=" ")):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                periods.adjust_user(self.dsn, new, start, **(target | invalid))
        self.assertEqual(len([r for r in periods.list_periods(self.dsn) if r["portfolio"] == self._testMethodName]), 3)
