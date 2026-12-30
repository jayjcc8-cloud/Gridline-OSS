"""Independent, synthetic checks of the Hainan daily acceptance boundary."""

import csv
from datetime import date
from decimal import Decimal
import gzip
from hashlib import sha256
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

from src import daily_verify as audit


def csv_path(rows):
    stream = io.StringIO(newline="")
    csv.writer(stream).writerows(rows)
    stream.seek(0)
    path = Mock()
    path.open.return_value = stream
    return path


class DailyVerifyTests(TestCase):
    def test_identical_total_and_headcount_do_not_identify_the_portfolio(self):
        db = Mock()
        scope = dict(market="hainan", portfolio="测试", delivery_date="2026-12-20",
                     roster_version="R", cutoff="2026-12-19T10:00:00+08:00")
        users = [dict(user_code=u, meter_scope="U", values=[amount]*24)
                 for u, amount in (("A", "60"), ("B", "40"))]
        candidate = dict(scope, unit="MWh", scope="roster", users=users)
        db.execute.return_value.fetchone.return_value = {
            "frozen": dict(scope, members=["A", "B"], scopes={"A": "U", "B": "U"})}
        audit._membership(db, candidate, "测试", "2026-12-20")
        users[1]["user_code"] = "C"
        with self.assertRaisesRegex(ValueError, "名单"):
            audit._membership(db, candidate, "测试", "2026-12-20")

    def test_historical_replay_and_ambiguous_version_are_rejected(self):
        db = Mock()
        db.execute.return_value.fetchone.return_value = dict(
            payload={"purpose": "historical_replay"}, generated_at=audit._stamp("2026-12-21T10:00:00+08:00"))
        with self.assertRaisesRegex(ValueError, "历史回放"):
            audit._prediction(db, "测试", "2026-12-20", "C", None)
        path = Mock()
        path.read_text.return_value = '{"version":"C","version":"X"}'
        with self.assertRaisesRegex(ValueError, "重复字段"):
            audit._json(path)

    def test_forecast_provenance_rejects_late_inputs_manual_candidates_and_swapped_adoption_modes(self):
        db = Mock()
        target = "2026-12-20"
        late = "2026-12-19T16:00:00+00:00"  # already midnight in Hainan
        db.execute.return_value.fetchone.return_value = dict(payload={"cutoff": late}, generated_at=audit._stamp(late))
        with self.assertRaisesRegex(ValueError, "交割日"):
            audit._prediction(db, "测试", target, "C", None)
        for mode, code in (("trial", "AD_test"), ("official", "TR_test")):
            db.execute.return_value.fetchone.return_value = dict(mode=mode)
            with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, "模式"):
                audit._prediction(db, "测试", target, None, code)
        for actor, code in (("manual", "C"), (audit.schedule.ACTOR, "other")):
            db.execute.return_value.fetchone.return_value = dict(actor=actor, candidate_id=code)
            with self.subTest(actor=actor), self.assertRaisesRegex(ValueError, "定时"):
                audit._generation(db, "测试", target, "2026-12-19T10:00:00+08:00", "C", latest=False)

    def test_pinned_ledger_requires_pre_cutoff_receipt_and_independent_hourly_totals(self):
        day = date(2026, 12, 17)
        cutoff = audit._stamp("2026-12-19T10:00:00+08:00")
        payload = [dict(user_code="A", total="24", hours=["1"]*24)]
        row = dict(payload=payload, row_count=1, checks={"unit": "MWh", "total_mwh": "24"},
                   fetched_at=cutoff, summary_time=cutoff, summary_hours=[["1"]*24],
                   content_sha256=audit.fingerprint({"schema": 1, "dataset": "user_hourly", "rows": payload}))
        db = Mock()
        db.execute.return_value.fetchone.return_value = row
        self.assertIs(audit._receipt(db, day, 8, cutoff), row)
        for replacement in (dict(fetched_at=audit._stamp("2026-12-19T10:00:01+08:00")), dict(row_count=2),
                            dict(checks={"unit": "kWh", "total_mwh": "24"}), dict(content_sha256="changed"),
                            dict(summary_hours=[["0", "2"]+["1"]*22])):
            db.execute.return_value.fetchone.return_value = dict(row, **replacement)
            with self.subTest(fields=list(replacement)), self.assertRaises(ValueError):
                audit._receipt(db, day, 8, cutoff)

    def test_ledger_rows_must_identify_the_target_day_and_remain_forecast_inputs(self):
        origin = {"user_hourly_batches": {"2026-12-17": 8}}
        model = {"reference_source": {"origin": origin}}
        rows = [["预测输入台账", "实绩日期", "批次", "用途"],
                ["平台逐户台账", "2026-12-17", "8", "仅用于预测输入，不替代结算原件或复盘实绩"]]
        audit._input_notes(rows, model)
        with self.assertRaises(ValueError):
            audit._input_notes([], model)
        period = {"days": [dict(date="2026-12-20", **origin)]}
        rows[0].append("交割日")
        rows[1].append("2026-12-20")
        audit._input_notes(rows, period)
        for index, replacement in ((2, "9"), (3, "复盘实绩"), (4, "2026-12-21")):
            original, rows[1][index] = rows[1][index], replacement
            with self.subTest(index=index), self.assertRaises(ValueError):
                audit._input_notes(rows, period)
            rows[1][index] = original

    def test_meter_gaps_are_not_zeros_and_daily_errors_do_not_cancel(self):
        day = date(2026, 12, 20)
        one, zero = Decimal(1), Decimal(0)
        db = Mock()
        db.execute.return_value = [
            dict(reading_date=day, user_code="A", account="1", meter=str(i), source_row=i, sha256="s",
                 amounts=values, daily_amount=total)
            for i, (values, total) in enumerate([([one]*24, Decimal(23)), ([one]*24, Decimal(25)),
                                                 ([zero]*23+[None], zero)])]
        facts, points, issues = audit._meters(db, [day], 1, scope={"A"})
        self.assertEqual((len(points), len(issues)), (3, 3))
        self.assertEqual(facts[day]["A"], ([Decimal(2)]*23+[None], False))
        self.assertEqual(issues["A", "s", 0], {"daily_check"})
        self.assertEqual(issues["A", "s", 2], {"missing_hours"})

    def test_original_workbook_hash_identity_confirmation_and_hourly_values(self):
        day = date(2026, 12, 20)
        content = b"synthetic workbook"
        digest = sha256(content).hexdigest()
        points, lines = [], []
        for number, status in enumerate(("已确认", "未确认", "其他"), 2):
            identity = dict(reading_date=day, source_row=number, user_code="A", account="1", meter=str(number),
                            status=status)
            points.append(dict(identity, amounts=[Decimal(1)]*24, daily_amount=Decimal(24), settlement_batch="B",
                               archive_path="sample.xlsx", source_file="sample.xlsx", primary_sheet="M", sha256=digest))
            lines.append(dict(identity, hours=[Decimal(1)]*24, daily_raw=Decimal(24), batch="B"))
        with patch.object(audit.Path, "read_bytes", return_value=content), \
                patch.object(audit.workbook, "readings", return_value=lines):
            self.assertEqual(audit._originals(day, points), [
                dict(sha256=digest, received_points=3, confirmed_points=1, unconfirmed_points=1, unknown_points=1)])
            with patch.object(audit.store, "_workbook_bytes", wraps=audit.store._workbook_bytes) as read:
                restored = Path("/recovery")
                audit._originals(day, points, restored)
                self.assertEqual(read.call_args.args[0], restored / "private-data/hainan/settlements")
            for change in (dict(sha256="a"*64), dict(reading_date=date(2026, 12, 21)), dict(source_row=7),
                           dict(user_code="B"), dict(account="2"), dict(meter="other"), dict(status="未确认"),
                           dict(settlement_batch="C"), dict(daily_amount=None), dict(amounts=[0, 2]+[1]*22)):
                with self.subTest(fields=list(change)), self.assertRaises(ValueError):
                    audit._originals(day, [dict(points[0], **change), *points[1:]])
            with self.assertRaises(ValueError):
                audit._originals(day, [*points, points[0]])
        self.assertEqual(audit._originals(day, []), [])

    def test_missing_daily_total_is_not_complete_even_with_24_readings(self):
        day = date(2026, 12, 20)
        db = Mock()
        db.execute.return_value = [dict(reading_date=day, user_code="A", account="1", meter="1",
                                        source_row=1, sha256="s", amounts=[Decimal(0)]*24, daily_amount=None)]
        facts, _, issues = audit._meters(db, [day], 1, scope={"A"})
        self.assertEqual(facts[day]["A"], ([Decimal(0)]*24, False))
        self.assertEqual(issues["A", "s", 1], {"daily_check"})
        for key in ("incomplete_users", "trial", "model_missing_cells", "missing_users", "flagged_points",
                    "unconfirmed_points", "unknown_points"):
            with self.subTest(key=key):
                self.assertEqual(audit._status({"source": {"missing_cells": 0, key: 1}}, set()), "gaps")
        self.assertEqual(audit._status({"source": {"missing_cells": 0, "trial": False}}, set()), "verified")

    def test_shape_uses_shared_hours_and_rejects_negative_or_unobservable_shifts(self):
        one, two = Decimal(1), Decimal(2)
        refs = {day: [one, two]+[one]*22 for day in range(3)}
        proportional = [2*one, 2*two]+[None]*22
        shape, shifted = audit._shape(proportional, refs)
        self.assertEqual((shifted, audit._peak(shape)), (0, (None, None)))
        shape, shifted = audit._shape([two, one]+[None]*22, refs)
        self.assertEqual((shifted, audit._peak(shape)), (one, (0, one)))
        self.assertEqual(shape, [one, -one]+[None]*22)
        for curve in ([-one, two]+[None]*22, [one]+[None]*23, [Decimal(0)]*24):
            self.assertEqual(audit._shape(curve, refs), ([None]*24, None))

    def test_weather_cannot_use_missing_cities_or_later_batches(self):
        cutoff = "2026-12-23T08:00:00+08:00"
        day = date(2026, 12, 20)
        row = dict(date=str(day), status="available", source_version="V", available_at=cutoff,
                   temperature_c="19.5", precipitation_mm="12")
        data = dict(available_at=cutoff, delivery_date=str(day), focus=dict(daily=[], shape=[], peak_users=[]),
                    weather=dict(days=[row], cutoff=cutoff, basis="equal_city_average",
                                 weight_version=audit.weather_weights.WEIGHT_VERSION))
        points = {(city, hour): tuple(map(Decimal, ("19.5", "20", "80", "50", "0.5")))
                  for hour in range(24) for city in audit.weather_weights.CITY_NAMES}
        source = {"available_at": cutoff, "source_version": "V"}
        with patch.object(audit, "ROOT", MagicMock()), patch.object(
                audit.weather_archive, "weather_batches", return_value=[(day, source, points)]) as read:
            audit._weather(data, {})
            with TemporaryDirectory() as temp:
                weather = Path(temp) / "private-data/hainan/weather/database/weather_observations.csv.gz"
                weather.parent.mkdir(parents=True)
                weather.touch()
                audit._weather(data, {}, Path(temp))
                self.assertEqual(read.call_args.args[0], weather)
            source["available_at"] = "2026-12-23T08:00:01+08:00"
            with self.assertRaisesRegex(ValueError, "气象实况"):
                audit._weather(data, {})
            source["available_at"] = cutoff
            points.pop(next(iter(points)))
            with self.assertRaises(ValueError):
                audit._weather(data, {})

    def test_recalculated_forecast_blocks_subtotal_promoted_to_full_amount(self):
        users = [dict(user_code="A", values=["0"]*24), dict(user_code="B", values=[None]*24)]
        source = dict(users=users, hours=[dict(hour=i, observed_mwh="0", total_mwh=None, covered=1)
                                        for i in range(24)], total_mwh=None)
        self.assertEqual(audit._day_ahead(source, source)["missing_cells"], 24)
        source["hours"][0]["total_mwh"] = "0"
        with self.assertRaisesRegex(ValueError, "加总"):
            audit._day_ahead(source, source)

    def test_adoption_must_include_unallocated_group_changes(self):
        source = dict(users=[dict(user_code="A", values=[None]*24, final=["9"]*24)], adoption_id="TR_1",
                      mode="trial", total_mwh="240",
                      hours=[dict(hour=i, group_delta_mwh="1", adopted_mwh="10") for i in range(24)])
        self.assertEqual(audit._day_ahead(source, source)["mode"], "trial")
        source["hours"][0]["group_delta_mwh"] = "0"
        with self.assertRaisesRegex(ValueError, "组合采用"):
            audit._day_ahead(source, source)

    def test_review_missing_observation_has_no_official_error(self):
        source = dict(portfolio="测试", users=[dict(values=["6"]*24), dict(values=["4"]*24)],
                      hours=[dict(adopted_mwh="10") for _ in range(24)], mode="trial", adoption_id="TR_1")
        rows = [
            ["业务盘", "测试", "实绩范围", "本盘冻结名单"], ["复盘结算修订", "1"], ["复盘结算快照", "S"],
            ["分时曲线（MWh）", *[f"{i:02d}:00" for i in range(24)], "口径或缺项", "全天"],
            ["分时结算有量户数", *(["1"]*24)], ["采用预测", *(["10.000"]*24), "", "240.000"],
            ["结算实绩", *(["6.000"]*24), "", ""], ["偏差（预测减实绩）", *([""]*26)],
            ["暂计偏差（预测减已到实绩小计）", *(["4.000"]*24), "", "96.000"],
            ["暂计分时绝对偏差率（%）", *([str(Decimal(400)/6)]*24), "", str(Decimal(400)/6)],
            ["分时绝对误差率（%）", *([""]*26)]]
        curves, states = {"A": [Decimal(6)]*24, "B": [None]*24}, {"A": "complete", "B": "absent"}
        args = (None, source, dict(revision=1, snapshot_id="S"), curves, states)
        with patch.object(audit, "_csv", return_value=rows):
            self.assertEqual(audit._review_csv(*args)["missing_cells"], 24)
            rows[9][1] = "0"
            with self.assertRaisesRegex(ValueError, "暂计"):
                audit._review_csv(*args)
            rows[9][1] = rows[9][2]
            rows[7][1] = "4.000"
            with self.assertRaisesRegex(ValueError, "偏差"):
                audit._review_csv(*args)

    def test_forward_scores_use_the_intersection_and_signed_error(self):
        cutoff = "2026-12-19T08:00:00+08:00"
        origin = {"day": "2026-12-20", "cutoff": cutoff, "input_revision": 7}
        batch = dict(portfolio="测试", frozen_at=cutoff, origin=origin, methods={"workbench": "v1"},
                     curves={"workbench": {"A": ["4"]*24, "B": ["6"]*24}})
        score = dict(issues={"B": "未到件"}, covered=1, revision=8, frozen_at=cutoff,
                     origin=origin, status="incomplete")
        score["scores"] = {"workbench": {"hours": [dict(hour=h, predicted_mwh="4", actual_mwh="5", error_mwh="-1")
                                                  for h in range(24)]}}
        rows = [
            ["复盘日报", "前瞻验证（未采用）", "方法", "hainan", "测试", origin["day"], "AF_test"],
            ["资料截止", cutoff, "留样时间", cutoff, "输入修订", "7", "算法版本", "v1"],
            ["交付名单", "2", "方法覆盖", "2", "同批可比户", "2"],
            ["结算修订", "8", "复盘户数", "1", "状态", "实绩不全"],
            ["时段", "冻结预测 MWh", "同户预测 MWh", "同户实绩 MWh", "偏差 MWh", "偏差率 %"],
            *[[f"{i:02d}:00", "10.000", "4.000", "5.000", "-1.000", "-20"] for i in range(24)],
            ["全天", "240.000", "96.000", "120.000", "-24.000", "20"],
            ["全天偏差率取 24 段绝对偏差率均值", "组合 WAPE %", "20"],
            ["复盘分析", "说明"], ["复盘口径", "同户试算，未采用。2 户共同预测中仅按 1 户完整实绩，排除 1 户。"],
            ["时段偏差归因（MWh）", "同户"],
            ["时段起", "可比户", "排除户", "低估户", "低估合计", "高估户", "高估合计", "同户预测", "同户实绩", "同户偏差"],
            *[[f"{i:02d}:00", "1", "1", "1", "-1.000", "0", "0.000", "4.000", "5.000", "-1.000"]
              for i in range(24)],
            ["全天", "1", "1", "1", "-24.000", "0", "0.000", "96.000", "120.000", "-24.000"],
            ["时段起", "主要贡献户", "方向", "预测电量", "实绩电量", "偏差"],
            *[[f"{i:02d}:00", "A", "低估", "4.000", "5.000", "-1.000"] for i in range(24)],
            ["全天", "A", "低估", "96.000", "120.000", "-24.000"]]
        args = ("AF_test", batch, [Decimal(10)]*24, score,
                {"A": [Decimal(5)]*24, "B": [None]*24}, {"A": "complete", "B": "absent"})
        self.assertEqual(audit._algorithm_csv(csv_path(rows), *args)["error_mwh"], "-24.000")
        for pos, value in [((1, 4), "其他修订"), ((3, 2), "预测户数"), ((4, 2), "采用预测 MWh"),
                           ((5, 2), "10.000"), ((6, 5), "20"), ((0, 1), "正式采用"), ((29, 5), "-20"),
                           ((35, 2), "0"), ((-1, 1), "B"), ((-3, 2), "高估")]:
            i, j = pos
            old, rows[i][j] = rows[i][j], value
            with self.subTest(pos=pos), self.assertRaises(ValueError):
                audit._algorithm_csv(csv_path(rows), *args)
            rows[i][j] = old
        for index in (30, rows.index(next(r for r in rows if r[:2] == ["时段起", "主要贡献户"]))):
            with self.subTest(index=index), self.assertRaisesRegex(ValueError, "行数"):
                audit._algorithm_csv(csv_path(rows[:index]+[rows[index-1]]+rows[index:]), *args)

    def test_recovery_uses_the_archived_primary_cutoff_identifier_and_settlement_revision(self):
        def save(path, data):
            path.parent.mkdir(parents=True, exist_ok=True)
            with gzip.open(path, "wt", encoding="utf-8") as stream:
                json.dump(dict(record=data, stamp=audit.fingerprint(data)), stream)

        restored = Path(self.enterContext(TemporaryDirectory()))
        root = restored / ".local/forecast-validation"
        scope = audit.Scope("hainan", "测试盘")
        day = date(2026, 12, 20)
        for hour in (11, 10):
            cutoff = f"2026-12-19T{hour}:00:00+08:00"
            origin = dict(day=str(day), cutoff=cutoff)
            hours = [str(hour)] * 24
            batch = dict(market="hainan", portfolio=scope.portfolio, kind="daily", frozen_at=cutoff,
                         origin=origin, source=dict(available_at=cutoff), curves={"workbench": {"A": hours}})
            save(root / "batches" / scope.key / str(day) / str(hour) / "forecast.json.gz", batch)
        identifier = "AF_hainan_" + audit.fingerprint([scope.portfolio, origin, "daily", cutoff, "workbench", hours])
        batch_id = audit.fingerprint([origin, "daily", cutoff, ["workbench"]])
        for name, revision, ledger in (("a", 8, None), ("b", 8, 55), ("c", 9, None)):
            save(root / "scores" / scope.key / batch_id / f"{name}.json.gz",
                 dict(batch_id=batch_id, market="hainan", portfolio=scope.portfolio, revision=revision,
                      user_hourly_batch=ledger))
        args = scope.portfolio, day, identifier
        actual, values, score = audit._frozen_workbench(*args, 8, restored, cutoff)
        self.assertEqual(actual, batch)
        self.assertEqual(values, [Decimal(10)] * 24)
        self.assertEqual((score["revision"], score["user_hourly_batch"]), (8, None))
        with patch.object(audit, "ROOT", restored), self.assertRaisesRegex(ValueError, "主批"):
            audit._frozen_workbench(*args, 8, review_cutoff=cutoff)
        with self.assertRaisesRegex(ValueError, "主批"):
            audit._frozen_workbench(scope.portfolio, day, "other", 8, restored, cutoff)
        with self.assertRaisesRegex(ValueError, "指定修订"):
            audit._frozen_workbench(*args, 7, restored, cutoff)
        with self.assertRaisesRegex(ValueError, "留样"):
            audit._frozen_workbench(*args, 8, restored, "2026-12-19T09:00:00+08:00")

    def test_partial_delivery_requires_explicit_missing_products_and_still_checks_actuals(self):
        root = MagicMock()
        root.iterdir.return_value = [audit.Path(n) for n in ("arrival.json", "anomalies.json", "manifest.json")]
        root.is_symlink.return_value = root.__truediv__.return_value.is_symlink.return_value = False
        root.__truediv__.return_value.is_file.return_value = True
        missing = ["forecast.csv", "day_ahead.json", "review.csv", "multi_day.json"]
        cutoff = "2026-12-19T10:00:00+08:00"
        target = dict(portfolio="测试", delivery_date="2026-12-20", cutoff=cutoff,
                      period_id=None, period_start="", period_end="", period_cutoff=cutoff,
                      review_date="2026-12-18", settlement_revision=7, unavailable=missing)
        checked = {"arrival.json": {"missing_cells": 24}, "anomalies.json": {}}
        with patch.object(audit, "Path", return_value=root), patch.object(audit, "read_snapshot"), \
                patch.object(audit.rosters, "resolve") as resolve, patch.object(audit, "_settlement") as read:
            read.return_value = (checked, None, None, None)
            result = audit.verify("dsn", ".", **target)
            self.assertEqual((result["status"], result["delivery"], result["checks"]),
                             ("incomplete", "unverified", checked))
            self.assertEqual(resolve.call_args.args[-2:],
                             (date(2026, 12, 18), audit._stamp("2026-12-17T10:00:00+08:00")))
            self.assertEqual(resolve.call_args.kwargs, {"persist": False})
            for invalid in ([], missing[:-1], missing[1:], missing + ["arrival.json"], missing + ["review.csv"]):
                with self.subTest(unavailable=invalid):
                    result = audit.verify("dsn", ".", **dict(target, unavailable=invalid))
                    self.assertEqual(result["status"], "failed")
            for field in ("candidate_id", "adoption_id", "review_algorithm_id", "review_candidate_id", "period_id"):
                with self.subTest(field=field):
                    result = audit.verify("dsn", ".", **dict(target, **{field: "V"}))
                    self.assertEqual(result["status"], "failed")
            read.assert_called_once()
            self.assertEqual(audit.verify("dsn", ".", **target,
                                          review_cutoff="2026-12-17T08:30:00+08:00")["status"], "incomplete")
            self.assertEqual(resolve.call_args.args[-1], audit._stamp("2026-12-17T08:30:00+08:00"))
            read.side_effect = audit._Mismatch("实绩错位")
            self.assertEqual(audit.verify("dsn", ".", **target)["status"], "failed")

    def test_malformed_outputs_are_not_reported_as_delivered_or_leaked(self):
        with patch.object(audit, "_files", return_value=set()), patch.object(audit, "_generation"), \
                patch.object(audit, "read_snapshot"), patch.object(
                audit, "_prediction", side_effect=KeyError("private-name")):
            result = audit.verify("dsn", ".", portfolio="测试", delivery_date="2026-12-20", cutoff="cutoff",
                                  period_id="P", period_start="", period_end="", period_cutoff="",
                                  candidate_id="V", review_candidate_id="R", review_date="", settlement_revision=7)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["delivery"], "unverified")
        self.assertNotIn("private-name", str(result))
