"""Read every delivered CSV through the same file-only interface as an operator."""

import csv
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from src.daily_actuals import _reports
from src.daily_tables import tables


DAY = date(2026, 12, 20)
CUTOFF = datetime.fromisoformat("2026-12-19T10:00:00+08:00")
HEADER = {"market": "hainan", "portfolio": "测试盘", "cutoff": CUTOFF.isoformat(),
          "settlement_revision": 12, "unit": "MWh"}
VALUE = "-0.01000000000000000000000000000001"


def detail(day):
    return {"date": day.isoformat(), "roster_version": "R1", "members": 2, "covered": 1,
            "observed_mwh": VALUE, "total_mwh": None,
            "hours": [{"hour": h, "covered": 1, "observed_mwh": VALUE if h == 0 else "0", "total_mwh": None}
                      for h in range(24)],
            "users": [{"user_code": "A", "values": [VALUE] + ["0"] * 23, "reference_dates": []},
                      {"user_code": "B", "values": [None] * 24, "reference_dates": [],
                       "gap": " =危险公式,\n第二行"}]}


class DailyTables(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def save(self, name, data):
        (self.root / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")

    def rows(self, name, counts):
        path = self.root / name
        self.assertEqual(path.read_bytes().count(b"\xef\xbb\xbf"), 1)
        with path.open(encoding="utf-8-sig", newline="") as source:
            rows = list(csv.reader(source))
        self.assertEqual(counts[name], len(rows))
        self.assertEqual(rows[0][3], "测试盘")
        self.assertEqual(rows[0][7], "MWh")
        return rows

    def test_forecast_matrix_and_full_precision_missing_and_zero(self):
        second = DAY + timedelta(days=1)
        days = [detail(DAY), detail(second)]
        days[1].update({"roster_version": "R2", "covered": 2, "total_mwh": VALUE})
        for hour in days[1]["hours"]:
            hour.update({"covered": 2, "total_mwh": hour["observed_mwh"]})
        days[1]["users"][1].update(final=["0"] * 24, adjustment={"reason": "@说明"})
        self.save("multi_day", {**HEADER, "period_id": "P1", "days": days,
                                "start_date": DAY.isoformat(), "end_date": second.isoformat()})
        self.save("day_ahead", {**HEADER, **days[0], "delivery_date": DAY.isoformat(), "candidate_id": "FC"})
        counts = tables(self.root)
        self.assertEqual(set(counts), {"multi_day.csv", "day_ahead.csv"})
        rows = self.rows("multi_day.csv", counts)
        i = rows.index(["全盘预测（小时）", DAY.isoformat(), second.isoformat()])
        self.assertEqual(rows[i+1:i+25], [[str(h), "", VALUE if h == 0 else "0"] for h in range(24)])
        self.assertEqual(rows[i+26], ["已覆盖小计（小时）", DAY.isoformat(), second.isoformat()])
        self.assertEqual(rows[i+27], ["0", VALUE, VALUE])
        self.assertEqual(rows[-3][3], "' =危险公式,\n第二行")
        self.assertEqual(rows[-3][-24:], [""] * 24)
        self.assertEqual(rows[-1][5:], ["'@说明", "0"] + ["0"] * 24)
        ahead = self.rows("day_ahead.csv", counts)
        self.assertIn("候选试算（未采用）", ahead[1])
        self.assertIn(["全盘预测"] + [""] * 24, ahead)
        self.assertEqual(ahead[-2][-24:], [VALUE] + ["0"] * 23)

    def test_adoption_distinguishes_user_adjustments_and_group_delta(self):
        data = {**HEADER, **detail(DAY), "delivery_date": DAY.isoformat(), "candidate_id": "FC",
                "adoption_id": "TR_1", "mode": "trial", "revision": 39, "total_mwh": "144"}
        for user in data["users"]:
            user["final"] = ["2"] * 24
        for h in data["hours"]:
            h.update(model_count=1, model_subtotal_mwh=h["observed_mwh"], estimate_mwh="2", user_delta_mwh="2",
                     user_mwh="4", group_delta_mwh="2", adopted_mwh="6")
        self.save("day_ahead", data)
        rows = self.rows("day_ahead.csv", tables(self.root))
        self.assertIn("试算采用", rows[1])
        self.assertIn(["组合调整"] + ["2"] * 24, rows)
        self.assertIn(["全盘采用量"] + ["6"] * 24, rows)
        self.assertEqual(rows[-1][-24:], ["2"] * 24)

    def test_ledger_inputs_are_pinned_per_day_and_never_inferred_from_the_ahead_version(self):
        second = DAY + timedelta(days=1)
        first = detail(DAY)
        first["user_hourly_batches"] = {"2026-12-12": 18}
        self.save("multi_day", {**HEADER, "period_id": "P1", "days": [first, detail(second)],
                                "start_date": DAY.isoformat(), "end_date": second.isoformat()})
        origin = {"user_hourly_batches": {"2026-12-13": 17}}
        self.save("day_ahead", {**HEADER, **detail(DAY), "delivery_date": DAY.isoformat(), "candidate_id": "FC",
                                "reference_source": {"origin": origin}})
        counts = tables(self.root)
        usage = "仅用于预测输入，不替代结算原件或复盘实绩"
        for name, expected in (("multi_day.csv", ["2026-12-12", "18", usage, DAY.isoformat()]),
                               ("day_ahead.csv", ["2026-12-13", "17", usage])):
            rows = self.rows(name, counts)
            self.assertEqual([r[1:] for r in rows if r[0] == "平台逐户台账"], [expected])

    def test_arrival_and_anomaly_fields_from_actual_products(self):
        roster = {**HEADER, "delivery_date": DAY.isoformat(), "roster_version": "R", "sources": [],
                  "members": ["A", "B"], "scopes": {"A": "user", "B": "user"}, "conflicts": {}}
        context = dict.fromkeys(("snapshot_id", "available_at", "availability_basis", "unit_status",
                                 "interval_semantics", "interval_status", "semantics_id", "source_timezone_status",
                                 "display_timezone",
                                 "availability_status", "day_type"))
        context.update(meter_scope="user", unit="MWh", trial=True, revision=12)
        facts = [{"user_code": "A", "amounts": [Decimal(0)] * 24, "record_status": "VALID"}]
        refs = [(DAY - timedelta(days=i), [Decimal(1)] * 24) for i in (1, 2, 3)]
        arrival, anomalies = _reports(roster, context, CUTOFF, facts, {"A": refs})
        arrival["ledger"] = {"status": "compared", "differences": [{"user_code": "A", "hours": [0, 23]}]}
        arrival["meter_checks"] = {"received_points": 1, "flagged_points": 0, "exceptions": [], "sources": [
            dict(sha256="original", received_points=1, confirmed_points=0, unconfirmed_points=1, unknown_points=0)]}
        self.save("arrival", arrival)
        self.save("anomalies", anomalies)
        counts = tables(self.root)
        rows = self.rows("arrival.csv", counts)
        self.assertIn(["original", "1", "0", "1", "0"], rows)
        self.assertIn("名单截止", rows[0])
        self.assertEqual(rows[3][-2:], ["0", ""])
        self.assertIn(["A", "实测全零", "", "", "0、23"] + ["0"] * 24, rows)
        self.assertEqual(next(r for r in rows if r[0] == "B")[-24:], [""] * 24)
        changes = self.rows("anomalies.csv", counts)
        self.assertIn(["A", "实绩减参考"] + ["-1"] * 24, changes)
        self.assertIn(["B", "实绩减参考"] + [""] * 24, changes)

    def test_duplicate_period_date_cannot_publish_other_views_early(self):
        self.save("day_ahead", {**HEADER, **detail(DAY), "candidate_id": "FC", "delivery_date": DAY.isoformat()})
        self.save("multi_day", {**HEADER, "period_id": "P1", "days": [detail(DAY), detail(DAY)],
                                "start_date": DAY.isoformat(), "end_date": (DAY + timedelta(days=1)).isoformat()})
        with self.assertRaisesRegex(ValueError, "日期"):
            tables(self.root)
        self.assertFalse(list(self.root.glob("*.csv")))

    def test_bad_hours_missing_cells_or_corrupt_readback_preserve_previous_views(self):
        self.assertEqual(tables(self.root), {})
        data = {**HEADER, **detail(DAY), "candidate_id": "FC", "delivery_date": DAY.isoformat()}
        old = self.root / "day_ahead.csv"
        old.write_text("原版", encoding="utf-8")
        self.save("day_ahead", data)
        with patch("src.daily_tables.csv.reader", return_value=[]), self.assertRaisesRegex(ValueError, "回读"):
            tables(self.root)
        data["hours"].reverse()
        self.save("day_ahead", data)
        with self.assertRaisesRegex(ValueError, "小时"):
            tables(self.root)
        data["hours"].reverse()
        data["users"][0]["values"].pop()
        self.save("day_ahead", data)
        with self.assertRaisesRegex(ValueError, "24"):
            tables(self.root)
        self.assertEqual(old.read_text(encoding="utf-8"), "原版")
