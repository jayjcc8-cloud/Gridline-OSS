"""First Hainan January delivery and scored review with a smaller contract portfolio."""

from contextlib import redirect_stdout
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from io import StringIO
import json
from unittest.mock import patch

from openpyxl import Workbook
import psycopg
from psycopg.conninfo import conninfo_to_dict

from src import daily, daily_archive, daily_forecasts, daily_readiness, daily_receipt, daily_verify
from src.forecast import algorithm_reports, candidates, comparison, decisions, periods, schedule
from src.local_db import read_snapshot
from src.markets import LOCAL
from src.markets.hainan import january, profile_roster, store, sync, workbook
from src.migrations import ensure
from src.modeling import forward_scores, forward_validation, pattern_inputs, similar_base
from src.modeling.forward_archive import Scope
from src.portfolio import rosters
from tests.daily_fixture import DailyArchiveFixture
from tests.test_hainan_january import entry


DAY = timedelta(days=1)
FIRST = date(2027, 1, 1)
DECEMBER = [f"H{i:03}" for i in range(395)]
COLD = [f"C{i:02}" for i in range(14)]
GAPS = ["N1", "N2"]
JANUARY = DECEMBER[:107] + COLD + GAPS


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2027, 1, 2, 11, tzinfo=LOCAL).astimezone(tz)


def weather(market, members, day, cutoff, calendar, *args, **kwargs):
    return ({"HN_460100": dict.fromkeys(calendar, [24] * 4)},
            {"HN_460100": {day: dict(date=str(day), available_at=cutoff.isoformat(), blocks=[24] * 4)}})


class HainanRollover(DailyArchiveFixture):
    def setUp(self):
        super().setUp()
        database = conninfo_to_dict(self.dsn)["dbname"]
        self.assertRegex(database, r"^test_hn_sync_[0-9a-f]{32}$")
        connect = psycopg.connect

        def isolated(dsn, **kwargs):
            self.assertEqual(conninfo_to_dict(dsn).get("dbname"), database)
            self.assertNotIn("dbname", kwargs)
            return connect(dsn, **kwargs)

        self.enterContext(patch.object(psycopg, "connect", isolated))
        self.enterContext(patch.object(daily_readiness, "connection", return_value=self.dsn))
        # Our fixtures set imported_at = available_at. Use the same receipt clock as the
        # scheduled run instead of the PostgreSQL machine's CURRENT_TIMESTAMP.
        self.enterContext(patch.object(store, "_arrived_revision",
                          lambda conn, rev: store.imported_source(conn, Clock.now(LOCAL), rev)["revision"]))
        self.portfolio = profile_roster.PORTFOLIO
        self.settings = dict(version=schedule.VERSION, cutoff="09:00", portfolios={"hainan": [self.portfolio]})
        self.enterContext(patch.object(schedule, "load_settings", return_value=self.settings))
        self.enterContext(patch.object(algorithm_reports, "ROOT", self.workspace))
        self.enterContext(patch.object(january, "REFERENCE", self.workspace / "monthly.json.gz"))
        for module in (daily, daily_archive, daily_forecasts, candidates, periods, similar_base):
            self.enterContext(patch.object(module, "datetime", Clock))
        self.enterContext(patch.object(pattern_inputs, "weather_window", weather))
        profile = dict(temperature=[24] * 24)
        self.enterContext(patch.object(similar_base.similar_factor_weather, "as_of",
                                       lambda market, win, weights: (profile, dict.fromkeys(win.calendar, profile))))
        known = "2026-12-28T08:00:00+08:00"
        users = {u: entry(u, "holiday") for u in DECEMBER[:19]}
        users[DECEMBER[19]] = entry(DECEMBER[19], "separate")
        users.update({u: entry(u, "monthly") for u in COLD})
        forward_scores.save(january.REFERENCE, dict(version=january.RELEASE, known_at=known, users=users,
                            source_cutoff="2026-12-27T08:00:00+08:00", source_sha256="a" * 64))
        with psycopg.connect(self.dsn) as conn:
            ensure(conn, "upstream_data.sync_batches")
            for batch, start, end, codes in (("DEC", "2026-12-01", "2027-01-01", DECEMBER),
                                             (profile_roster.CONTRACT_BASE, "2027-01-01", "2028-01-01", JANUARY)):
                records = [dict(user_code=u, relation_id=u, scope=store.METER_SCOPE, version=1, source_row=u,
                                valid_from=start, valid_to=end, profile=dict(source_names=["name-" + u],
                                                                           city_id="HN_460100", city="海口"))
                           for u in codes]
                data = json.dumps(dict(market="hainan", portfolio=self.portfolio, kind="baseline",
                                       batch_id=batch, baseline_date=start, known_at=known, evidence="测试",
                                       known_at_evidence="测试", records=records)).encode()
                rosters.save_batch(conn, rosters._document(data), data)
            conn.execute("UPDATE portfolio.roster_batches SET imported_at=known_at")

    def settle(self, days, codes, received, *, missing_hour=None):
        for day in days:
            book = Workbook(write_only=True)
            sheet = book.create_sheet("电力用户日分时电量")
            sheet.append(["结算日期", *workbook.ID_FIELDS, "确认状态", "结算批次号", "确认时间",
                          "日电量", *workbook.HOURS])
            for u in codes:
                value = 1 if day < FIRST else {DECEMBER[0]: 0, DECEMBER[-1]: 999}.get(u, 100 if u in GAPS else 2)
                hours = [value] * 24
                if u == missing_hour:
                    hours[-1] = None
                sheet.append([str(day), u, "name-" + u, "账户" + u, "计量点" + u, "表",
                              "未确认", "批次", None, value * 24, *hours])
            book.save(self.root / "daily-exports" / f"{day}.xlsx")
            book.close()
        with patch.object(sync, "datetime") as clock:
            clock.now.return_value = datetime.combine(received, time(8), LOCAL)
            sync.sync(self.root, self.dsn)
        with psycopg.connect(self.dsn) as conn:
            conn.execute("UPDATE hn_settlement.archive_files SET imported_at=available_at")

    def candidate(self, day):
        now = datetime.combine(day - DAY, time(9, 1), LOCAL)
        result = schedule.run_due(self.dsn, self.settings, now=now)
        self.assertEqual(result["status"], "completed", result)
        candidate_id = result["results"][0]["candidate_id"]
        # The database defaults to its real wall time, outside the simulated schedule.
        with psycopg.connect(self.dsn) as conn:
            conn.execute("UPDATE forecast.candidates SET generated_at=%s WHERE candidate_id=%s", (now, candidate_id))
            conn.execute("UPDATE forecast.generations SET created_at=%s WHERE candidate_id=%s", (now, candidate_id))
        return candidate_id

    def inspect(self, action, start, end, candidate=None):
        receipt = daily_readiness.inspect_day(
            action, market="hainan", portfolio=self.portfolio, delivery_date=start, period_end=end,
            review_candidate=candidate, now=Clock.now(LOCAL))
        daily_receipt.validate(receipt, action, "hainan", self.portfolio, start, end, review_candidate=candidate)
        self.assertEqual(receipt["status"], "ready" if action == "plan" else "gaps", receipt)
        self.assertEqual((receipt["adoption"], receipt["delivery"]), ("unverified", "unverified"))
        self.assertEqual(receipt["review_candidate_id"], candidate)
        return receipt

    def package(self, start, end, candidate=None):
        args = ("--review-candidate", candidate) if candidate else ()
        folder, result = self.deliver(str(start), str(end), *args)
        self.assertEqual((result["status"], result["errors"]), ("gaps", []), result)
        self.assertEqual(result["checks"].keys(), daily.PRODUCTS.keys())
        receipt = self.inspect("status", start, end, candidate)  # re-opens and verifies the archive
        self.assertEqual(receipt["archive"], folder.name)
        return folder, result["checks"], receipt

    def freeze(self):
        # Generate before any January actuals arrive. The first package compares a December
        # candidate while forecasting the January portfolio from one cutoff across seven days.
        self.settle([date(2026, 12, n) for n in (19, 20, 21, 22, 23, 26, 27)], DECEMBER, FIRST - 3 * DAY)
        previous = self.candidate(FIRST - 2 * DAY)
        self.settle([FIRST - n * DAY for n in (4, 3, 2)], DECEMBER, FIRST - DAY)
        current = self.candidate(FIRST)
        root = self.local / "forecast-validation"
        scope = Scope("hainan", self.portfolio)
        with (patch.object(forward_validation, "_clock", return_value=datetime(2026, 12, 31, 9, 1, tzinfo=LOCAL)),
              patch.object(forward_validation, "local_connection", return_value=self.dsn), redirect_stdout(StringIO())):
            forward_validation.capture(root, self.settings, scope, FIRST)
        return previous, current, scope

    def test_first_day_with_missing_forecasts_and_complete_actuals(self):
        before = datetime(2026, 12, 31, 11, tzinfo=LOCAL)
        with patch.object(Clock, "now", before.astimezone):
            previous, current, scope = self.freeze()
            candidate = candidates.read(self.dsn, current)
            self.assertEqual(candidate["coverage"], dict(members=123, covered=121, missing=2))
            self.assertEqual(candidate["similar_days"]["january_reference"]["counts"],
                             dict(holiday=19, separate=1, monthly=14))
            self.assertEqual({r["user_code"] for r in candidate["users"]}, set(JANUARY))
            self.assertEqual([r["user_code"] for r in candidate["users"] if r["values"] == [None] * 24], GAPS)
            self.assertTrue(all(h["covered"] == 121 and h["total_mwh"] is None for h in candidate["hours"]))
            self.assertIsNone(candidate["total_mwh"])
            self.assertEqual(Decimal(candidate["observed_mwh"]), 2412)
            self.assertFalse(candidate["adoptable"])
            draft = decisions.draft(self.dsn, current, workflow=True)
            self.assertEqual((draft["mode"], draft["missing_cells"], draft["workflow"]["adoptions"]), ("trial", 48, []))
            self.assertIn("48 个未解释户段", " ".join(decisions.confirmation_issues(draft, before)))
            end = FIRST + 6 * DAY
            self.inspect("plan", FIRST, end, previous)
            folder, checks, receipt = self.package(FIRST, end, previous)
            self.assertEqual(receipt["candidate_id"], current)
            self.assertEqual(checks["arrival.json"]["complete_users"], 395)
            self.assertEqual(checks["day_ahead.json"]["missing_cells"], 48)
            self.assertEqual(checks["forecast.csv"]["model_missing_cells"], 48)
            self.assertEqual(checks["multi_day.json"]["missing_cells"], 336)
            multi = daily_archive.read(folder, "multi_day.json")
            self.assertIsNone(multi["summary"]["total_mwh"])
            self.assertEqual([(d["covered"], d["members"], d["total_mwh"]) for d in multi["days"]],
                             [(121, 123, None)] * 7)
            with (patch.object(comparison, "datetime", Clock),
                  patch.object(comparison, "require_synced", side_effect=AssertionError("冻结版本不重拉资料"))):
                version = comparison.preview(self.dsn, market="hainan", portfolio=self.portfolio, start=FIRST,
                                             end=end, cutoff=schedule.delivery_cutoff(FIRST, self.settings),
                                             method="workbench", period_id=receipt["period_id"])
            self.assertEqual(version["status"], "gaps")
            self.assertEqual(version["summary"]["workbench"], multi["summary"])
            self.assertEqual([d["workbench"]["subtotal_hours"] for d in version["days"]],
                             [d["subtotal_hours"] for d in multi["days"]])
        self.review(current, scope, partial=False)

    def test_partial_settlement_and_model_cover_different_customers(self):
        _, current, scope = self.freeze()
        self.review(current, scope, partial=True)

    def review(self, current, scope, *, partial):
        # One departed customer has 999 MWh/h. The unmodeled entrants have 100 each.
        # When one entrant is absent AND another modeled user lacks hour 23, the two
        # sets of 121 complete curves intersect in just 120 users.
        self.settle([FIRST - DAY], DECEMBER, FIRST)
        codes = JANUARY[:-1] if partial else JANUARY
        self.settle([FIRST], codes + [DECEMBER[-1]], FIRST + DAY, missing_hour=DECEMBER[1] if partial else None)
        root = self.local / "forecast-validation"
        with read_snapshot(self.dsn, "hn_settlement") as conn:
            prior = rosters.resolve(conn, "hainan", self.portfolio, FIRST - DAY,
                                    datetime(2026, 12, 30, 9, tzinfo=LOCAL), persist=False)
            self.assertEqual(set(prior["members"]), set(DECEMBER))
            scores = forward_scores.collect(root, conn, "hainan", self.portfolio, Clock.now(LOCAL), str(FIRST), [])
        scope.report(root).write_text(json.dumps(scores))
        row = scores["rows"][0]
        paired = 120 if partial else 121
        self.assertEqual((row["roster"], row["common"], row["covered"]), (123, 121, paired))
        report, text = daily_forecasts.review_report(
            self.dsn, market="hainan", portfolio=self.portfolio, delivery_date=FIRST,
            revision=row["revision"], candidate_id=current)
        self.assertEqual(report["participants"]["forecast_complete_users"], 121)
        self.assertEqual(report["participants"]["settlement_complete_users"], 121 if partial else 123)
        self.assertIsNone(report["summary"]["forecast_mwh"])
        self.assertIsNone(report["summary"]["total_error_mwh"])
        self.assertEqual(report["summary"]["actual_mwh"], None if partial else "10560")
        self.assertEqual(report["curve"]["error"], [None] * 24)
        self.assertEqual(report["accuracy"]["eligible_hours"], 0)
        self.assertIn("预测覆盖说明", text)
        cohort = report["comparison"]
        self.assertEqual(cohort["covered_users"], paired)
        self.assertEqual(set(cohort["user_codes"]), set(JANUARY[:-2]) - ({DECEMBER[1]} if partial else set()))
        self.assertEqual(cohort["accuracy"]["eligible_hours"], 24)
        self.assertEqual(Decimal(cohort["actual_mwh"]), (paired - 1) * 2 * 24)
        self.assertEqual(Decimal(cohort["error_mwh"]), -3312 if partial else -3348)
        start, end = FIRST + 2 * DAY, FIRST + 3 * DAY
        self.candidate(start)
        for candidate in (current, None):
            plan = self.inspect("plan", start, end, candidate)
            self.assertEqual(plan["issues"], ["settlement_partial"] if partial else [])
            folder, checks, receipt = self.package(start, end, candidate)
            self.assertEqual(receipt["review_date"], str(FIRST))
            self.assertEqual(receipt["review_algorithm_id"], None if candidate else row["algorithm_ids"]["workbench"])
            self.assertEqual(next(p["verification"] for p in receipt["products"] if p["product"] == "review"), "gaps")
            arrival = daily_archive.read(folder, "arrival.json")
            self.assertEqual({u["user_code"] for u in arrival["users"]}, set(JANUARY))
            self.assertEqual(arrival["summary"]["excluded_users"], 1)
            self.assertEqual(arrival["summary"]["zero_users"], 1)
            self.assertEqual(arrival["summary"]["missing_hours"], 25 if partial else 0)
            audit = checks["review.csv"]
            self.assertEqual(audit["model_missing_cells"], 48)
            if candidate:
                self.assertEqual((audit["mode"], audit["evaluable_hours"]), ("candidate", 0))
                self.assertEqual(audit["missing_cells"], 25 if partial else 0)
            else:
                self.assertEqual((audit["mode"], audit["scope"], audit["covered"]),
                                 ("algorithm_preview", "common", paired))
                self.assertEqual(Decimal(audit["error_mwh"]), Decimal(cohort["error_mwh"]))
            if not partial:
                self.check_false_coverage(folder, candidate)

    def check_false_coverage(self, folder, candidate):
        # Reproduce an incorrect export BEFORE publication. The raw verifier cannot rely
        # on the archive hash to detect a wrong statement produced by the generator.
        path = folder / "review.csv"
        original = path.read_bytes()
        old = "预测缺户段仅展示已覆盖小计，缺项时段和全天不计算本盘偏差。" if candidate else "覆盖未齐"
        altered = original.replace(old.encode(), "同户覆盖完整".encode())
        self.assertNotEqual(altered, original)
        try:
            path.write_bytes(altered)
            target = daily_archive.read(folder, "manifest.json")["target"]
            verified = daily_verify.verify(self.dsn, folder, **target)
            self.assertEqual(verified["status"], "failed")
            self.assertIn("覆盖", " ".join(verified["errors"]))
        finally:
            path.write_bytes(original)
