"""Synthetic five-day portfolio tables, with no customers, prose or model files."""

from datetime import date
from decimal import Decimal as D
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from src import daily_png
from src.forecast import board_reports
from src.forecast.daily_reports import sheet_values
from src.report_image import GREEN, _number, _review


BASELINE = json.loads(Path(__file__).with_name("hainan_review.json").read_text(encoding="utf-8"))


def check_table(case, sheet, gold):
    for field in ("forecast", "actual"):
        case.assertEqual(list(map(D, sheet[field])), list(map(D, gold[field])))
    for field in ("forecast_total", "actual_total", "net"):
        case.assertEqual(D(sheet[field]), D(gold[field]))
    case.assertEqual(list(map(D, sheet["errors"])),
                     [D(p) - D(a) for p, a in zip(gold["forecast"], gold["actual"], strict=True)])
    rates = sheet["signed_hourly_rates_pct"]
    case.assertEqual([_number(r, 2) for r in rates], gold["rates"])
    accuracy = sheet["accuracy"]
    case.assertEqual(list(map(D, accuracy["hourly_error_rates_pct"])), [abs(D(r)) for r in rates])
    case.assertEqual(_number(accuracy["daily_mean_error_rate_pct"], 2), gold["mape"])
    for t in (5, 10):
        case.assertEqual(accuracy[f"within_{t}_hours"], gold[f"within_{t}"])
    case.assertEqual(max(range(24), key=lambda h: abs(D(sheet["errors"][h]))), gold["peak"])


class HainanReview(TestCase):
    def test_five_synthetic_tables(self):
        self.assertEqual(list(BASELINE), [f"2035-07-{n:02}" for n in range(1, 6)])
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.object(board_reports, "HOME", root))
        (root / "hainan").mkdir()
        for day, gold in BASELINE.items():
            with self.subTest(day=day):
                raw = dict(market="hainan", date=day, portfolio="海南零售", text="待核", source="原表",
                           forecast=gold["forecast"], actual=gold["actual"])
                (root / "hainan" / f"{day}.json").write_text(json.dumps(raw))
                sheet = board_reports.read("hainan", "review", date.fromisoformat(day), "海南零售")
                check_table(self, sheet, gold)

    def test_printed_cells_peak_and_curve_points_for_each_synthetic_day(self):
        # Test layout semantics without assuming identical glyphs or PNG bytes on each OS.
        for day, gold in BASELINE.items():
            with self.subTest(day=day):
                sheet = dict(portfolio="海南零售", date=day, source="原表",
                             **sheet_values("hainan", gold["forecast"], gold["actual"]))
                draw, text = Mock(), Mock()
                _review(draw, text, sheet, [("复盘分析", GREEN)], 1834, True)
                labels = {(c.args[0], c.args[1]): c.args[2] for c in text.call_args_list}
                self.assertIn("待审预览", labels.values())
                self.assertEqual(labels[64, 127], "海南复盘")
                self.assertEqual(labels[92, 236], "海南零售")
                self.assertEqual(labels[64, 486], "分时曲线")
                for x, t in ((1340, 5), (1700, 10)):
                    self.assertEqual(labels[x, 236], f"±{t}% 以内    {gold[f'within_{t}']} / 24")
                peak = gold["peak"]
                self.assertEqual(labels[430, 1132], f"{peak:02}:00 – {peak + 1:02}:00")
                columns = [1374, 1670, 1868, 2056, 2240]
                for h in range(24):
                    p, a = D(gold["forecast"][h]), D(gold["actual"][h])
                    expected = [f"{h:02}:00", f"{p:.3f}", f"{a:.3f}", f"{p-a:+.3f}", f"{D(gold['rates'][h]):+.2f}%"]
                    self.assertEqual([labels[x, 477 + 54 * h] for x in columns], expected)
                self.assertEqual([labels[x, 1773] for x in columns],
                                 ["全天", f"{D(gold['forecast_total']):,.3f}", f"{D(gold['actual_total']):,.3f}",
                                  "+" + gold["net"], gold["mape"] + "%"])
                ticks = [(y, float(v)) for (x, y), v in labels.items() if x == 148]
                (base, low), (top, high) = ticks[0], ticks[-1]
                points = draw.ellipse.call_args_list
                self.assertEqual(len(points), 48)
                for i, point in enumerate(points):
                    h = i % 24
                    x0, y0, x1, y1 = point.args[0]
                    value = gold["forecast" if i < 24 else "actual"][h]
                    self.assertAlmostEqual((x0 + x1) / 2, 168 + 1050 * h / 23)
                    self.assertAlmostEqual(low + (base - (y0 + y1) / 2) * (high - low) / (base - top), float(value))
                    self.assertEqual(x1 - x0, 18 if h == peak else 6)

    def test_round_portfolio_hours_before_differences_and_sum(self):
        p, a = ["1.0005"] * 24, ["1.0004"] * 24
        sheet = sheet_values("hainan", p, a)
        self.assertEqual((sheet["forecast_total"], sheet["net"]), ("24.024", "0.024"))
        self.assertEqual(sheet["errors"], ["0.001"] * 24)
        self.assertEqual(sheet_values("guangdong", p, a)["net"], "0.0024")
        self.assertEqual(sheet_values("hainan", p)["forecast_total"], "24.0120")
        self.assertEqual(p, ["1.0005"] * 24)
        report = dict(report_type="review", portfolio="测试", market="hainan", delivery_date="2030-01-01",
                      curve=dict(forecast=p, actual=a), participants=dict(forecast_users=2, settlement_complete_users=1))
        self.assertEqual(daily_png._sheet(report)["net"], "0.024")

    def test_missing_zero_and_sign_are_independent_of_accuracy(self):
        s = sheet_values("hainan", ["1"] * 24, ["0", None, "0.0004", "2"] + ["1"] * 20)
        self.assertEqual(s["signed_hourly_rates_pct"][:4], [None, None, None, "-50"])
        self.assertEqual(s["accuracy"]["eligible_hours"], 21)
        self.assertIsNone(s["net"])
        self.assertIsNone(s["actual_total"])
        self.assertIsNone(s["accuracy"]["daily_mean_error_rate_pct"])
        self.assertEqual(_number("-1.125", 2, signed=True), "-1.13")
        with self.assertRaises(ValueError):
            sheet_values("hainan", ["0"] * 23, ["1"] * 23)
