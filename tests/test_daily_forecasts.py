"""Exercise report math and CSV rendering with synthetic, immutable inputs."""

import csv
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from src import daily_forecasts as daily
from src.forecast import algorithm_reports, candidates, daily_reports, decisions, periods
from src.forecast import report_csv, report_notes, review
from src.markets import interval_bounds
from src.markets.hainan import store as hainan
from src.modeling import persistence_forward
from src.modeling.forward_archive import Scope
from src.versions import fingerprint


DAY = date(2026, 12, 16)
CUTOFF = datetime.fromisoformat("2026-12-15T10:00:00+08:00")
SCOPE = {"market": "hainan", "portfolio": "测试盘"}
HEADER = {**SCOPE, "scope": "roster", "unit": "MWh", "cutoff": "2026-12-15T02:00:00+00:00",
          "method": candidates.SIMILAR_METHOD, "settlement_revision": 1}


def candidate():
    return {
        **HEADER, "delivery_date": DAY.isoformat(), "roster_version": "R1", "input": {},
        "candidate_id": "FC_1", "purpose": "day_ahead", "generated_at": "2026-12-15T02:07:00Z",
        "hours": [interval_bounds(DAY, h) for h in range(24)],
        "users": [{"user_code": code, "values": [value] * 24, "meter_scope": "user",
                   "reference_dates": [], "gap": None} for code, value in (("A", "2"), ("B", "0"))],
    }


class DailyForecastTests(TestCase):
    def setUp(self):
        self.model = candidate()
        self.enterContext(patch.object(candidates, "read", return_value=self.model))
        self.enterContext(patch.object(daily_reports, "build_report_context", return_value={}))
        self.enterContext(patch.object(report_csv, "write_report_context"))
        self.notes = self.enterContext(patch.object(report_notes, "read", return_value={"note": None}))

    def test_day_ahead_validates_identity_and_instant_and_never_adopts(self):
        args = dict(**SCOPE, candidate_id="FC_1", delivery_date=DAY, cutoff=CUTOFF)
        with patch.object(decisions, "confirm") as confirm:
            for change in ({"market": "guangdong"}, {"portfolio": "其他盘"}, {"delivery_date": date(2026, 12, 17)},
                           {"cutoff": CUTOFF.replace(tzinfo=None)}, {"cutoff": CUTOFF.replace(minute=1)},
                           {"candidate_id": None}, {"adoption_id": "AD_1"}):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    daily.day_ahead("dsn", **{**args, **change})
            self.model["users"][0]["values"][0] = None
            frozen = daily.day_ahead("dsn", **args)
            report, text = daily.forecast_report("dsn", frozen)
            confirm.assert_not_called()
        self.assertIsNone(report["note"])
        self.assertIsNone(report["summary"]["model_mwh"])
        data = list(csv.reader(StringIO(text)))
        self.assertIn("系统草稿", data[1][1])
        row = next(row for row in data if row and row[0] == frozen["hours"][0]["interval_start"])
        self.assertEqual(row[2:], ["2", "1", "1", "", "0.000", ""])

    def test_forecast_csv_identifies_frozen_ledger_batches_and_rejects_malformed_source(self):
        batches = {"2026-12-12": 17, "2026-12-11": 18}
        self.model["reference_source"] = {"origin": {"user_hourly_batches": batches}}
        _, text = daily.forecast_report("dsn", self.model)
        rows = list(csv.reader(StringIO(text)))
        self.assertEqual(rows[-3], ["预测输入台账", "实绩日期", "批次", "用途"])
        self.assertEqual([r[1:3] for r in rows[-2:]], [["2026-12-11", "18"], ["2026-12-12", "17"]])
        self.assertIn("不替代结算原件", rows[-1][3])
        for source in ({"=危险公式": 17}, {"2026-12-11": "=危险公式"}, {"2026-12-11": True}):
            with patch.dict(batches, source, clear=True), self.assertRaisesRegex(ValueError, "台账"):
                daily.forecast_report("dsn", self.model)

    def test_legacy_comparison_reproduces_only_old_display_and_preserves_pinned_input(self):
        pins = {"2026-12-12": 17}
        self.model["reference_source"] = {"origin": {"user_hourly_batches": pins, "other": "fixed"}}
        report, current = daily.forecast_report("dsn", self.model)
        with patch.object(daily_reports, "build_report_context", return_value={"covered_users": 0}) as context:
            legacy, text = daily.legacy_comparison("dsn", self.model, report)
        view = context.call_args.args[1]
        self.assertEqual(view["reference_source"]["origin"], {"other": "fixed"})
        self.assertEqual(self.model["reference_source"]["origin"]["user_hourly_batches"], pins)
        self.assertEqual(legacy["report_context"], {"covered_users": 0})
        self.assertEqual(report["report_context"], {})
        self.assertEqual(current, text)  # The comparison writer is mocked out, everything else must match.
        self.assertIn("平台逐户台账,2026-12-12,17", text)

    def test_temperature_note_separates_display_weights_and_uses_only_frozen_delivery_blocks(self):
        point = dict(date=DAY.isoformat(), available_at=CUTOFF.isoformat(), blocks=[0, 4, 8, 12])
        second = dict(point, blocks=[8, 12, 16, 20])
        earlier = dict(point, date="2026-12-15", blocks=[100]*4)
        self.model["reference_source"] = dict(city_weights={"X": 0.25, "Y": 0.75},
                                              weather={"X": [earlier, point], "Y": [second]})
        report = dict(note="原说明", report_context={"weather_weight_basis": "equal_city_average"})
        note = daily._candidate_note(self.model, report)
        self.assertIn("天气对照为地市等权平均", note)
        self.assertIn("00–06 时 6.000℃、06–12 时 10.000℃、12–18 时 14.000℃、18–24 时 18.000℃", note)
        self.assertEqual(report["note"], "原说明")
        for change in ({"blocks": [100]*3}, {"available_at": "2026-12-15T02:00:01Z"},
                       {"date": "2026-12-14"}, {"blocks": [None]*4}):
            with self.subTest(change=change), patch.dict(second, change):
                self.assertIn("未列分段加权气温", daily._candidate_note(self.model, report))
        report["report_context"]["weather_weight_basis"] = "other"
        self.assertEqual(daily._candidate_note(self.model, report), "原说明")

    def test_period_day_exposes_only_its_own_frozen_batches_without_modifying_calendar(self):
        header = dict(HEADER, horizon="multi_day")
        item = dict(date=DAY.isoformat(), subtotal_hours=["2"] * 24, total_mwh="48")
        model = {**self.model, "reference_window_dates": []}
        with (patch.object(periods, "read_connection") as connect,
              patch.object(periods, "table_exists", return_value=True)):
            cursor = connect.return_value.__enter__.return_value.execute.return_value
            cursor.fetchone.return_value = (header, item, model, None, None)
            self.assertNotIn("user_hourly_batches", periods.day_detail("dsn", "PF_1", DAY))
            batches = {"2026-12-11": 18}
            model["reference_source"] = {"origin": {"user_hourly_batches": batches}}
            detail = periods.day_detail("dsn", "PF_1", DAY)
            self.assertEqual(detail["user_hourly_batches"], batches)
            self.assertNotIn("user_hourly_batches", item)
            self.assertEqual(detail["hours"][0]["total_mwh"], "2")

    def test_multi_day_keeps_each_roster_and_rejects_missing_or_mixed_dates(self):
        end = DAY + timedelta(days=1)
        days = [{"date": d.isoformat(), "roster_version": f"R{i}"} for i, d in enumerate((DAY, end))]
        period = dict(HEADER, horizon="multi_day", period_id="PF_1", start_date=DAY.isoformat(),
                      end_date=end.isoformat(), days=days)
        details = [dict(row, period_id="PF_1", settlement_revision=1, users=[{"user_code": code}])
                   for row, code in zip(days, ("A", "B"), strict=True)]
        args = dict(**SCOPE, period_id="PF_1", start_date=DAY, end_date=end, cutoff=CUTOFF)
        with patch.object(periods, "read", return_value=period), patch.object(periods, "day_detail") as one:
            one.side_effect = details
            self.assertEqual(daily.multi_day("dsn", **args)["days"], details)
            one.side_effect = [details[0], details[0]]
            with self.assertRaisesRegex(ValueError, "明细"):
                daily.multi_day("dsn", **args)
            days.pop()
            with self.assertRaisesRegex(ValueError, "交付区间"):
                daily.multi_day("dsn", **args)

    def test_both_review_sources_reject_replay_and_cutoffs_at_or_after_local_midnight(self):
        args = dict(**SCOPE, delivery_date=DAY)
        self._trial()
        with (patch.object(daily_reports, "candidate_review_report") as preview,
              patch.object(daily_reports, "review_report") as adopted):
            for version, snapshot in (({"candidate_id": "FC_1"}, self.model),
                                      ({"adoption_id": "TR_1"}, decisions.read_adoption.return_value)):
                for change in ({"purpose": "historical_replay"}, {"cutoff": "2026-12-15T16:00:00Z"},
                               {"cutoff": "2026-12-16T00:00:01+08:00"}, {"cutoff": "2026-12-15T10:00:00"}):
                    with self.subTest(version=version, change=change), patch.dict(snapshot, change):
                        with self.assertRaisesRegex(ValueError, "历史回放|截止"):
                            daily.review_report("dsn", **args, **version, revision=2)
                        with self.assertRaisesRegex(ValueError, "历史回放|截止"):
                            daily.day_ahead("dsn", **args, **version, cutoff=datetime.fromisoformat(snapshot["cutoff"]))
                before = "2026-12-15T15:59:59Z"
                with patch.dict(snapshot, cutoff=before):
                    self.assertIs(daily.day_ahead("dsn", **args, **version, cutoff=datetime.fromisoformat(before)),
                                  snapshot)
            preview.assert_not_called()
            adopted.assert_not_called()

    def _actuals(self, *, missing=False):
        store = self.enterContext(patch.object(daily_reports, "market_store"))
        store.return_value.report_revision.return_value = 2
        source = dict(snapshot_id="S2", meter_scope="user", available_at="2026-12-18T02:00:00Z",
                      availability_basis="test", semantics_version="1", interval_semantics="HOUR_STARTING",
                      source_timezone_status="INFERRED", display_timezone="Asia/Shanghai")
        actuals = {code: [Decimal("1")] * 24 for code in ("A", "B")}
        if missing:
            actuals["B"] = [None] * 24
        rows = [dict(user_code=k, record_status="VALID", amounts=v) for k, v in actuals.items() if None not in v]
        self.enterContext(patch.object(review, "_settlement_for_forecast", return_value=(source, actuals, [], rows)))
        return rows

    def test_candidate_missing_hour_is_not_scored_against_the_entire_portfolio(self):
        rows = self._actuals()
        self.model["users"][1]["values"][0] = None
        report, text = daily.review_report("dsn", **SCOPE, candidate_id="FC_1", delivery_date=DAY, revision=2)
        self.assertEqual(report["actual_scope"], "portfolio")
        self.assertEqual(report["accuracy"]["eligible_hours"], 23)
        self.assertEqual(report["comparison"]["covered_users"], 1)
        self.assertEqual(report["curve"]["forecast"][0], "2")
        self.assertIsNone(report["curve"]["total_forecast_mwh"])
        self.assertIsNone(report["curve"]["error"][0])
        self.assertIsNone(report["summary"]["total_error_mwh"])
        self.assertIn("预测覆盖说明", text)
        errors = next(r for r in csv.reader(StringIO(text)) if r and r[0] == "偏差（预测减实绩）")
        self.assertEqual((errors[1], errors[2], errors[-1]), ("", "0.000", ""))
        self.assertEqual(review._file_comparison(self.model, rows, "file")["curve"]["error"][0], "0")

    def _trial(self):
        adopted = dict(self.model, adoption_id="TR_1", mode="trial", revision=3, adjustments=[],
                       actor="测试", confirmed_at="2026-12-15T03:00:00Z", total_mwh="72")
        adopted["users"] = [dict(row, final=row["values"]) for row in self.model["users"]]
        adopted["hours"] = [dict(h, adopted_mwh="3", group_delta_mwh="1") for h in self.model["hours"]]
        self.enterContext(patch.object(decisions, "read_adoption", return_value=adopted))

    def test_confirmed_trial_stays_trial_and_uses_the_confirmed_amounts(self):
        self._actuals()
        self._trial()
        self.notes.return_value = {"note": "人工已核对"}
        args = dict(**SCOPE, delivery_date=DAY, adoption_id="TR_1")
        for revision in (None, True, 0, 3):
            with self.subTest(revision=revision), self.assertRaises(ValueError):
                daily.review_report("dsn", **args, revision=revision)
        report, text = daily.review_report("dsn", **args, revision=2)
        self.assertEqual((report["mode"], report["adjustment_revision"]), ("trial", 3))
        self.assertEqual(report["curve"]["total_error_mwh"], "24")
        self.assertIn("历史试算", text)
        self.assertNotIn("正式采用", text)
        self.assertIn("人工已核对", text)
        self.assertIn("本日报未列交付日格点实况", text)
        self.assertNotIn("系统草稿", text)

    def test_trial_with_missing_actuals_only_has_provisional_errors(self):
        self._actuals(missing=True)
        self._trial()
        report, text = daily.review_report("dsn", **SCOPE, delivery_date=DAY, revision=2, adoption_id="TR_1")
        self.assertEqual(report["status"], "partial")
        self.assertIsNone(report["curve"]["total_error_mwh"])
        rows = {r[0]: r[1:] for r in csv.reader(StringIO(text)) if r}
        self.assertEqual(rows["偏差（预测减实绩）"][:24], [""] * 24)
        self.assertEqual(rows["暂计偏差（预测减已到实绩小计）"][-1], "48.000")

    def test_missing_meter_daily_total_keeps_valid_hours_without_publishing_daily_error(self):
        raw = self._actuals()
        raw[0]["daily_amount"] = None
        raw[1]["daily_amount"] = Decimal(24)
        hainan._normalize_days(raw)
        self.assertEqual(raw[0]["record_status"], "PARTIAL")
        self._trial()
        for version, provisional in (({"candidate_id": "FC_1"}, "0.000"), ({"adoption_id": "TR_1"}, "24.000")):
            with self.subTest(version=version):
                report, text = daily.review_report("dsn", **SCOPE, **version, delivery_date=DAY, revision=2)
                self.assertEqual(report["status"], "partial")
                self.assertEqual(report["accuracy"]["eligible_hours"], 24)
                for key in ("actual_mwh", "total_error_mwh", "total_error_rate_pct"):
                    self.assertIsNone(report["summary"][key])
                rows = {r[0]: r[1:] for r in csv.reader(StringIO(text)) if r}
                self.assertEqual(rows["结算实绩"][-1], "")
                self.assertEqual(rows["偏差（预测减实绩）"][-1], "")
                self.assertEqual(rows["暂计偏差（预测减已到实绩小计）"][-1], provisional)

    def test_trial_receipt_cannot_be_relabeled_official(self):
        args = dict(**SCOPE, delivery_date=DAY, cutoff=CUTOFF)
        for identifier, mode in (("TR_1", "official"), ("AD_1", "trial")):
            frozen = dict(self.model, adoption_id=identifier, mode=mode)
            with patch.object(decisions, "read_adoption", return_value=frozen):
                with self.subTest(identifier=identifier), self.assertRaisesRegex(ValueError, "采用模式"):
                    daily.day_ahead("dsn", **args, adoption_id=identifier)
        official = dict(self.model, adoption_id="AD_1", mode="official")
        with patch.object(decisions, "read_adoption", return_value=official):
            self.assertEqual(daily.day_ahead("dsn", **args, adoption_id="AD_1"), official)

    def test_explicit_scored_cohort_differs_from_frozen_forecast_no_silent_replacement(self):
        hours = [dict(hour=h, predicted_mwh="2", actual_mwh="1", error_mwh="1") for h in range(24)]
        origin = dict(day=DAY.isoformat(), cutoff=CUTOFF.isoformat(), input_revision=1, roster_version="R1")
        frozen_at = self.model["generated_at"]
        identifier = "AF_hainan_" + fingerprint([SCOPE["portfolio"], origin, "daily", frozen_at, "workbench", ["3"]*24])
        curves = {"A": ["2"]*24, "B": ["1"]*24}
        batch = dict(SCOPE, origin=origin, kind="daily", frozen_at=frozen_at, members=2, missing={},
                     methods={"workbench": "v1"}, curves={"similar": curves, "workbench": curves},
                     source={"available_at": "2026-12-14T00:00:00Z", "meter_scope": "user"})
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(daily, "ROOT", root))
        clock = self.enterContext(patch.object(daily, "datetime", wraps=datetime))
        clock.now.return_value = CUTOFF + timedelta(days=3)
        path = Scope(**SCOPE).batch(root / ".local/forecast-validation", DAY, "daily-1") / "forecast.json.gz"
        persistence_forward.save(path, batch)
        row = dict(day=DAY.isoformat(), cutoff=CUTOFF.isoformat(), frozen_at=self.model["generated_at"],
                   kind="daily", primary=True, status="incomplete", input_revision=1, revision=2,
                   reference_dates=[], manual_dates=[], pool_dates=[], methods={"workbench": "v1"},
                   algorithm_ids={"workbench": identifier}, through="2026-12-12", zeroed=0,
                   common=2, covered=1, roster=2, coverage={"workbench": 2},
                   hourly={"workbench": ["3"] * 24}, totals={"workbench": "72"},
                   scores={"workbench": {"hours": hours, "wape": "100"}})
        archive = dict(SCOPE, names={"workbench": "分时多日加权"})
        self.enterContext(patch.object(algorithm_reports, "_lookup", return_value=(archive, row, "workbench")))
        weather = dict(target=None, observed=None, references=[], retrospective_weight_at=None)
        self.enterContext(patch.object(algorithm_reports, "report_weather_days", return_value=weather))
        arrival = dict(SCOPE, delivery_date=DAY.isoformat(), settlement_revision=2, source="settlement", unit="MWh",
                       meter_scope="user", roster_version="R1", cutoff=CUTOFF.isoformat(),
                       users=[dict(user_code="A", status="complete", values=["1"]*24),
                              dict(user_code="B", status="absent", values=[None]*24)])
        args = dict(**SCOPE, delivery_date=DAY, revision=2, algorithm_id=identifier, arrival=arrival)
        report, text = daily.algorithm_review("dsn", **args)
        self.assertEqual(report["report_status"], "algorithm_preview")
        self.assertEqual((report["common"], report["settled"]["users"]), (2, 1))
        self.assertIn("同户试算（覆盖未齐）", text)
        self.assertIn("全天,72.000,48.000,24.000,24.000", text)
        self.assertIn("全天,1,1,0,0.000,1,24.000,48.000,24.000,24.000", text)
        self.assertIn("全天,A,高估,48.000,24.000,24.000", text)
        self.assertEqual(len(report["error_attribution"]), 24)
        for bad in ({"primary": False}, {"user_hourly_batch": 1}, {"covered": 2}, {"revision": 3}):
            with self.subTest(bad=bad), patch.dict(row, bad), self.assertRaises(ValueError):
                daily.algorithm_review("dsn", **args)
        with patch.dict(arrival["users"][0], user_code="C"), self.assertRaisesRegex(ValueError, "名单"):
            daily.algorithm_review("dsn", **args)
        with patch.dict(arrival["users"][0], {"values": ["2"]*24}), self.assertRaisesRegex(ValueError, "加总"):
            daily.algorithm_review("dsn", **args)
        with patch.dict(arrival, source="user_hourly"), self.assertRaisesRegex(ValueError, "结算来源"):
            daily.algorithm_review("dsn", **args)
        path.unlink()
        with self.assertRaisesRegex(ValueError, "逐户留样"):
            daily.algorithm_review("dsn", **args)

    def test_contributors_rank_each_direction_and_recompute_daily_net_before_ranking(self):
        # A's two opposite hourly errors cancel. Four tied users compete for three daily positions.
        curves = {k: ["0", "1"] + ["1"]*22 for k in "ABCDE"}
        curves["A"][1] = "2"
        curves["=F"] = ["3"] + ["1"]*23
        batch = {"curves": {"similar": curves, "workbench": curves}, "missing": {},
                 "source": {"meter_scope": "user"}, "origin": {"roster_version": "R"}}
        points = [dict(hour=i, predicted_mwh="3" if i == 0 else "7" if i == 1 else "6", actual_mwh="6",
                       error_mwh="-3" if i == 0 else "1" if i == 1 else "0") for i in range(24)]
        common = dict(SCOPE, delivery_date=DAY.isoformat(), settlement_revision=2,
                      unit="MWh", cutoff=CUTOFF.isoformat())
        report = dict(common, method="workbench", settled=dict(users=6, hours=points, total_error_mwh="-2",
                                                              total_forecast_mwh="142", total_actual_mwh="144"))
        arrival = dict(common, source="settlement", roster_version="R", meter_scope="user",
                       users=[dict(user_code=k, status="complete", values=["1"]*24) for k in curves])
        with patch.object(daily, "_algorithm_batch", return_value=(batch, set(curves))):
            hourly, total = daily._algorithm_attribution(report, arrival)
        self.assertEqual([c["user_code"] for c in hourly[0]["contributors"]], ["A", "B", "C", "=F"])
        self.assertEqual([c["user_code"] for c in total["contributors"]], ["B", "C", "D", "=F"])
        self.assertEqual((total["under_mwh"], total["over_mwh"], total["equal_users"]), ("-4", "2", 1))
        text = daily._algorithm_contributions(dict(report, error_attribution=hourly, daily_attribution=total))
        self.assertIn("全天,'=F,高估,26.000,24.000,2.000", text)
