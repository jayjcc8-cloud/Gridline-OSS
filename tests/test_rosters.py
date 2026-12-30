"""Run with uv run python -m unittest tests.test_rosters against local PostgreSQL."""

import json
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import psycopg

from tests.db_fixture import temporary_database

from src.forecast import decisions
from src.forecast.candidates import ForecastInputsChanged, generate, read
from src.forecast.reference_days import roster_preview
from src.portfolio.rosters import import_roster, read_version, resolve


def instant(clock):
    return datetime.fromisoformat(f"2026-11-26T{clock}+08:00")


def relation(user, start="2026-11-01", end=None, **fields):
    return {"relation_id": "合同-" + user, "version": 1, "user_code": user,
            "scope": "settlement_user", "source_row": "合同附表第 2 行",
            "valid_from": start, "valid_to": end, **fields}


class TestRosters(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = cls.enterClassContext(temporary_database("roster"))

    def setUp(self):
        self.portfolio = self._testMethodName
        self.day = date(2026, 11, 27)

    def load(self, batch, clock, rows, *, market="guangdong", base=None, baseline_date="2026-11-01"):
        data = {"market": market, "portfolio": self.portfolio, "batch_id": batch,
                "kind": "change" if base else "baseline", "known_at": instant(clock).isoformat(),
                "evidence": "构造的关系清册", "known_at_evidence": "构造的收件回执", "records": rows}
        data.update({"baseline_id": base} if base else {"baseline_date": baseline_date})
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "roster.json"
            path.write_text(json.dumps(data, ensure_ascii=False))
            return import_roster(self.dsn, path)

    def get(self, clock, *, day=None, market="guangdong"):
        with psycopg.connect(self.dsn) as conn:
            return resolve(conn, market, self.portfolio, day or self.day, instant(clock))

    def test_join_exit_late_change_and_frozen_version(self):
        self.load("全量", "07:00", [relation("甲"), relation("乙")])
        self.load("退代理", "08:00", [relation("乙", end="2026-11-27", version=2)], base="全量")
        adding = [relation("丙", start="2026-11-27")]
        self.assertEqual(self.load("新增-丙", "09:00", adding, base="全量")["status"], "imported")
        self.assertEqual(self.load("新增-丙", "09:00", adding, base="全量")["status"], "unchanged")
        morning = self.get("10:00")
        self.assertCountEqual(morning["members"], ["甲", "丙"])
        self.assertCountEqual(self.get("10:00", day=date(2026, 11, 26))["members"], ["甲", "乙"])
        self.load("新增-丁", "13:10", [relation("丁", start="2026-11-27")], base="全量")
        self.assertEqual(morning, self.get("10:00"))
        self.assertEqual(self.get("13:09")["members"], morning["members"])
        self.assertCountEqual(self.get("13:10")["members"], ["甲", "丙", "丁"])
        self.load("撤销误登记", "14:00", [relation("丙", version=2, cancelled=True)], base="全量")
        self.assertCountEqual(self.get("14:00")["members"], ["甲", "丁"])
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(read_version(conn, morning["roster_version"]), morning)
        with self.assertRaisesRegex(ValueError, "不同内容"):
            self.load("新增-丙", "09:00", [], base="全量")

    def test_scope_conflicts_and_independent_markets(self):
        rows = [relation("甲"), relation("甲", relation_id="重叠合同", scope="meter:1"),
                relation("乙", scope="meter:2"), relation("丙", scope="meter:2"),
                relation("丁", scope="meter:3")]
        self.load("基准", "07:00", rows)
        gd = self.get("09:00")
        self.assertEqual(set(gd["conflicts"]), {"甲", "乙", "丙"})
        self.assertEqual(gd["scopes"], {"丁": "meter:3"})
        self.load("基准", "07:00", [relation("甲")], market="hainan")
        hn = self.get("09:00", market="hainan")
        self.assertEqual(hn["scopes"], {"甲": "settlement_user"})
        self.assertNotEqual(gd["roster_version"], hn["roster_version"])

    def test_unconfirmed_range_and_confirmed_empty(self):
        self.load("先到变更", "07:00", [relation("甲")], base="未到基准")
        with self.assertRaisesRegex(ValueError, "全量代理名单"):
            self.get("08:00")
        self.load("新全量", "09:00", [], baseline_date="2026-11-27")
        self.assertEqual(self.get("10:00")["members"], [])
        with self.assertRaisesRegex(ValueError, "全量代理名单"):
            self.get("10:00", day=date(2026, 11, 26))
        self.load("比对中的基准", "10:00", [relation("乙")], baseline_date="2026-11-27")
        with self.assertRaisesRegex(ValueError, "多份全量名单"):
            self.get("11:00")

    def test_tied_amendments_saved_as_unresolved(self):
        self.load("基准", "07:00", [relation("甲")])
        self.load("修订一", "08:00", [relation("甲", version=2)], base="基准")
        self.load("修订二", "09:00", [relation("甲", end="2026-11-27", version=2)], base="基准")
        uncertain = self.get("10:00")
        self.assertEqual(uncertain["members"], ["甲"])
        self.assertIn("甲", uncertain["conflicts"])
        self.assertNotIn("甲", uncertain["scopes"])
        self.load("核准退代理", "11:00", [relation("甲", end="2026-11-27", version=3)], base="基准")
        self.assertEqual(self.get("11:00")["members"], [])

    def test_roster_to_frozen_candidate(self):
        # Two settled Fridays. Only 丁's second hour of the first Friday is revised.
        with psycopg.connect(self.dsn) as conn:
            schema = Path(__file__).resolve().parents[1] / "src/markets/guangdong/schema.sql"
            conn.execute(schema.read_text())
            for revision, known in [(1, "07:00"), (2, "15:30")]:
                batch = f"构造结算{revision}"
                conn.execute("""INSERT INTO archive_snapshots
                    (snapshot_id, ingested_at, date_from, date_to, summary)
                    VALUES (%s,%s,'2026-11-13','2026-11-20','{}')""", (batch, instant(known)))
                conn.execute("INSERT INTO settlement_batches VALUES (%s,%s)", (batch, revision))
            conn.execute("""INSERT INTO semantics_confirmations
                (confirmation_id, imported_at, unit, measure_type, interval_semantics, status, version)
                VALUES ('构造口径',%s,'MWh','ENERGY','HOUR_STARTING','APPLIED','v1')""", (instant("07:00"),))
            sample = {"甲": [(0,4),(0,6)], "乙": [(20,20),(22,22)],
                      "丙": [(2,3),(4,5)], "丁": [(6,None),(8,0)]}
            for user, heads in sample.items():
                for day, pair in zip(["2026-11-13", "2026-11-20"], heads, strict=True):
                    next_revision = 2 if user == "丁" and day == "2026-11-13" else None
                    conn.execute("""INSERT INTO settlement_day_versions
                        VALUES (%s,%s,1,NULL,'VALID',NULL,'{}')""", (user, day))
                    conn.execute("INSERT INTO settlement_curve_versions VALUES (%s,%s,1,%s,%s)",
                                 (user, day, next_revision, [*pair, *([1] * 22)]))
            conn.execute("""INSERT INTO settlement_curve_versions VALUES
                ('丁','2026-11-13',2,NULL,%s)""", ([6, 2] + [1] * 22,))

        self.load("基准", "07:00", [relation("甲"), relation("乙")])
        self.load("退代理", "07:30", [relation("乙", end="2026-11-27", version=2)], base="基准")
        self.load("增代理-丙", "09:00", [relation("丙", start="2026-11-27")], base="基准")
        self.load("增代理-丁", "13:10", [relation("丁", start="2026-11-27")], base="基准")
        self.load("口径修订", "17:00", [relation("甲", scope="meter:单表", version=2)], base="基准")

        def candidate(clock):
            return generate(self.dsn, market="guangdong", portfolio=self.portfolio, delivery_date=self.day,
                            cutoff=instant(clock), scope="roster", lookback_days=14, max_days=2, min_days=2)

        morning = candidate("10:00")
        self.assertEqual(morning["roster_version"], self.get("10:00")["roster_version"])
        self.assertCountEqual([row["user_code"] for row in morning["users"]], ["甲","丙"])
        self.assertEqual([p["total_mwh"] for p in morning["hours"]], ["3","9"] + ["2"] * 22)
        self.assertEqual(morning["total_mwh"], "56")
        self.assertEqual(morning["settlement_revision"], 1)

        partial = candidate("13:10")
        self.assertEqual(partial["coverage"], {"members": 3, "covered": 2, "missing": 1})
        self.assertIsNone(partial["total_mwh"])
        self.assertEqual(partial["observed_mwh"], "56")
        self.assertTrue(all(p["total_mwh"] is None for p in partial["hours"]))
        ding = next(row for row in partial["users"] if row["user_code"] == "丁")
        self.assertEqual(ding["values"], [None] * 24)
        self.assertEqual(ding["reference_dates"], ["2026-11-20"])
        self.assertIn("2", ding["rejected_dates"][0]["reason"])

        corrected = candidate("16:00")
        self.assertEqual(corrected["settlement_revision"], 2)
        self.assertEqual([p["total_mwh"] for p in corrected["hours"]], ["10","10"] + ["3"] * 22)
        self.assertEqual(corrected["total_mwh"], "86")
        mismatched = candidate("17:00")
        jia = next(row for row in mismatched["users"] if row["user_code"] == "甲")
        self.assertEqual(jia["values"], [None] * 24)
        self.assertIn("计量范围", jia["gap"])
        self.assertIsNone(mismatched["total_mwh"])
        for result in [morning, partial, corrected]:
            self.assertEqual(read(self.dsn, result["candidate_id"]), result)
        self.assertEqual(candidate("13:10"), partial)

        # A roster and explicitly justified reference days select a different method.
        settings = dict(market="guangdong", portfolio=self.portfolio, delivery_date=self.day,
                        cutoff=instant("10:00"), scope="roster", lookback_days=14, max_days=2, min_days=2,
                        reference_basis="依据当期生产计划核对两个同班次日")
        dates = [date(2026, 11, 20), date(2026, 11, 13)]
        selected = generate(self.dsn, **settings, reference_dates=dates)
        self.assertEqual(selected["method"], "selected_days_mean_v1")
        self.assertEqual(selected["total_mwh"], "56")
        self.assertTrue(selected["adoptable"])
        self.assertNotEqual(selected["candidate_id"], morning["candidate_id"])
        self.assertEqual(selected, generate(self.dsn, **settings, reference_dates=list(reversed(dates))))
        with self.assertRaisesRegex(ValueError, "截止前结束"):
            generate(self.dsn, **settings, reference_dates=[dates[0], self.day])
        with self.assertRaisesRegex(ValueError, "代理名单"):
            generate(self.dsn, **(settings | {"scope": "sample"}), reference_dates=dates)

        # The manual screen's preview and the saved candidate must describe the same selected users.
        context = dict(market="guangdong", portfolio=self.portfolio, delivery_date=self.day, cutoff=instant("13:10"))
        preview = roster_preview(self.dsn, **context, reference_dates=dates)
        self.assertEqual(preview["excluded"], {"乙": ["2026-11-13", "2026-11-20"]})
        self.assertEqual(set(preview["gaps"]), {"丁"})
        self.assertEqual([row["covered"] for row in preview["days"]], [3, 2])
        compared = roster_preview(self.dsn, **context, reference_dates=dates, comparison=True)
        self.assertEqual((compared["members"], compared["common_users"]), (3, 2))
        self.assertEqual([d["covered"] for d in compared["days"]], [3, 2])
        self.assertEqual([d["hours"] for d in compared["days"]], [["4", "11"] + ["2"]*22, ["2", "7"] + ["2"]*22])
        self.assertEqual([d["daily_mwh"] for d in compared["days"]], ["59", "53"])
        options = dict(scope="roster", reference_dates=dates, expected_roster_version=preview["roster_version"],
                       expected_settlement_revision=preview["settlement_revision"])
        manual = generate(self.dsn, **context, **options)
        self.assertEqual(manual["roster_reconciliation"], preview)
        self.assertEqual(read(self.dsn, manual["candidate_id"])["roster_reconciliation"], preview)
        self.assertEqual(manual["coverage"], partial["coverage"])
        self.assertEqual(manual["observed_mwh"], "56")
        self.assertIsNone(manual["total_mwh"])
        self.assertEqual([u["values"] for u in manual["users"] if u["user_code"] == "丁"], [[None] * 24])
        self.assertNotIn("乙", [u["user_code"] for u in manual["users"]])
        with self.assertRaisesRegex(ForecastInputsChanged, "结算修订"):
            generate(self.dsn, **context, **(options | {"expected_settlement_revision": 2}))
        from src.forecast.decisions import draft
        paused = generate(self.dsn, **context, **options, shutdown_users=["丁","甲"])
        self.assertNotEqual(paused["candidate_id"], manual["candidate_id"])
        self.assertEqual(paused["roster_version"], manual["roster_version"])
        day_plan = draft(self.dsn, paused["candidate_id"])
        self.assertEqual(day_plan["missing_cells"], 0)
        self.assertEqual({u["user_code"] for u in day_plan["users"] if u.get("shutdown")}, {"甲", "丁"})
        self.assertTrue(all(v == "0" for u in day_plan["users"] if u.get("shutdown") for v in u["final"]))
        self.assertEqual(generate(self.dsn, **context, **options, shutdown_users=["甲","丁"])["candidate_id"], paused["candidate_id"])
        choices = dict(shutdown_users=["甲"], shutdown_decision_id="本次判断")
        first_plan = generate(self.dsn, **context, **options, **choices)
        from src.forecast.decisions import set_shutdown
        set_shutdown(self.dsn, first_plan["candidate_id"], expected_revision=0, request_id="restore",
                     actor="值班员", user_codes=["甲"], stopped=False)
        self.assertEqual(generate(self.dsn, **context, **options, **choices)["candidate_id"], first_plan["candidate_id"])
        next_plan = generate(self.dsn, **context, **options, **(choices | {"shutdown_decision_id": "再次判断"}))
        self.assertNotEqual(next_plan["candidate_id"], first_plan["candidate_id"])
        self.assertEqual({u["user_code"] for u in draft(self.dsn, next_plan["candidate_id"])["users"] if u.get("shutdown")}, {"甲"})
        with self.assertRaisesRegex(ValueError, "名单"):
            generate(self.dsn, **context, **options, shutdown_users=["乙"])
        self.load("补到变更", "13:00", [relation("戊")], base="基准")
        with self.assertRaisesRegex(ForecastInputsChanged, "交付日名单"):
            generate(self.dsn, **context, **options)
        self.assertEqual(read(self.dsn, manual["candidate_id"])["roster_reconciliation"], preview)

class TestLateRosterCorrection(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = cls.enterClassContext(temporary_database("late_roster"))

    def setUp(self):
        self.portfolio = self._testMethodName
        self.day = date(2026, 11, 27)

    def load(self, batch, clock, rows, *, market="guangdong", base=None, baseline_date="2026-11-01"):
        data = {"market": market, "portfolio": self.portfolio, "batch_id": batch,
                "kind": "change" if base else "baseline", "known_at": instant(clock).isoformat(),
                "evidence": "构造的关系清册", "known_at_evidence": "构造的收件回执", "records": rows}
        data.update({"baseline_id": base} if base else {"baseline_date": baseline_date})
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "roster.json"
            path.write_text(json.dumps(data, ensure_ascii=False))
            return import_roster(self.dsn, path)

    def test_late_roster_excludes_expired_and_keeps_new_members(self):
        # Two settled Fridays. 甲 stays; 乙 leaves before the delivery day; 丙 starts on it.
        with psycopg.connect(self.dsn) as conn:
            schema = Path(__file__).resolve().parents[1] / "src/markets/guangdong/schema.sql"
            conn.execute(schema.read_text())
            conn.execute("""INSERT INTO archive_snapshots
                (snapshot_id, ingested_at, date_from, date_to, summary)
                VALUES ('构造结算-修正','2026-11-26T07:00+08:00','2026-11-13','2026-11-20','{}')""")
            conn.execute("INSERT INTO settlement_batches VALUES ('构造结算-修正',101)")
            conn.execute("""INSERT INTO semantics_confirmations
                (confirmation_id, imported_at, unit, measure_type, interval_semantics, status, version)
                VALUES ('构造口径','2026-11-26T07:00+08:00','MWh','ENERGY','HOUR_STARTING','APPLIED','v1')""")
            for user, value in (("甲", 3), ("乙", 9)):
                for day in ("2026-11-13", "2026-11-20"):
                    conn.execute("INSERT INTO settlement_day_versions VALUES (%s,%s,101,NULL,'VALID',NULL,'{}')",
                                 (user, day))
                    conn.execute("INSERT INTO settlement_curve_versions VALUES (%s,%s,101,NULL,%s)",
                                 (user, day, [value] * 24))

        self.load("基准", "07:00", [relation("甲"), relation("乙")])
        self.load("12月名单", "13:10", [relation("乙", end="2026-11-27", version=2),
                                         relation("丙", start="2026-11-27")], base="基准")
        cutoff = instant("10:00")
        # At the original cutoff only the baseline is known.
        original = generate(self.dsn, market="guangdong", portfolio=self.portfolio,
                            delivery_date=self.day, cutoff=cutoff, scope="roster",
                            reference_dates=[date(2026, 11, 13)])
        self.assertCountEqual([u["user_code"] for u in original["users"]], ["甲", "乙"])

        with psycopg.connect(self.dsn) as conn:
            from src.portfolio.rosters import resolve_latest
            later = resolve_latest(conn, "guangdong", self.portfolio, self.day)
        self.assertCountEqual(later["members"], ["甲", "丙"])
        corrected = generate(self.dsn, market="guangdong", portfolio=self.portfolio,
                             delivery_date=self.day, cutoff=cutoff, scope="roster",
                             reference_dates=[date(2026, 11, 13)], roster_version=later["roster_version"],
                             correction_of=original["candidate_id"])
        self.assertCountEqual([u["user_code"] for u in corrected["users"]], ["甲", "丙"])
        self.assertEqual(corrected["coverage"], {"members": 2, "covered": 1, "missing": 1})
        self.assertIsNone(corrected["total_mwh"])
        self.assertEqual(corrected["roster_version"], later["roster_version"])
        self.assertTrue(corrected["roster_evidence"]["retrospective"])
        self.assertEqual(corrected["correction_of"], original["candidate_id"])
        self.assertEqual(next(u for u in corrected["users"] if u["user_code"] == "丙")["values"], [None] * 24)

        zeroed = generate(self.dsn, market="guangdong", portfolio=self.portfolio,
                          delivery_date=self.day, cutoff=cutoff, scope="roster",
                          reference_dates=[date(2026, 11, 13)], roster_version=later["roster_version"],
                          zeroed_users=["丙"], zero_basis="12月无到件记录，按零处理")
        self.assertEqual(zeroed["coverage"], {"members": 2, "covered": 2, "missing": 0})
        self.assertEqual(zeroed["total_mwh"], "72")
        bing = next(u for u in zeroed["users"] if u["user_code"] == "丙")
        self.assertEqual(bing["values"], ["0"] * 24)
        self.assertIsNone(bing["gap"])
        self.assertTrue(bing["zeroed"])
        self.assertEqual(zeroed["params"]["zeroed_users"], ["丙"])
        self.assertIn("丙", zeroed["reference_weather"]["zeroed_users"])
        candidate_id = zeroed["candidate_id"]
        # A late frozen roster can be used without an explicit correction_of.
        # It must not hide the original from the pre-delivery comparison.
        from src.modeling.selection_replay import _archive
        with psycopg.connect(self.dsn, row_factory=psycopg.rows.dict_row) as conn:
            for candidate, clock in ((original, "10:01"), (corrected, "13:11"), (zeroed, "13:12")):
                conn.execute("UPDATE forecast.candidates SET generated_at=%s WHERE candidate_id=%s",
                             (instant(clock), candidate["candidate_id"]))
            archive = _archive(conn, "guangdong", self.portfolio, self.day, self.day)
            self.assertEqual(archive[self.day]["candidate_id"], original["candidate_id"])
            conn.rollback()
        self.assertEqual(decisions.draft(self.dsn, candidate_id)["reference_weather"], zeroed["reference_weather"])
        for revision, stopped in enumerate((True, False)):
            draft = decisions.set_shutdown(self.dsn, candidate_id, expected_revision=revision,
                                           request_id=str(revision), actor="测试", user_codes=["甲"], stopped=stopped)
            weather = draft["reference_weather"]
            self.assertEqual(weather["zeroed_users"], ["丙"])
            self.assertCountEqual(weather["shutdown_users"], ["甲", "丙"] if stopped else ["丙"])
            self.assertEqual(decisions.draft(self.dsn, candidate_id)["reference_weather"], weather)
        with self.assertRaisesRegex(ValueError, "按零户"):
            generate(self.dsn, market="guangdong", portfolio=self.portfolio,
                     delivery_date=self.day, cutoff=cutoff, scope="roster",
                     reference_dates=[date(2026, 11, 13)], roster_version=later["roster_version"],
                     zeroed_users=["乙"], zero_basis="构造")

        from src.forecast.reference_days import available_dates
        calendar = available_dates(self.dsn, market="guangdong", portfolio=self.portfolio, scope="roster",
                                   delivery_date=self.day, cutoff=cutoff,
                                   roster_version=later["roster_version"])
        self.assertEqual(calendar["days"][0]["covered_users"], 1)


if __name__ == "__main__":
    unittest.main()
