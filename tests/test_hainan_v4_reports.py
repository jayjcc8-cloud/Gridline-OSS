"""Published Hainan V4 research is readable by the daily-report layer, and only as an aggregate."""

import json
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from src.forecast import algorithm_reports, candidates
from src.markets import LOCAL
from src.modeling import hainan_forward_reports as research
from tests.hainan_models import hainan_forward as study


def curve(factor):
    return [str((hour + 1) * factor) for hour in range(24)]


def official(day, kind, cutoff, frozen_at, lead, methods):
    factors = {"workbench": 1, "priority": 2, "priority_site_g": 3, "layered": 4, "layered_no_state": 5}
    hourly = {method: curve(factors[method]) for method in methods}
    return {
        "day": day, "kind": kind, "cutoff": cutoff, "frozen_at": frozen_at, "lead": lead,
        "gap": 7, "input_revision": 163, "through": "2026-12-19", "roster": 395, "common": 395,
        "coverage": {method: 395 for method in methods}, "zeroed": 17, "month_absent": 6,
        "roster_rule": "delivery_month_absence_v1", "ml_zero": None, "branch": None,
        "primary": False, "status": "pending", "scores": {},
        "hourly": hourly, "totals": {method: str(sum(map(int, values))) for method, values in hourly.items()},
        "algorithm_ids": {
            method: "AF_hainan_" + sha256(f"{day}|{cutoff}|{method}".encode()).hexdigest()
            for method in methods
        },
        "methods": {
            "workbench": "reference_pool_v1", "priority": "hn_weekday_temperature_v1",
            "priority_site_g": "hn_weekday_temperature_v1+hn_site_g_hours_v1", "layered": "hn_layered_v1",
            "layered_no_state": "hn_layered_v1+no_general_state_v1",
        },
        "ml_frozen_at": None, "reference_dates": [], "manual_dates": [], "pool_dates": ["2026-12-12"],
    }


class HainanV4Reports(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / ".local/hainan-forward"
        self.version = "hn_weekday_temperature_v1"
        self.folder = self.home / self.version
        self.folder.mkdir(parents=True)
        self.row = official(
            "2026-12-26", "daily", "2026-12-23T21:00:00+08:00", "2026-12-23T21:24:58+08:00", 3,
            ("workbench", "priority", "priority_site_g", "layered", "layered_no_state"),
        )
        self.enterContext(patch.object(algorithm_reports, "ROOT", self.root))
        self.weather = dict(target=None, observed=None, references=[], retrospective_weight_at=None)
        self.enterContext(patch.object(algorithm_reports, "report_weather_days", return_value=self.weather))
        self.enterContext(patch.object(algorithm_reports.report_notes, "read", return_value={"note": None}))

    def publish(self, rows):
        (self.folder / "report.json").write_text(json.dumps({
            "version": self.version, "checked_at": "2026-12-24T23:00:00+08:00",
            "first_day": "2026-12-22", "day_ahead_from": "2026-12-23", "rows": rows,
        }, ensure_ascii=False), encoding="utf-8")

    def test_catalog_selects_latest_formal_v4_without_exposing_hourly_rows(self):
        older = official("2026-12-26", "daily", "2026-12-22T21:00:00+08:00", "2026-12-22T21:09:00+08:00", 4,
                         ("workbench", "priority", "priority_site_g", "layered", "layered_no_state"))
        later = dict(self.row, cutoff="2026-12-23T21:00:00+08:00")
        early = official("2026-12-25", "daily", "2026-12-22T21:00:00+08:00", "2026-12-22T21:09:00+08:00", 3,
                         ("workbench", "priority"))
        pilot = official("2026-12-26", "pilot", "2026-12-23T09:00:00+08:00", "2026-12-23T09:01:00+08:00", 3,
                         ("workbench", "layered"))
        day_ahead = official("2026-12-25", "day_ahead", "2026-12-24T12:00:00+08:00", "2026-12-24T12:05:00+08:00", 1,
                             ("workbench", "layered"))
        self.publish([pilot, older, early, later, day_ahead])
        catalog = research.catalog(self.home)
        self.assertEqual(set(catalog["names"]), {"workbench", "priority", "priority_site_g", "layered", "layered_no_state", "weekend_state"})
        by_key = {(row["day"], row["kind"], row["cutoff"]): row for row in catalog["rows"]}
        self.assertEqual(len(by_key), 3)
        self.assertNotIn(("2026-12-25", "daily", "2026-12-22T21:00:00+08:00"), by_key)
        self.assertTrue(by_key[("2026-12-26", "daily", "2026-12-23T21:00:00+08:00")]["primary"])
        self.assertFalse(by_key[("2026-12-26", "daily", "2026-12-22T21:00:00+08:00")]["primary"])
        self.assertTrue(by_key[("2026-12-25", "day_ahead", "2026-12-24T12:00:00+08:00")]["primary"])
        self.assertTrue(all(row["source"] == "v4" for row in catalog["rows"]))
        self.assertTrue(all("hourly" not in row and "scores" not in row for row in catalog["rows"]))
        self.assertEqual((catalog["rows"][0]["day"], catalog["rows"][0]["algorithm_ids"]["layered"]),
                         ("2026-12-25", day_ahead["algorithm_ids"]["layered"]))
        self.assertTrue(any(row["algorithm_ids"] == later["algorithm_ids"] for row in catalog["rows"]))

    def test_primary_catalog_exposes_only_aggregate_validation(self):
        method = "weekend_state"
        row = dict(self.row, algorithm_ids={method: self.row["algorithm_ids"]["layered"]},
                   totals={method: "96"}, covered=380, status="incomplete",
                   scores={method: dict(wape="2", gross="8", user_energy="100")})
        self.publish([row])
        entry = research.catalog(self.home)["rows"][0]
        self.assertEqual(entry["validation"], dict(through="2026-12-19", total="96", common=395,
                         covered=380, status="incomplete", wape="2", user_wape="8"))
        self.assertFalse({"scores", "hourly"} & entry.keys())
        row.update(scores={}, status="pending", covered=None)
        self.publish([row])
        self.assertIsNone(research.catalog(self.home)["rows"][0]["validation"]["user_wape"])

    def test_algorithm_catalog_contains_v4_only_for_hainan_retail(self):
        self.publish([self.row])
        result = research.catalog(self.home)
        row, = result["rows"]
        self.assertEqual((row["source"], row["day"]), ("v4", "2026-12-26"))
        self.assertEqual(row["algorithm_ids"], self.row["algorithm_ids"])
        self.assertEqual(result["names"]["layered"], "V4 综合分层")
        self.assertEqual(result["names"]["weekend_state"], "海南分层选日")
        for identifier in row["algorithm_ids"].values():
            archive, _, _ = algorithm_reports._lookup(identifier)
            self.assertEqual((archive["market"], archive["portfolio"]), ("hainan", "海南零售"))

    def test_v4_forecast_and_review_read_from_its_published_row(self):
        self.publish([self.row])
        identifier = self.row["algorithm_ids"]["layered"]
        archive, row, method = algorithm_reports._lookup(identifier)
        self.assertEqual((archive["source"], method), ("v4", "layered"))
        report = algorithm_reports.daily(None, identifier, "forecast")
        self.assertEqual(report["source"], "v4")
        self.assertEqual((report["method"], report["name"], report["method_version"]),
                         ("layered", "V4 综合分层", "hn_layered_v1"))
        self.assertEqual(report["total_mwh"], self.row["totals"]["layered"])
        self.assertEqual(report["forecast"], self.row["hourly"]["layered"])
        self.assertEqual(set(report["peers"]), {"workbench", "priority", "priority_site_g", "layered_no_state"})
        self.assertEqual(report["peers"]["workbench"]["name"], "V1 工作台")
        self.assertIsNone(report["settled"])
        self.assertEqual(report["note_model"]["sections"][0]["label"], "预测依据")
        self.assertIn("V4 综合分层", algorithm_reports.csv_text(report))
        pending = algorithm_reports.daily(None, identifier, "review")
        self.assertIsNone(pending["settled"])
        self.assertEqual(pending["status"], "pending")

        points = [{"hour": h, "predicted_mwh": "10", "actual_mwh": "11", "error_mwh": "-1"} for h in range(24)]
        scored = dict(self.row, status="scored", revision=164, covered=395,
                      scores={"layered": {"hours": points, "wape": "9.09"}})
        self.publish([scored])
        review = algorithm_reports.daily(None, identifier, "review")
        settled = review["settled"]
        self.assertEqual((settled["users"], settled["total_forecast_mwh"], settled["total_actual_mwh"],
                          settled["total_error_mwh"]), (395, "240", "264", "-24"))
        self.assertEqual(review["settlement_revision"], 164)
        self.assertEqual(algorithm_reports.note_key(identifier, "review", 164),
                         "algorithm|" + identifier + "|review|164")
        self.assertIn("V4 综合分层", algorithm_reports.csv_text(review))

    def test_unknown_or_corrupt_research_is_not_mistaken_for_standard_evidence(self):
        self.publish([self.row])
        with self.assertRaises(candidates.VersionNotFound):
            algorithm_reports.daily(None, "AF_hainan_" + "0" * 64, "forecast")
        (self.folder / "report.json").write_text("{", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "V4 研究日报暂不可读"):
            algorithm_reports._lookup(self.row["algorithm_ids"]["layered"])

    def test_bad_hainan_report_cannot_affect_other_markets_or_invalid_ids(self):
        (self.folder / "report.json").write_text("{", encoding="utf-8")
        for identifier in ("AF_guangdong_" + "0" * 64, "invalid"):
            with self.subTest(identifier=identifier), self.assertRaises(candidates.VersionNotFound):
                algorithm_reports._lookup(identifier)

    def test_only_the_hainan_main_sheet_gets_the_forecast_time_event_summary(self):
        method = study.PRIMARY
        brief = {"title": "节后首日 · 工况待核 1 户", "lines": ["核对复工班次。"]}
        preview = dict(self.row, kind="preview", cutoff=datetime(2026, 12, 24, 9, 25, tzinfo=LOCAL),
                       event_details={"name": "仅本机查看"}, event_review=dict(brief, users=["仅本机查看"]))
        for key, value in (("hourly", curve(6)), ("totals", "1800"), ("coverage", 395),
                           ("methods", study.hainan_behavior.VERSION)):
            preview[key] = {**preview[key], method: value}
        saved = study.publish_report_snapshot(self.folder, preview, datetime(2026, 12, 24, 9, 30, tzinfo=LOCAL))
        path = self.folder / "report-snapshots" / f"{saved['id']}.json"
        self.assertNotIn("仅本机查看", path.read_text())
        catalog = research.catalog(self.home)
        self.assertNotIn("event_review", str(catalog))
        ids = catalog["rows"][0]["algorithm_ids"]
        for kind in ("forecast", "review"):
            report = algorithm_reports.daily(None, ids[method], kind)
            self.assertEqual(report["event_review"], brief)
            self.assertNotIn("仅本机查看", str(report))
            self.assertNotIn("event_review", algorithm_reports.daily(None, ids["layered"], kind))
            self.assertNotIn(brief["title"], algorithm_reports.csv_text(report))
        bad = research.event_summary({"event_review": {"title": "x", "lines": [{"user": "a"}]}})
        self.assertEqual(bad["title"], "事件复核不可用")

    def test_explicit_preview_snapshot_becomes_the_primary_draft_without_touching_validation(self):
        self.publish([self.row])
        preview = dict(self.row, kind="preview", day=date(2026, 12, 26),
                       cutoff=datetime(2026, 12, 24, 9, 25, tzinfo=LOCAL))
        now = datetime(2026, 12, 24, 9, 30, tzinfo=LOCAL)
        saved = study.publish_report_snapshot(self.folder, preview, now)
        self.assertTrue((self.folder / "report-snapshots" / f"{saved['id']}.json").is_file())
        catalog = research.catalog(self.home)
        rows = [row for row in catalog["rows"] if row["day"] == "2026-12-26"]
        self.assertEqual({row["kind"] for row in rows}, {"daily", "preview"})
        primary = next(row for row in rows if row["primary"])
        self.assertEqual(primary["kind"], "preview")
        self.assertEqual(rows[0 if catalog["rows"][0]["day"] == "2026-12-26" else -1], primary)
        identifier = primary["algorithm_ids"]["layered"]
        self.assertEqual(algorithm_reports._lookup(identifier)[1]["kind"], "preview")
        report = algorithm_reports.daily(None, identifier, "forecast")
        self.assertEqual((report["source"], report["kind"], report["name"]),
                         ("v4", "preview", "V4 综合分层"))
        self.assertEqual(report["total_mwh"], self.row["totals"]["layered"])
        self.assertIn("V4 研究试算（未采用）", algorithm_reports.csv_text(report))
        self.assertTrue(any("未写入留样" in section["draft"]
                            for section in report["note_model"]["sections"] if "draft" in section))
        with self.assertRaisesRegex(ValueError, "交付日前"):
            study.publish_report_snapshot(self.folder, preview, datetime(2026, 12, 26, 9, tzinfo=LOCAL))
        with patch.object(algorithm_reports.report_notes, "read", return_value={"note": "人工预测说明"}):
            identified = algorithm_reports.daily(None, identifier, "forecast")
            self.assertEqual(identified["note"], "人工预测说明")


if __name__ == "__main__":
    main = __import__("unittest").main
    main()
