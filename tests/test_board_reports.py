"""Exercise daily report and period writes only on temporary reports and a disposable database."""

from contextlib import redirect_stdout
from datetime import date
from io import StringIO
import json
from unittest.mock import patch

from src import cli
from src.forecast import report_notes, periods, board_reports, schedule
from tests.daily_fixture import DailyArchiveFixture


class BoardReports(DailyArchiveFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(board_reports, "local_connection", return_value=self.dsn))
        self.enterContext(patch.object(board_reports, "ROOT", self.workspace))
        self.enterContext(patch.object(board_reports, "HOME", self.local / "board"))

    def read(self, kind, *, day=None, portfolio=None):
        return board_reports.read("hainan", kind, day, portfolio)

    def save(self, command):
        return board_reports.edit(board_reports.Edit(**command))

    def command(self, sheet, **updates):
        return {"market": "hainan", "kind": sheet["kind"], "day": sheet["date"], "portfolio": self.portfolio,
                "text": sheet["text"], "expected": sheet["expected"], **updates}

    def test_receipts_and_commentary_are_pinned_to_one_day_and_one_document(self):
        _, tomorrow, yesterday = self.deliver_six()
        forecast, review = self.read("forecast"), self.read("review")
        self.assertEqual((forecast["date"], forecast["candidate_id"]), ("2026-12-04", tomorrow))
        self.assertEqual((review["date"], review["candidate_id"]), ("2026-12-03", yesterday))
        self.assertEqual(review["actual"], ["1"] * 24)
        self.assertIn("12月1日", forecast["text"])
        self.assertIn("12月1日", review["text"])
        self.assertEqual((review["forecast_total"], review["actual_total"], review["net"]), ("24", "24", "0"))
        with self.assertRaises(LookupError):
            self.read("review", day=date(2026, 12, 4))
        with self.assertRaises(LookupError):
            self.read("forecast", portfolio="wrong")
        with self.assertRaises(report_notes.NoteChanged):
            self.save(self.command(review, kind="forecast"))
        with self.assertRaises(report_notes.NoteChanged):
            self.save(self.command(review, text="未保存的文字", confirm=True))
        with self.assertRaises(ValueError):
            self.save(self.command(review, confirm="false"))
        self.assertFalse(self.read("review")["revised"])
        saved = self.save(self.command(review, text="当天各时段实绩与预测一致。"))
        self.assertFalse(saved["confirmed_at"])
        self.assertNotEqual(saved["expected"], review["expected"])
        with self.assertRaises(report_notes.NoteChanged):
            self.save(self.command(review, confirm=True))
        approved = self.save(self.command(saved, confirm=True))
        self.assertTrue(approved["confirmed_at"])
        self.assertEqual(self.read("review"), approved)
        with self.assertRaises(report_notes.NoteChanged):
            self.save(self.command(approved, text="不能覆盖"))
        self.assertEqual(self.read("forecast"), forecast)
        self.assertEqual(self.read("review"), approved)
        with patch.object(schedule, "request_id", return_value="wrong"):
            with self.assertRaises(ValueError):
                self.read("forecast")

    def test_cli_matches_pinned_report_and_preserves_archive_approval(self):
        self.deliver_six()
        original = self.read("review")

        def invoke(action, record=None, code=0):
            args = ["report", action, "--market", "hainan", "--portfolio", self.portfolio, "--kind", "review",
                    "--date", original["date"]]
            with redirect_stdout(StringIO()) as out, patch("sys.stdin", StringIO(json.dumps(record))):
                self.assertEqual(cli.main(args), code)
                return json.loads(out.getvalue())

        self.assertEqual(invoke("status")["sheet"], original)
        draft = dict(expected=original["expected"], text="核对过的同一版本。")
        saved = invoke("draft", draft)["sheet"]
        self.assertEqual(saved, self.read("review"))
        self.assertEqual(invoke("confirm", draft, 2)["errors"], ["refresh_board_sheet"])
        approved = invoke("confirm", dict(draft, expected=saved["expected"]))
        self.assertEqual(approved["basis"], "board")
        self.assertTrue(approved["sheet"]["confirmed_at"])
        self.assertEqual(self.read("review"), approved["sheet"])
        self.assertFalse((self.local / "daily-reports").exists())

    def test_historical_rounding_missing_values_and_new_revision(self):
        self.deliver_six()
        path = board_reports.HOME / "hainan" / "2026-12-03.json"
        path.parent.mkdir(parents=True)
        raw = dict(date="2026-12-03", market="hainan", portfolio=self.portfolio, text="原表分析", source="原表",
                   forecast=["2"] * 24, actual=["0"] + ["1"] * 23)
        path.write_text(json.dumps(raw))
        sheet = self.read("review")
        self.assertTrue(sheet["historical"])
        self.assertEqual(sheet, self.read("review", day=date(2026, 12, 3)))
        self.assertEqual((sheet["actual_total"], sheet["net"]), ("23", "25"))
        self.assertEqual(sheet["accuracy"]["eligible_hours"], 23)
        self.assertIsNone(sheet["accuracy"]["hourly_error_rates_pct"][0])
        self.assertIsNone(sheet["accuracy"]["daily_mean_error_rate_pct"])
        with self.assertRaises(report_notes.NoteChanged):
            self.save(self.command(sheet, confirm=True))
        change = self.save(self.command(sheet, text="保留原表，修订分析。"))
        approved = self.save(self.command(change, confirm=True))
        self.assertEqual(json.loads(path.read_text()), raw)
        path.write_text(json.dumps(raw | {"actual": ["1"] * 24}))
        newer = self.read("review")
        self.assertNotEqual(newer["version"], approved["version"])
        self.assertIsNone(newer["confirmed_at"])
        self.assertEqual(newer["text"], raw["text"])
        with self.assertRaises(report_notes.NoteChanged):
            self.save(self.command(change, confirm=True))
        path.write_text(json.dumps(raw | {"actual": [None] + ["1"] * 23}))
        with self.assertRaises(ValueError):
            self.read("review")
        path.write_text(json.dumps(raw))
        self.assertEqual(self.read("review"), approved)

    def test_adjustments_create_a_child_and_leave_scheduled_data_intact(self):
        self.deliver_six()
        period, = periods.list_periods(self.dsn)
        parent = period["period_id"]
        before = periods.read(self.dsn, parent)
        forecast = self.read("forecast")

        def invoke(name, version, *extra, code=0):
            with (patch("src.local_db.local_connection", return_value=self.dsn),
                  patch("src.runtime.ROOT", self.workspace), redirect_stdout(StringIO()) as out):
                result = cli.main([name, "--period-id", version, "--date", "2026-12-04", *extra])
            self.assertEqual(result, code, out.getvalue())
            return json.loads(out.getvalue())

        def read(version):
            return invoke("period-day", version)

        def adjust(command, *, code=0):
            path = self.workspace / "change.json"
            path.write_text(json.dumps(command), encoding="utf-8")
            return invoke("period-adjust", parent, "--file", str(path), code=code)

        original = read(parent)
        self.assertEqual(original["period_id"], parent)
        command = dict(user_code="A", values=["2"] * 24, actor="值班", reason="复核", source="合成通知")
        for bad in ({"values": ["1"] * 23}, {"user_code": "unknown"}, {"values": [0] * 24}, {"extra": 1}):
            self.assertEqual(adjust(command | bad, code=2)["errors"], ["invalid_operation_input"])
        self.assertEqual(read(parent)["children"], [])
        child = adjust(command)["period_id"]
        self.assertNotEqual(child, parent)
        self.assertEqual(adjust(command)["period_id"], child)
        adjusted = read(child)
        self.assertEqual(adjusted["users"][0]["final"], command["values"])
        self.assertEqual(adjusted["users"][0]["adjustment"], {k: command[k] for k in ("actor", "source", "reason")})
        self.assertEqual(adjusted["parent_period_id"], parent)
        self.assertEqual(adjusted["children"], [])
        reopened = read(parent)
        self.assertEqual([row["id"] for row in reopened.pop("children")], [child])
        self.assertEqual(original.pop("children"), [])
        self.assertEqual(reopened, original)
        self.assertEqual(periods.read(self.dsn, parent), before)
        self.assertEqual(self.read("forecast"), forecast)
        for version in (child, parent):
            other_day = periods.day_detail(self.dsn, version, date(2026, 12, 5))
            self.assertEqual(other_day["total_mwh"], "24")
