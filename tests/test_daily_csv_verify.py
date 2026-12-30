"""Exercise the independent acceptance boundary, including faults before archiving."""

import csv
from datetime import timedelta
from decimal import Decimal
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from src import daily_actuals, daily_forecasts, daily_tables, daily_verify as audit
from src.forecast import candidates, daily_reports, decisions, report_notes, review
from tests import test_daily_forecasts as forecast
from tests.test_daily_tables import CUTOFF, DAY, HEADER, detail
from tests.test_daily_verify import csv_path


class DailyViewAcceptance(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.ahead = dict(HEADER, **detail(DAY), delivery_date=str(DAY), candidate_id="FC")
        self.ahead["users"][0]["user_code"] = " ＝保留转义"
        second = DAY + timedelta(days=1)
        self.period = dict(HEADER, period_id="P1", days=[detail(DAY), detail(second)],
                           start_date=str(DAY), end_date=str(second))
        self.period["days"][1]["user_hourly_batches"] = {"2026-12-13": 12}
        self.period["days"][1]["users"][1].update(final=["0"] * 24, adjustment={"reason": "@停运"})
        self.target = dict(portfolio=HEADER["portfolio"], delivery_date=str(DAY), cutoff=CUTOFF,
                           review_date=str(DAY), settlement_revision=12, candidate_id="FC", period_id="P1",
                           period_start=str(DAY), period_end=str(second), period_cutoff=CUTOFF,
                           unavailable=["review.csv"])
        self.enterContext(patch.object(audit, "read_snapshot"))
        self.enterContext(patch.object(audit, "_generation"))
        self.enterContext(patch.object(audit, "_prediction", return_value=self.ahead))
        self.enterContext(patch.object(audit, "_forecast_csv", return_value={}))
        self.enterContext(patch.object(audit, "_period", return_value={}))
        self.save("day_ahead", self.ahead)
        self.save("multi_day", self.period)
        (self.root / "forecast.csv").touch()

    def save(self, name, data):
        (self.root / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")

    def actuals(self, arrived=True):
        roster = dict(HEADER, delivery_date=str(DAY), roster_version="R", sources=[], members=["A", "B", "C"],
                      scopes=dict.fromkeys("ABC", "user"), conflicts={})
        context = dict.fromkeys(("availability_basis", "unit_status", "interval_semantics", "interval_status",
                                 "semantics_id", "source_timezone_status", "display_timezone", "availability_status"))
        context.update(meter_scope="user", unit="MWh", trial=True, revision=12, snapshot_id="S",
                       day_type=audit.known_day_type(DAY, CUTOFF), available_at=CUTOFF.isoformat())
        values = {"A": [Decimal(2), Decimal(0)] + [Decimal(1)] * 22, "B": [Decimal(0)] * 24} if arrived else {}
        facts = [dict(user_code=k, amounts=v, record_status="VALID") for k, v in values.items()]
        refs = [(DAY - timedelta(days=n), [Decimal(1)] * 24) for n in (7, 14, 21)]
        arrival, anomalies = daily_actuals._reports(roster, context, CUTOFF, facts, {"A": refs})
        arrival.update(ledger={"status": "no_data"},
                       meter_checks=dict(received_points=0, flagged_points=0, sources=[], exceptions=[]))
        anomalies["recent_dates"] = [str(DAY - timedelta(days=n)) for n in (3, 2, 1)]
        for user in anomalies["users"]:
            user.update(recent_mwh=[None] * 3, recent_zero=None)
        self.save("arrival", arrival)
        self.save("anomalies", anomalies)
        self.enterContext(patch.object(audit.rosters, "resolve", return_value=roster))
        self.enterContext(patch.object(audit.store, "_snapshot", return_value=context))
        self.enterContext(patch.object(audit.store, "official_semantics", return_value=False))
        self.enterContext(patch.object(audit, "_weather"))
        history = {"A": {str(d): v for d, v in refs}, "B": {}, "C": {}}
        self.enterContext(patch.object(audit, "_references", return_value=history))
        records = {DAY: {code: (curve, True) for code, curve in values.items()}}
        self.enterContext(patch.object(audit, "_meters", side_effect=lambda conn, days, *a, **kw:
                                     ({d: records.get(d, {}) for d in days}, [], {})))

    def verify(self):
        return audit.verify("dsn", self.root, **self.target)

    def test_renderer_swaps_hours_before_self_readback_and_preserves_daily_total(self):
        self.actuals()
        original = daily_tables._forecast_users

        def swapped(days):
            for row in original(days):
                if row[0] != "交割日":
                    row[7], row[8] = row[8], row[7]
                yield row

        with patch.object(daily_tables, "_forecast_users", swapped):
            daily_tables.tables(self.root)
        result = self.verify()
        self.assertEqual(result["status"], "failed")
        self.assertIn("day_ahead.csv", result["errors"][0])
        self.assertNotIn("保留转义", str(result))

    def _reject_changes(self, name, cases):
        path = self.root / name
        original = path.read_bytes()
        for problem, change in cases.items():
            with self.subTest(file=name, problem=problem):
                with path.open(encoding="utf-8-sig", newline="") as stream:
                    rows = list(csv.reader(stream))
                if callable(change):
                    change(rows)
                else:
                    i, j, value = change
                    rows[i][j] = value
                with path.open("w", encoding="utf-8-sig", newline="") as stream:
                    csv.writer(stream).writerows(rows)
                result = self.verify()
                path.write_bytes(original)
                self.assertEqual(result["status"], "failed")
                self.assertIn(name, result["errors"][0])
                self.assertNotIn("保留转义", str(result))

    def test_forecast_identity_header_calendar_precision_adjustment_and_ledger(self):
        self.actuals()
        daily_tables.tables(self.root)
        self.assertEqual(self.verify()["status"], "incomplete")
        self._reject_changes("day_ahead.csv", {
            "wrong portfolio": (0, 3, "其他盘"),
            "wrong candidate": (1, 3, "OTHER"),
            "promoted to adoption": (1, 1, "正式采用"),
            "wrong subtotal": (2, 3, "0"),
            "wrong covered users": (4, 1, "2"),
            "repeated hour": (-3, 7, "1"),
            "unescaped code": (-2, 1, " ＝保留转义"),
            "rounded negative": (-2, 7, "-0.01"),
            "missing row": lambda r: r.pop(),
            "extra row": lambda r: r.append(r[-1]),
            "duplicate instead of missing": lambda r: r.__setitem__(-1, r[-2]),
        })
        self._reject_changes("multi_day.csv", {
            "wrong revision": (0, 9, "7"),
            "wrong period": (1, 1, "P2"),
            "date header": lambda r: r[2].reverse(),
            "missing to zero": (3, 1, "0"),
            "wrong ledger day": (-6, -1, str(DAY)),
            "wrong day": (-1, 0, str(DAY)),
            "removed adjustment": (-1, 5, ""),
            "zero to missing": (-1, -1, ""),
            "hour shifted": lambda r: r[-2].__setitem__(slice(7, 9), r[-2][8:6:-1]),
            "extra column": lambda r: r[-1].append(""),
        })

    def test_settlement_and_all_three_monitoring_curves(self):
        self.actuals()
        daily_tables.tables(self.root)
        self.assertEqual(self.verify()["status"], "incomplete")
        self._reject_changes("arrival.csv", {
            "wrong snapshot": (1, 9, "OTHER"),
            "wrong coverage": (3, 1, "3"),
            "promote subtotal": (3, -1, "24"),
            "hour shifted": lambda r: r[9].__setitem__(slice(5, 7), r[9][6:4:-1]),
            "measured zero to missing": (10, -1, ""),
            "absent to zero": (11, -1, "0"),
            "duplicate": lambda r: r.__setitem__(11, r[10]),
        })
        self._reject_changes("anomalies.csv", {
            "wrong roster": (1, 5, "OTHER"),
            "wrong monitor summary": (2, 3, "2"),
            "wrong flags": (4, 2, "负值"),
            "wrong reference": (4, 3, ""),
            "wrong peak": (-1, 5, "100"),
            "current": (8, 2, "8"),
            "reference": (9, 2, "8"),
            "difference": (10, 2, "8"),
        })

    def test_entire_missing_settlement_batch_and_optional_products(self):
        self.actuals(arrived=False)
        self.assertEqual(self.verify()["status"], "incomplete")  # Core files without any auxiliary view.
        for name in ("day_ahead.json", "forecast.csv", "multi_day.json"):
            (self.root / name).unlink()
            self.target["unavailable"].append(name)
        self.target.update(candidate_id=None, period_id=None)
        daily_tables.tables(self.root)
        result = self.verify()
        self.assertEqual((result["status"], result["checks"]["arrival.json"]["missing_cells"]), ("incomplete", 72))
        self._reject_changes("arrival.csv", {
            "batch missing mislabelled": (1, 3, "实测全零"),
            "missing to zero": (9, 5, "0"),
        })
        (self.root / "anomalies.csv").unlink()
        self.assertEqual(self.verify()["status"], "failed")

    def test_trial_adoption_uses_adjusted_users_and_keeps_group_delta_separate(self):
        self.actuals()
        self.target["adoption_id"] = "TR_1"
        self.ahead.update(adoption_id="TR_1", mode="trial", revision=3, observed_mwh="24", total_mwh="96")
        self.ahead["users"][0].update(values=["1"] * 24, final=["1"] * 24)
        self.ahead["users"][1].update(final=["2"] * 24)
        for hour in self.ahead["hours"]:
            hour.update(model_count=1, model_subtotal_mwh="1", estimate_mwh="2", user_delta_mwh="0",
                        user_mwh="3", group_delta_mwh="1", adopted_mwh="4")
        self.save("day_ahead", self.ahead)
        daily_tables.tables(self.root)
        self.assertEqual(self.verify()["status"], "incomplete")
        self._reject_changes("day_ahead.csv", {
            "wrong adoption revision": (1, 7, "4"),
            "wrong group delta": (9, 1, "0"),
            "wrong adopted hour": (10, 1, "3"),
            "blank final value": (-1, 7, ""),
            "wrong daily amount": (-1, 6, "24"),
        })


class DailyReportAcceptance(TestCase):
    def setUp(self):
        self.model = forecast.candidate()
        self.model["input"]["snapshot_id"] = "input-snapshot"
        self.model["users"][0]["user_code"] = "-10"
        previous = dict(dates=[], missing_dates=[], day_type="日", covered_users=0, expected_users=2,
                        total_mwh=None, hours=[None] * 24)
        context = dict(previous_month=previous, reference_days=[], day_type="日", coverage_basis="测试",
                       covered_users=2, expected_users=2, comparable_forecast_total_mwh="48",
                       comparable_forecast_hours=["2"] * 24)
        self.enterContext(patch.object(candidates, "read", return_value=self.model))
        self.enterContext(patch.object(daily_reports, "build_report_context", return_value=context))
        self.enterContext(patch.object(report_notes, "read", return_value={"note": "测试"}))

    def trial(self):
        self.model.update(adoption_id="TR_1", mode="trial", actor="@测试", revision=3, adjustments=[],
                          confirmed_at="2026-12-15T03:00:00Z", total_mwh="72", missing_cells=0)
        for user in self.model["users"]:
            user.update(final=user["values"], estimates=[None] * 24)
        for hour in self.model["hours"]:
            hour.update(model_count=2, estimated_count=0, model_mwh="2", model_subtotal_mwh="2", estimate_mwh="0",
                        user_delta_mwh="0", user_mwh="2", group_delta_mwh="1", adopted_mwh="3")
        self.enterContext(patch.object(decisions, "read_adoption", return_value=self.model))

    def test_candidate_header_swapped_even_with_unchanged_amounts_and_forged_metadata(self):
        self.model["users"][1]["values"][0] = None
        self.model["users"][0]["reference_dates"] = ["2026-12-12"]
        _, content = daily_forecasts.forecast_report("dsn", self.model)
        rows = list(csv.reader(StringIO(content)))
        self.assertEqual(audit._forecast_csv(csv_path(rows), self.model)["model_missing_cells"], 1)
        header = next(r for r in rows if r[:1] == ["时段起"])
        header[5], header[7] = header[7], header[5]
        with self.assertRaisesRegex(ValueError, "时段表头"):
            audit._forecast_csv(csv_path(rows), self.model)
        header[5], header[7] = header[7], header[5]
        for key in ("预测输入结算快照", "生成时间", "确认人", "确认时间", "采用版本", "冻结用户", "模型缺口户号"):
            row = next(r for r in rows if r[:1] == [key])
            original, row[1] = row[1], "forged"
            with self.subTest(key=key), self.assertRaises(ValueError):
                audit._forecast_csv(csv_path(rows), self.model)
            row[1] = original
        index = next(i for i, r in enumerate(rows) if r[:1] == ["冻结用户"]) + 1
        original, rows[index][-1] = rows[index][-1], "2026-12-13"
        with self.assertRaisesRegex(ValueError, "参考日"):
            audit._forecast_csv(csv_path(rows), self.model)
        rows[index][-1] = original
        for label, offset in (("全日合计", 1), ("冻结用户", 3), ("模型缺口户号", 2)):
            index = next(i for i, r in enumerate(rows) if r[:1] == [label]) + offset
            with self.subTest(section=label), self.assertRaises(ValueError):
                audit._forecast_csv(csv_path(rows[:index]+[rows[index-1]]+rows[index:]), self.model)

    def test_trial_forecast_keeps_signed_id_and_confirmed_fields_distinct(self):
        self.trial()
        _, content = daily_forecasts.forecast_report("dsn", self.model)
        rows = list(csv.reader(StringIO(content)))
        self.assertEqual(audit._forecast_csv(csv_path(rows), self.model)["mode"], "trial")
        for key in ("确认人", "确认时间", "采用版本", "冻结用户", "时段起"):
            row = next(r for r in rows if r[:1] == [key])
            original, row[-1] = row[-1], ""
            with self.subTest(key=key), self.assertRaises(ValueError):
                audit._forecast_csv(csv_path(rows), self.model)
            row[-1] = original

    def _review(self, actuals, states):
        snapshot = dict(snapshot_id="S2", meter_scope="user", available_at="2026-12-18T02:00:00Z",
                        availability_basis="test", semantics_version="1", interval_semantics="HOUR_STARTING",
                        source_timezone_status="INFERRED", display_timezone="Asia/Shanghai")
        records = [dict(user_code=code, record_status="PARTIAL" if None in values else "VALID", amounts=values)
                   for code, values in actuals.items() if states[code] != "absent"]
        key = "adoption_id" if self.model.get("adoption_id") else "candidate_id"
        with patch.object(daily_reports, "market_store") as store, patch.object(
                review, "_settlement_for_forecast", return_value=(snapshot, actuals, [], records)):
            store.return_value.report_revision.return_value = 2
            _, content = daily_forecasts.review_report("dsn", **forecast.SCOPE, delivery_date=forecast.DAY,
                                                       revision=2, **{key: self.model[key]})
        return list(csv.reader(StringIO(content))), (self.model, dict(snapshot, revision=2), actuals, states)

    def test_candidate_and_trial_review_headers_and_detail_boundaries(self):
        actuals = {"-10": [Decimal(1)] * 24, "B": [None] * 24}
        for version in ("candidate", "trial"):
            if version == "trial":
                self.trial()
            rows, args = self._review(actuals, {"-10": "complete", "B": "absent"})
            self.assertEqual(audit._review_csv(csv_path(rows), *args)["missing_cells"], 24)
            for header in (r for r in rows if r and r[0] in ("时段起", "分时曲线（MWh）")):
                header[-1], header[-2] = header[-2], header[-1]
                with self.subTest(version=version, table=header[0]), self.assertRaises(ValueError):
                    audit._review_csv(csv_path(rows), *args)
                header[-1], header[-2] = header[-2], header[-1]
            index = next(i for i, r in enumerate(rows) if r[:1] == ["范围外到件户数"])
            with self.assertRaisesRegex(ValueError, "缺失户"):
                audit._review_csv(csv_path(rows[:index]+[rows[index-1]]+rows[index:]), *args)
            for section, column in (("到件状态", 1), ("仅预测名单", 1)):
                row = next(r for r in rows if r[:1] == [section])
                original, row[column] = row[column], "forged"
                with self.subTest(section=section), self.assertRaises(ValueError):
                    audit._review_csv(csv_path(rows), *args)
                row[column] = original
            index = next(i for i, r in enumerate(rows) if r[:2] == ["时段起", "时段止"]) + 1
            original, rows[index][-2] = rows[index][-2], "900000"
            with self.assertRaises(ValueError):
                audit._review_csv(csv_path(rows), *args)
            rows[index][-2] = original
            index = next(i for i, r in enumerate(rows) if r[:2] == ["时段起", "主要贡献户"]) + 1
            for column, wrong in enumerate((rows[index+1][0], "B", "0", "0", "0", "-1")):
                original, rows[index][column] = rows[index][column], wrong
                with self.subTest(column=column), self.assertRaisesRegex(ValueError, "贡献户"):
                    audit._review_csv(csv_path(rows), *args)
                rows[index][column] = original
            for replacement in ([], [rows[index], rows[index]]):
                with self.assertRaisesRegex(ValueError, "贡献户"):
                    audit._review_csv(csv_path(rows[:index]+replacement+rows[index+1:]), *args)

    def test_review_rejects_changed_hourly_and_daily_comparisons_and_attribution(self):
        actuals = {"-10": [Decimal(1)] * 24, "B": [Decimal(2)] * 24}
        for version in ("candidate", "trial"):
            if version == "trial":
                self.trial()
            rows, args = self._review(actuals, dict.fromkeys(actuals, "complete"))
            self.assertEqual(audit._review_csv(csv_path(rows), *args)["missing_cells"], 0)
            comparison = next(i for i, r in enumerate(rows) if r[:2] == ["时段起", "时段止"])
            attribution = next(i for i, r in enumerate(rows) if r[:2] == ["时段起", "可比户"])
            for header, offset, first in ((comparison, 1, 2), (comparison, 25, 2), (attribution, 1, 1)):
                for column in range(first, len(rows[header])):
                    with self.subTest(version=version, offset=offset, field=rows[header][column]):
                        changed = rows.copy()
                        changed[header+offset] = rows[header+offset].copy()
                        changed[header+offset][column] = "900000"
                        with self.assertRaises(ValueError):
                            audit._review_csv(csv_path(changed), *args)
            # A contribution may disappear together with a falsified count in its own summary.
            first = rows[attribution+1]
            self.assertEqual(first[3:7], ["1", "-2.000", "1", "1.000"])
            first[3] = "0"
            rows.pop(next(i for i, r in enumerate(rows) if r[:2] == [first[0], "B"]))
            with self.subTest(version=version, change="delete underprediction"), self.assertRaises(ValueError):
                audit._review_csv(csv_path(rows), *args)

    def test_trial_improvements_use_net_daily_errors_and_distinguish_estimates_zero_and_missing(self):
        self.model["input"]["meter_scope"] = "user"
        self.model["users"][1]["values"][23] = None
        edits = [dict(kind="estimate", user_code="B", hour=23, value="0")]
        for hour, (target, group) in enumerate((("1", "1"), ("3", "-1"))):
            edits.append(dict(kind="user_target", user_code="-10", hour=hour, value=target))
            edits.append(dict(kind="group_delta", adjustment_key="default", hour=hour, value=group))
        change = dict(actor="测试", source="测试", reason="调整", revision=1,
                      edited_at="2026-12-15T02:30:00Z", items=edits)
        with patch.object(decisions, "draft_weather", return_value=None):
            self.model = decisions._projection(None, self.model, [change], None)
        self.model.update(adoption_id="TR_1", actor="测试", confirmed_at="2026-12-15T03:00:00Z")
        self.enterContext(patch.object(decisions, "read_adoption", return_value=self.model))
        actuals = {"-10": [Decimal(1), Decimal(3)] + [Decimal(2)] * 22, "B": [Decimal(0)] * 24}
        for state, missing in (("partial", 1), ("zero", 0)):
            actuals["B"][8] = None if missing else Decimal(0)
            rows, args = self._review(actuals, {"-10": "complete", "B": state})
            result = audit._review_csv(csv_path(rows), *args)
            self.assertEqual((result["missing_cells"], result["model_missing_cells"]), (missing, 1))
            start = next(i for i, r in enumerate(rows) if r[:2] == ["时段起", "时段止"]) + 1
            total = rows[start+24]
            self.assertEqual(rows[start+23][4:6], ["2", "1"])  # Estimated user has no original model value.
            self.assertEqual(total[7], "" if missing else "48.000")
            self.assertEqual(total[-3:-1], ["0.000", "" if missing else "0.000"])
        # The two opposing model errors cancel over the day. Summing hourly improvements changes both signs.
        for column, expected in ((-3, 2), (-2, -2)):
            hourly_sum = sum(Decimal(r[column]) for r in rows[start:start+24])
            self.assertEqual(hourly_sum, expected)
            original, total[column] = total[column], str(hourly_sum)
            with self.subTest(column=column), self.assertRaises(ValueError):
                audit._review_csv(csv_path(rows), *args)
            total[column] = original

    def test_period_cannot_introduce_adjustment_or_zero_rationale_absent_from_frozen_evidence(self):
        days = [detail(DAY), detail(DAY+timedelta(days=1))]
        start, end = (d["date"] for d in days)
        header = dict(HEADER, horizon="multi_day", scope="roster", method="reference_pool_v1", input={},
                      start_date=start, end_date=end)
        for day in days:
            day.update(period_id="P", reference_window_dates=[], settlement_revision=12)
        data = dict(header, period_id="P", generated_at=CUTOFF.isoformat(), days=days)
        frozen = {u["user_code"]: u.copy() for u in days[0]["users"]}
        basis = dict(actor="operator", reason="reviewed", source="manual")
        # A genuine no-op adjustment is still an adjustment. Its provenance must be preserved.
        change = dict(basis, values=frozen["A"]["values"])
        days[1]["users"][0].update(final=change["values"], adjustment=basis)
        model = dict(roster_version="R1", reference_window_dates=[], cutoff=header["cutoff"])
        record = dict(header=header, calendar={"days": [{"date": start}, {"date": end}]}, generated_at=CUTOFF,
                      evidence={"daily": {start: model, end: model}, "adjustments": {end: {"A": change}}})
        args = None, data, HEADER["portfolio"], "P", start, end, CUTOFF
        with patch.object(audit, "_one", return_value=record), patch.object(audit, "_inputs"), \
                patch.object(audit, "_membership", return_value=frozen):
            self.assertEqual(audit._period(*args)["cells"], 96)
            for index, delta in ((0, dict(final=change["values"], adjustment=basis)), (0, dict(zero_basis="虚假依据")),
                                 (0, dict(shutdown={"reason": "虚假停产"})), (1, dict(adjustment=dict(basis, actor="other")))):
                with self.subTest(day=index), patch.dict(days[index]["users"][0], delta), self.assertRaises(ValueError):
                    audit._period(*args)
