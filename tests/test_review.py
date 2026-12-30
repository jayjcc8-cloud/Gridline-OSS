"""Settlement and report acceptance for the two-user example in the design document."""

import csv
import gzip
import io
import json
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from tests.db_fixture import temporary_database

from src.forecast import candidates, daily_reports, decisions, inputs, report_notes
from src.forecast.report_csv import focus_csv_text, review_csv_text
from src.forecast.review import default_review_candidate, hourly_accuracy, review, save_review_note, write_weather_selection
from src.local_db import ROOT
from src.markets.guangdong import store

DAY = date(2026, 11, 27)


class WeatherReportTest(unittest.TestCase):
    def test_archived_report_uses_only_complete_runs_released_before_cutoff(self):
        from src.markets.guangdong.report_runs import archived_report_forecast
        from src.markets.guangdong.weather_weights import published_weights

        cutoff = datetime.fromisoformat("2026-11-26T02:00:00+00:00")
        weights = published_weights(cutoff)
        units = {"temperature_2m": "°C", "apparent_temperature": "°C", "relative_humidity_2m": "%",
                 "precipitation": "mm", "shortwave_radiation": "W/m²"}
        city = {"utc_offset_seconds": 28800, "hourly_units": units, "hourly": {
            "time": [f"{DAY}T{h:02}:00" for h in range(24)], **{field: [10] * 24 for field in units}}}
        prefix = "https://noaa-gfs-bdp-pds.s3.amazonaws.com/gfs.20261125/18/atmos/gfs.t18z.pgrb2.0p25.f"
        run = {"model_id": "gfs_global", "delivery_date": str(DAY), "issued_at": "2026-11-25T18:00:00+00:00",
               "retrieved_at": "2026-12-03T02:00:00+00:00", "source_url": "https://single-runs-api.open-meteo.com/v1/forecast",
               "cities": dict.fromkeys(weights["cities"], city),
               "upstream_files": [{"url": prefix + f"{lead:03}", "last_modified": cutoff.isoformat()}
                                  for lead in range(21, 46)]}
        with TemporaryDirectory() as name:
            root = Path(name)
            (root / str(DAY)).mkdir()
            path = root / str(DAY) / "20261125T18Z.json.gz"
            def write():
                with gzip.open(path, "wt") as stream:
                    json.dump(run, stream)
            write()
            self.assertIsNone(archived_report_forecast(DAY, cutoff - timedelta(seconds=1), weights, root))
            profile = archived_report_forecast(DAY, cutoff, weights, root)
            self.assertTrue(profile["historical_backfill"])
            self.assertEqual((profile["source_version"], profile["retrieved_at"]),
                             ("open-meteo-single-runs-gfs_global-20261125T18", run["retrieved_at"]))
            self.assertEqual(set(profile["field_hours"].values()), {24})
            city["hourly"]["temperature_2m"][0] = None
            write()
            self.assertIsNone(archived_report_forecast(DAY, cutoff, weights, root))
            city["hourly"]["temperature_2m"][0] = 10
            run["upstream_files"].pop()
            write()
            self.assertIsNone(archived_report_forecast(DAY, cutoff, weights, root))

    def test_daily_weather_summarizes_all_report_fields(self):
        from src.forecast.report_context import _daily_weather

        fields = ("temperature_c", "apparent_temperature_c", "relative_humidity_pct",
                  "shortwave_radiation_w_m2")
        hours = [{"hour": hour, **{field: "10" for field in fields}, "precipitation_mm": "2"}
                 for hour in range(24)]
        profile = {"status": "available", "reason": None, "model": "ERA5", "source_version": "v1",
                   "available_at": "2026-11-25T01:00:00+00:00", "availability_basis": "测试",
                   "field_hours": {**{field: 24 for field in fields}, "precipitation_mm": 24},
                   "hours": hours}
        weather = _daily_weather(profile, {"version": "w1", "basis": "published_city_consumption"}, "wv")
        self.assertEqual((weather["temperature_c"], weather["apparent_temperature_c"],
                          weather["relative_humidity_pct"], weather["shortwave_radiation_w_m2"],
                          weather["precipitation_mm"], weather["radiation_mj_m2"]),
                         ("10", "10", "10", "10", "48", "0.864"))
        self.assertEqual((weather["source"], weather["weight_version"]), ("ERA5", "w1"))
        missing = _daily_weather({"status": "missing", "reason": "无批次", "field_hours": {}, "hours": []},
                                 None, None)
        self.assertEqual(missing["status"], "missing")
        self.assertIsNone(missing["temperature_c"])

        hours[7]["temperature_c"] = None
        profile["field_hours"]["temperature_c"] = 23
        profile["hours"].reverse()
        partial = _daily_weather(profile, {}, None)
        self.assertIsNone(partial["temperature_c"])
        self.assertIsNone(partial["hours"][7]["temperature_c"])
        self.assertEqual(partial["hours"][7]["precipitation_mm"], "2")
        self.assertEqual(partial["hours"][8]["temperature_c"], "10")

    def test_hourly_report_only_supplements_the_frozen_batch(self):
        from src.forecast.report_context import _daily_weather, _merge_weather
        from src.forecast.report_weather import report_weather

        target = {"date": "2026-11-25", "model": "grid", "source_version": "v1",
                  "available_at": "2026-11-24T00:00:00Z",
                  "hours": [{"hour": h, "temperature_c": str(h)} for h in reversed(range(24))]}
        frozen = report_weather({"target": target}, target["date"])
        archive = _daily_weather(dict(target, hours=[{"hour": h, "temperature_c": "9",
                                                      "relative_humidity_pct": "61"} for h in range(24)]), {}, None)
        same = _merge_weather(archive, frozen)["hours"][8]
        self.assertEqual((same["hour"], same["temperature_c"], same["relative_humidity_pct"]), (8, "8", "61"))
        other = _merge_weather(dict(archive, source_version="v2"), frozen)["hours"][8]
        self.assertEqual(other, {"hour": 8, "temperature_c": "8"})

    def test_public_weights_unavailable_at_cutoff(self):
        output = io.StringIO()
        write_weather_selection(csv.writer(output), {"day_type": "工", "weather_selection": {
            "status": "missing_weights", "reason": "资料公布日晚于预测截止", "selected_dates": [],
            "weights": {"basis": "published_city_consumption", "available_at": "2024-01-01T00:00:00+08:00"},
        }})
        rows = list(csv.reader(io.StringIO(output.getvalue())))
        self.assertIn(["城市权重口径", "公开各市用电量（试算）"], rows)
        self.assertIn(["气象选样状态", "missing_weights", "资料公布日晚于预测截止"], rows)
        self.assertNotIn("城市权重来源", [row[0] for row in rows])

    def test_weather_fields_cannot_be_filled_from_a_different_vintage(self):
        from src.forecast.report_context import _daily_weather, _merge_weather

        saved = {"temperature_c":"20", "source":"grid", "source_version":"v1", "available_at":"2026-11-25T09:00:00Z"}
        archive = dict(saved, temperature_c="21", relative_humidity_pct="80")
        merged = _merge_weather(archive, saved)
        self.assertEqual((merged["temperature_c"], merged["relative_humidity_pct"]), ("20", "80"))
        different = _merge_weather(dict(archive, available_at="2026-11-25T16:00:00Z"), saved)
        self.assertEqual(different["status"], "partial")
        self.assertNotIn("relative_humidity_pct", different)
        duplicate = _daily_weather({"status":"available", "field_hours":{"temperature_c":24},
                                    "hours":[{"hour":0,"temperature_c":"19"}]*24}, {}, None)
        self.assertEqual((duplicate["status"], duplicate["temperature_c"]), ("missing", None))


class AccuracyTest(unittest.TestCase):
    def test_provisional_differences_use_raw_subtotals_and_require_readings(self):
        from src.forecast.review import _file_comparison

        forecast = candidate()
        forecast["users"] = [{"user_code": "甲", "values": ["122.52125"] * 24},
                             {"user_code": "乙", "values": ["0"] * 24}]
        row = {"user_code": "甲", "record_status": "VALID", "amounts": [Decimal("124.23551")] * 24}
        curve = _file_comparison(forecast, [row], "portfolio")["curve"]
        self.assertEqual(curve["provisional_error"], ["-1.71426"] * 24)
        self.assertEqual(Decimal(curve["provisional_total_error_mwh"]), Decimal("-1.71426") * 24)
        expected_rate = Decimal("171.426") / Decimal("124.23551")
        self.assertEqual(curve["provisional_error_rates_pct"], [str(expected_rate)] * 24)
        self.assertAlmostEqual(Decimal(curve["provisional_total_error_rate_pct"]), expected_rate, places=24)
        self.assertIsNone(curve["total_error_mwh"])
        self.assertIsNone(curve["total_error_rate_pct"])
        self.assertEqual(curve["accuracy"]["error_hours"], 0)
        row["amounts"][1] = Decimal(0)
        curve = _file_comparison(forecast, [row], "portfolio")["curve"]
        self.assertIsNotNone(curve["provisional_total_error_mwh"])
        self.assertIsNone(curve["provisional_error_rates_pct"][1])
        self.assertIsNone(curve["provisional_total_error_rate_pct"])
        row["amounts"][:2] = [None, Decimal(0)]
        curve = _file_comparison(forecast, [row], "portfolio")["curve"]
        self.assertEqual(curve["provisional_error"][:2], [None, "122.52125"])
        self.assertIsNone(curve["provisional_total_error_mwh"])
        empty = _file_comparison(forecast, [], "portfolio")["curve"]
        self.assertEqual(empty["provisional_error"], [None] * 24)
        self.assertIsNone(empty["provisional_total_error_mwh"])
        forecast["users"][0]["values"][:4] = ["95", "105.001", "90", "89.999"]
        row["amounts"] = [Decimal(100)] * 24
        curve = _file_comparison(forecast, [row], "portfolio")["curve"]
        self.assertEqual(curve["provisional_bands"][:4], ["within_5", "within_10", "within_10", "over_10"])
        self.assertEqual(curve["accuracy"]["hourly_bands"], [None] * 24)

    def test_daily_row_uses_totals_and_keeps_hourly_averages_separate(self):
        from src.forecast.review import _file_comparison

        forecast = candidate()
        user = forecast["users"][0]
        forecast["users"] = [user]
        user["values"] = ["14", "14", "6"] + ["10"] * 21
        row = {"user_code": user["user_code"], "record_status": "VALID", "amounts": [Decimal("10")] * 24}
        curve = _file_comparison(forecast, [row])["curve"]
        self.assertEqual((curve["total_forecast_mwh"], curve["total_actual_mwh"], curve["total_error_mwh"]),
                         ("244", "240", "4"))
        self.assertEqual(curve["provisional_error"], [None] * 24)
        self.assertIsNone(curve["provisional_total_error_mwh"])
        self.assertEqual(Decimal(curve["total_error_rate_pct"]), 5)
        self.assertEqual(Decimal(curve["accuracy"]["mean_absolute_error_mwh"]), Decimal("0.5"))
        self.assertEqual(Decimal(curve["accuracy"]["mean_error_mwh"]), Decimal(4) / 24)
        self.assertEqual(Decimal(curve["accuracy"]["mean_error_rate_pct"]), 5)

        row["amounts"][0] = Decimal(0)
        curve = _file_comparison(forecast, [row])["curve"]
        self.assertEqual((curve["total_error_mwh"], curve["total_error_rate_pct"], curve["accuracy"]["eligible_hours"]),
                         ("14", None, 23))
        row["amounts"] = [Decimal(0)] * 24
        curve = _file_comparison(forecast, [row])["curve"]
        self.assertEqual((curve["total_error_mwh"], curve["total_error_rate_pct"]), ("244", None))
        user["values"][0] = None
        curve = _file_comparison(forecast, [row])["curve"]
        self.assertEqual((curve["total_forecast_mwh"], curve["total_error_mwh"], curve["total_error_rate_pct"]), (None, None, None))
        self.assertEqual(curve["accuracy"]["error_hours"], 23)

    def test_partial_meter_curves_preserve_the_other_measured_hours_in_the_file(self):
        from src.markets import settlement_day_totals

        day = settlement_day_totals([
            {"record_status": "VALID", "amounts": [Decimal(2)] * 24},
            {"record_status": "PARTIAL", "amounts": [None] + [Decimal(0)] + [Decimal(1)] * 22},
        ])
        self.assertEqual((day["status"], day["observed_mwh"], day["total_mwh"]), ("partial", "70", None))
        self.assertEqual([(h["users"], h["mwh"]) for h in day["hours"][:3]], [(1,"2"), (2,"2"), (2,"3")])
    def test_report_cells_round_decimal_ties_and_only_after_aggregation(self):
        from src.amounts import display_mwh, exact_sum

        for value, expected in [(None, None), ("0", "0.000"), ("-0.00049", "0.000"),
                                ("9.9995", "10.000"), ("-1.2345", "-1.235"),
                                ("1.23449999999999999999", "1.234")]:
            self.assertEqual(display_mwh(value), expected)
        self.assertEqual(display_mwh(exact_sum(["0.0004", "0.0004"])), "0.001")

    def test_focus_lists_each_user_once_and_only_ranks_abnormal_hours(self):
        from src.forecast.review import rank_focus_users

        curves = {
            "zero": ([14, 0], [0, 0]), "repeat": ([8, 62], [20, 50]),
            "large": ([910, 2], [1000, 8]), "boundary": ([90, 17], [100, None]),
            "absent": ([8, None], [None, 7]), "zero-pair": ([0, None], [0, None]),
            "C": ([1, 10], [10, 10]), "B": ([1, 10], [10, 10]), "D": ([2, 10], [10, 10]),
        }
        result = rank_focus_users({k:v[0] for k,v in curves.items()}, {k:v[1] for k,v in curves.items()})
        self.assertEqual(result["comparable_users"], 8)
        self.assertEqual([(r["user_code"], r["hour"], r["error_mwh"]) for r in result["users"]],
                         [("zero", 0, "14"), ("repeat", 0, "-12"), ("B", 0, "-9"), ("C", 0, "-9"), ("D", 0, "-8")])
        self.assertEqual(rank_focus_users({"exact":[90, 110, 0]}, {"exact":[100, 100, 0]})["users"], [])
        self.assertEqual(rank_focus_users({"near":["0.89996"]}, {"near":["1.000"]})["users"][0]["error_mwh"], "-0.10004")

    def test_focus_and_hourly_bands_use_unrounded_source_amounts(self):
        from src.amounts import exact_difference
        from src.forecast.review import rank_focus_users

        above = "110.0000000000000000000000000000000000000001"
        below = "-89.9999999999999999999999999999999999999999"
        forecast = {"high": [above], "low": [below], "exact": [-110], "zero": ["-0.000"]}
        actuals = {"high": [100], "low": [-100], "exact": [-100], "zero": [0]}
        with localcontext() as ctx:
            ctx.prec = 6
            ranks = rank_focus_users(forecast, actuals)
            points = [{"actual_mwh": actuals[code][0],
                       "error": exact_difference(Decimal(values[0]), Decimal(actuals[code][0]))}
                      for code, values in forecast.items()]
            self.assertEqual([r["user_code"] for r in ranks["users"]], ["high", "low"])
            self.assertEqual(hourly_accuracy(points, False, "error")["hourly_bands"],
                             ["over_10", "over_10", "within_10", None])
            self.assertEqual(str(points[-1]["error"]), "0.000")

    def test_contributor_ranking_includes_both_directions_and_counts_the_entire_cohort(self):
        from src.forecast.review import hourly_attribution

        errors = dict(zip("ABCDEFGHIZ", [5, 5, 4, 1, -2, -2, -2, -8, 0, 99], strict=True))
        forecast = {"hours": [{"hour": 0}], "users": [
            {"user_code": code, "values": ["10"], "reference_dates": []} for code in reversed(errors)]}
        actuals = {code: [str(10+delta)] for code, delta in errors.items()}
        hour = hourly_attribution(forecast, actuals, model_codes=set(errors)-{"Z"})[0]
        self.assertEqual((hour["under_users"], hour["over_users"], hour["equal_users"], hour["excluded_users"]),
                         (4, 4, 1, 1))
        self.assertEqual((hour["under_mwh"], hour["over_mwh"], hour["error_mwh"]), ("-15", "14", "-1"))
        self.assertEqual([u["user_code"] for u in hour["contributors"]], list("ABCHEF"))

    def test_hourly_absolute_percentage_excludes_missing_and_zero_actuals(self):
        hours = [{"actual_mwh": actual, "adopted_error_mwh": error}
                 for actual, error in [("100", "-5"), ("100", "10"), ("-100", "-15"),
                                       ("100", "0"), ("0", "10"), (None, None)]]
        partial = hourly_accuracy(hours, False)
        self.assertEqual((partial["eligible_hours"], partial["within_5_hours"], partial["within_10_hours"]),
                         (4, 2, 3))
        self.assertEqual(partial["hourly_error_rates_pct"], ["5", "10", "15", "0", None, None])
        self.assertEqual(partial["hourly_bands"], ["within_5", "within_10", "over_10", "within_5", None, None])
        self.assertEqual((partial["error_hours"], partial["mean_error_mwh"], partial["mean_error_rate_pct"]),
                         (5, "0", "7.5"))
        self.assertEqual((partial["within_5_pct"], partial["within_10_pct"]), ("50", "75"))
        self.assertIsNone(partial["daily_mean_error_rate_pct"])
        self.assertIsNone(hourly_accuracy(hours[:-1], True)["daily_mean_error_rate_pct"])
        self.assertIsNone(hourly_accuracy([hours[-2]], True)["daily_mean_error_rate_pct"])
        self.assertIsNone(hourly_accuracy([hours[-1]], False)["mean_error_mwh"])
        close = [{"actual_mwh": "1", "adopted_error_mwh": delta}
                 for delta in ("0.05", "-0.05000000000000000000000000000001", "0.1", "-0.100001")]
        self.assertEqual(hourly_accuracy(close, True)["hourly_bands"], ["within_5", "within_10", "within_10", "over_10"])


def candidate():
    start = datetime.fromisoformat("2026-11-27T00:00:00+08:00")
    hours = [
        {
            "hour": h,
            "interval_start": (start + timedelta(hours=h)).isoformat(),
            "interval_end": (start + timedelta(hours=h + 1)).isoformat(),
        }
        for h in range(24)
    ]
    users = []
    for code, base, modified in (
        ("甲", "4", {14: "10", 15: "12", 18: "8"}),
        ("乙", "6", {14: "20", 15: "18", 18: "17"}),
    ):
        users.append(
            {
                "user_code": code,
                "meter_scope": "settlement_user",
                "values": [modified.get(h, base) for h in range(24)],
                "gap": None,
                "reference_dates": ["2026-11-20"],
            }
        )
    return {
        "market": "guangdong",
        "portfolio": "测试组合",
        "delivery_date": DAY.isoformat(),
        "roster_version": "R1",
        "scope": "sample",
        "adoptable": False,
        "unit": "MWh",
        "method": "测试方法",
        "cutoff": "2026-11-26T10:00:00+08:00",
        "input": {"meter_scope": "settlement_user"},
        "hours": hours,
        "users": users,
        "settlement_revision": 1,
    }


class AdoptionReviewTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = cls.enterClassContext(temporary_database("review"))
        with psycopg.connect(cls.dsn) as c:
            c.execute((ROOT / "src/forecast/candidates.sql").read_text())
            c.execute("INSERT INTO forecast.candidates VALUES ('C1',now(),%s)", (Jsonb(candidate()),))
            c.execute((ROOT / "src/markets/guangdong/schema.sql").read_text())
            c.execute("""INSERT INTO semantics_confirmations(confirmation_id,status,interval_semantics,unit)
                VALUES ('test','APPLIED','HOUR_STARTING','MWh')""")
            for revision in range(1, 5):
                snapshot = f"S{revision}"
                c.execute(
                    """INSERT INTO archive_snapshots(snapshot_id, ingested_at, summary)
                    VALUES (%s,now(),'{}')""",
                    (snapshot,),
                )
                c.execute("INSERT INTO settlement_batches VALUES (%s,%s)", (snapshot, revision))
            for code in ("甲", "乙", "范围外"):
                c.execute(
                    "INSERT INTO settlement_day_versions VALUES (%s,%s,2,NULL,'VALID',NULL,'{}')", (code, DAY)
                )
            a = [4] * 24
            a[14], a[15], a[18] = 8, 11, 9
            c.execute("INSERT INTO settlement_curve_versions VALUES ('甲',%s,2,NULL,%s)", (DAY, a))
            c.execute(
                "INSERT INTO settlement_curve_versions VALUES ('范围外',%s,2,NULL,%s)", (DAY, [99] * 24)
            )
            for revision, next_revision, value in [(2, 3, None), (3, 4, 15), (4, None, 14)]:
                b = [6] * 24
                b[14], b[15], b[18] = 20, 19, value
                c.execute(
                    "INSERT INTO settlement_curve_versions VALUES ('乙',%s,%s,%s,%s)",
                    (DAY, revision, next_revision, b),
                )
        decisions.edit(
            cls.dsn,
            "C1",
            expected_revision=0,
            request_id="edit",
            actor="值班员",
            reason="临时检修",
            source="=1+2",
            items=[
                {"kind": "user_target", "hour": 14, "user_code": "甲", "value": "7"},
                {"kind": "user_target", "hour": 18, "user_code": "甲", "value": "9"},
                {"kind": "group_delta", "hour": 18, "value": "-3"},
            ],
        )
        cls.adopted = decisions.confirm(
            cls.dsn, "C1", expected_revision=1, expected_current=None, request_id="confirm", actor="值班员"
        )

    def test_portfolio_reports_use_frozen_members_and_keep_file_comparison_separate(self):
        adoption = {"adoption_id": self.adopted["adoption_id"]}
        trial = decisions.current_adoption(self.dsn, "guangdong", "测试组合", DAY, "trial")
        self.assertEqual(
            daily_reports.review_report(self.dsn, trial, 3, actual_scope="portfolio")["curve"]["total_actual_mwh"],
            "292",
        )
        self.assertEqual(
            daily_reports.review_report(self.dsn, trial, 3, actual_scope="file")["curve"]["total_actual_mwh"],
            "2668",
        )
        for version in ({"candidate_id": "C1"}, adoption):
            if "candidate_id" in version:
                def load(revision=3, **options):
                    return daily_reports.candidate_review_report(
                        self.dsn, version["candidate_id"], revision, **options
                    )
            else:
                def load(revision=3, **options):
                    return daily_reports.review_report(self.dsn, version["adoption_id"], revision, **options)
            whole = load()
            self.assertEqual(whole["curve"]["total_actual_mwh"], "2668")
            for focus in (False, True):
                report = load(actual_scope="portfolio", focus=focus)
                self.assertEqual(report["curve"]["total_actual_mwh"], "292")
                self.assertEqual(report["participants"]["settlement_users"], 2)
                self.assertEqual(report["participants"]["only_settlement"], [])
                self.assertNotEqual(report["review_id"], whole["review_id"])
                exported = focus_csv_text(report) if focus else review_csv_text(report)
                self.assertIn("本盘冻结名单", exported)
                self.assertNotIn("2376.000", exported)
            partial = load(2, actual_scope="portfolio")
            self.assertEqual(partial["summary"]["complete_hours"], 23)
            self.assertIsNone(partial["hours"][18]["error_mwh"])
            self.assertIsNone(partial["summary"]["actual_mwh"])
            self.assertEqual(load()["curve"], whole["curve"])
            scoped = load(actual_scope="portfolio")
            saved = report_notes.save(self.dsn, scoped["review_id"], "本盘核对", expected="")
            self.assertEqual(saved["note"], "本盘核对")
            self.assertEqual(load(actual_scope="portfolio", focus=True)["note"], "本盘核对")
            self.assertEqual(load()["note"], whole["note"])

    def test_portfolio_review_does_not_score_a_missing_user_or_other_meter_scope(self):
        frozen = candidate()
        frozen["users"][1]["meter_scope"] = "meter:unknown"
        frozen["users"].append({**frozen["users"][0], "user_code": "未到"})
        with psycopg.connect(self.dsn) as conn:
            conn.execute("INSERT INTO forecast.candidates VALUES ('incomplete-portfolio',now(),%s)", (Jsonb(frozen),))
        versions = [v for v in candidates.list_candidates(self.dsn) if v["candidate_id"] in ("incomplete-portfolio", "C1")]
        incomplete = [v for v in versions if v["candidate_id"] == "incomplete-portfolio"]
        self.assertEqual(default_review_candidate(self.dsn, incomplete, 3, actual_scope="portfolio"), "incomplete-portfolio")
        self.assertEqual(default_review_candidate(self.dsn, versions, 3, actual_scope="portfolio"), "C1")
        self.assertIsNone(default_review_candidate(self.dsn, incomplete, 1, actual_scope="portfolio"))
        report = daily_reports.candidate_review_report(self.dsn, "incomplete-portfolio", 3, actual_scope="portfolio")
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["summary"]["expected_cells"], 72)
        self.assertEqual(report["summary"]["arrived_cells"], 24)
        self.assertEqual(report["summary"]["arrived_mwh"], "112")
        self.assertIsNone(report["summary"]["actual_mwh"])
        self.assertEqual(report["curve"]["error"], [None] * 24)
        self.assertEqual({row["user_code"] for row in report["participants"]["only_forecast"]}, {"未到", "乙"})

    def test_mirror_can_review_an_adoption_without_writing_the_cache(self):
        readonly = psycopg.conninfo.make_conninfo(self.dsn, options="-cdefault_transaction_read_only=on")
        result = review(readonly, self.adopted["adoption_id"], 3)
        self.assertEqual(result["summary"]["adopted_error_mwh"], "-2")

    def test_revisions_do_not_change_adopted_report(self):
        adoption_id = self.adopted["adoption_id"]
        unchanged = daily_reports.adopted_csv(self.dsn, adoption_id)
        only_header = review(self.dsn, adoption_id, 1)["summary"]
        self.assertEqual(only_header["arrived_cells"], 0)
        self.assertIsNone(only_header["comparable_error_mwh"])
        partial = review(self.dsn, adoption_id, 2)
        self.assertEqual(partial["outside_scope_users"], ["范围外"])
        self.assertEqual(partial["settlement_arrival"], {
            "users": 3, "arrived_users": 2, "arrived_cells": 48, "arrived_mwh": "2488",
            "unforecast_users": ["范围外"], "unforecast_mwh": "2376",
        })
        s = partial["summary"]
        self.assertEqual((s["arrived_cells"], s["expected_cells"], s["complete_hours"]), (47, 48, 23))
        self.assertEqual(
            (s["arrived_mwh"], s["comparable_model_mwh"], s["comparable_user_mwh"]), ("277", "278", "276")
        )
        self.assertIsNone(s["adopted_error_mwh"])
        h = partial["hours"][18]
        self.assertEqual(
            (h["missing_users"], h["comparable_error_mwh"], h["group_improvement_mwh"]), (["乙"], "0", None)
        )
        for revision, actual, error in [(3, "292", "-2"), (4, "291", "-1")]:
            full = review(self.dsn, adoption_id, revision)
            s = full["summary"]
            self.assertEqual(
                (s["actual_mwh"], s["adopted_mwh"], s["adopted_error_mwh"]), (actual, "290", error)
            )
            self.assertEqual(sum(Decimal(h["adopted_error_mwh"]) for h in full["hours"]), Decimal(error))
            self.assertEqual(full["mode"], "trial")
        self.assertEqual(review(self.dsn, adoption_id, 2), partial)
        self.assertEqual(daily_reports.adopted_csv(self.dsn, adoption_id), unchanged)
        rows = list(csv.reader(io.StringIO(unchanged)))
        self.assertIn(["预测日报", "历史试算"], rows)
        self.assertEqual(next(r for r in rows if r and r[0] == "全日合计")[-1], "290.000")
        self.assertTrue(any(r and r[-1] == "'=1+2" for r in rows))
        self.assertEqual(
            [r[-1] for r in rows if r and r[0].startswith(DAY.isoformat() + "T")],
            [f"{Decimal(h['adopted_mwh']):.3f}" for h in self.adopted["hours"]],
        )

    def test_review_note_round_trips_with_the_report_and_csv(self):
        report = daily_reports.candidate_review_report(self.dsn, "C1", 2)
        self.assertIsNone(report["note"])
        focus = daily_reports.candidate_review_report(self.dsn, "C1", 2, focus=True)
        focus["curve"]["forecast"].clear()
        self.assertEqual(len(daily_reports.candidate_review_report(self.dsn, "C1", 2, focus=True)["curve"]["forecast"]), 24)
        saved = save_review_note(self.dsn, report["review_id"], "晚高峰偏低，检修影响待核", actor="值班员")
        self.assertEqual(daily_reports.candidate_review_report(self.dsn, "C1", 2, focus=True)["note"], saved["note"])
        self.assertEqual(saved["note"], "晚高峰偏低，检修影响待核")
        again = daily_reports.candidate_review_report(self.dsn, "C1", 2)
        self.assertEqual(again["note"], "晚高峰偏低，检修影响待核")
        self.assertIn("复盘说明,晚高峰偏低，检修影响待核", daily_reports.review_csv_text(again))

    def test_report_editor_pins_each_version_and_exports_saved_notes(self):
        adoption = {"adoption_id": self.adopted["adoption_id"]}
        candidate = {"candidate_id": "C1"}
        def read_version(version):
            if "adoption_id" in version:
                return decisions.read_adoption(self.dsn, version["adoption_id"])
            return candidates.read(self.dsn, version["candidate_id"])

        def forecast_report(version):
            if "adoption_id" in version:
                return daily_reports.forecast_report(self.dsn, version["adoption_id"])
            return daily_reports.candidate_report(self.dsn, version["candidate_id"])

        def review_report(version, revision=None, *, actual_scope="file", focus=False):
            if "adoption_id" in version:
                return daily_reports.review_report(
                    self.dsn, version["adoption_id"], revision, actual_scope=actual_scope, focus=focus
                )
            return daily_reports.candidate_review_report(
                self.dsn, version["candidate_id"], revision, actual_scope=actual_scope, focus=focus
            )

        def note_key(version, revision=None, actual_scope="file"):
            snapshot = read_version(version)
            if revision is None:
                return report_notes.forecast_key(snapshot)
            return review_report(version, revision, actual_scope=actual_scope)["review_id"]

        def save(version, note, expected=""):
            revision = version.get("revision")
            actual_scope = version.get("actual_scope", "file")
            return report_notes.save(
                self.dsn, note_key(version, revision, actual_scope), note, expected=expected
            )["note"]

        def forecast_csv(version):
            if "adoption_id" in version:
                return daily_reports.adopted_csv(self.dsn, version["adoption_id"])
            return daily_reports.candidate_csv(self.dsn, version["candidate_id"])

        def review_csv(version, *, focus=False):
            report = review_report(
                version, version.get("revision"), actual_scope=version.get("actual_scope", "file"), focus=focus
            )
            text = focus_csv_text(report) if focus else review_csv_text(report)
            return list(csv.reader(io.StringIO(text)))

        saved = "早班核对\n保留换行"
        self.assertEqual(save(adoption, saved), saved)
        self.assertEqual(save(adoption, saved), saved)  # Retry after a lost save response.
        forecast = forecast_report(adoption)
        self.assertEqual(forecast["note"], saved)
        self.assertTrue(forecast["note_model"]["legacy"])
        self.assertEqual(forecast["note_model"]["sections"][-1]["text"], saved)
        self.assertIsNone(forecast_report(candidate)["note"])
        self.assertIn(
            ["预测说明", saved],
            list(csv.reader(io.StringIO(forecast_csv(adoption)))),
        )
        with self.assertRaises(report_notes.NoteChanged):
            save(adoption, "其他窗口")
        version = {**candidate, "revision": 4}
        self.assertEqual(save(version, "- 夜班"), "- 夜班")
        for focus in (True, False):
            self.assertEqual(review_report(version, 4, focus=focus)["note"], "- 夜班")
            self.assertIn(["复盘说明", "'- 夜班"], review_csv(version, focus=focus))
        portfolio = {**version, "actual_scope": "portfolio"}
        self.assertIsNone(review_report(portfolio, 4, actual_scope="portfolio", focus=True)["note"])
        analysis = "【全天表现】实绩未齐\n【偏差定位】待核\n【气象偏差】无资料\n【改进措施】复核名单"
        self.assertEqual(save(portfolio, analysis), analysis)
        portfolio_report = review_report(portfolio, 4, actual_scope="portfolio", focus=True)
        self.assertEqual(portfolio_report["note"], analysis)
        self.assertTrue(portfolio_report["note_model"]["parsed"])
        self.assertEqual(portfolio_report["note_model"]["sections"][0]["text"], "实绩未齐")
        self.assertIn(["复盘说明", analysis], review_csv(portfolio, focus=True))
        self.assertEqual(review_report(version, 4, focus=True)["note"], "- 夜班")
        self.assertIsNone(review_report(candidate, 3, focus=True)["note"])
        self.assertNotEqual(review_report(adoption, 4, focus=True)["note"], "- 夜班")
        self.assertEqual(save(adoption, "", saved), "")
        self.assertEqual(forecast_report(adoption)["note"], "")
        with self.assertRaises(candidates.VersionNotFound):
            save({"candidate_id": "absent"}, "不可写")

    def test_legacy_review_with_missing_history_reports_the_gap_without_backfilling(self):
        from src.migrations import ensure

        result = {"adoption_id": "past", "candidate_id": "absent", "snapshot_id": "old"}
        with psycopg.connect(self.dsn) as conn:
            ensure(conn, "forecast.adoption_reviews")
            conn.execute("""
                INSERT INTO forecast.adoption_reviews (adoption_id,settlement_revision,result)
                VALUES ('past', 8, %s)
            """, (Jsonb(result),))
        entry, = inputs.trace(self.dsn, adoption_id="past", revision=8)
        self.assertEqual(entry["missing"], ["adoption", "candidate"])
        self.assertEqual(entry["origin"], "legacy")
        self.assertEqual(entry["inputs"], result)
        with self.assertRaises(LookupError):
            inputs.trace(self.dsn, adoption_id="past", revision=9)

    def test_legacy_cache_backfills_pinned_snapshot_and_preserves_identity_and_note(self):
        adoption = self.adopted["adoption_id"]
        original = review(self.dsn, adoption, 2)
        chain = inputs.trace(self.dsn, adoption_id=adoption, revision=2)
        self.assertEqual(chain[-1]["inputs"]["snapshot_id"], original["snapshot_id"])
        self.assertEqual(chain[-1]["origin"], "recorded")
        self.assertEqual(chain[-1]["missing"], [])
        save_review_note(self.dsn, original["review_id"], "原修订备注")
        with psycopg.connect(self.dsn) as conn:
            created, = conn.execute("""UPDATE forecast.adoption_reviews
                SET result = result - 'settlement_arrival' - 'curve' - 'participants' WHERE adoption_id=%s AND settlement_revision=2
                RETURNING created_at""", (adoption,)).fetchone()
        report = daily_reports.review_report(self.dsn, adoption, 2)
        self.assertEqual(report["note"], "原修订备注")
        self.assertEqual(inputs.trace(self.dsn, adoption_id=adoption, revision=2), chain)
        self.assertEqual(report["settlement_arrival"], original["settlement_arrival"])
        self.assertEqual(report["curve"]["actual"][18], "108")
        self.assertEqual(review(self.dsn, adoption, 2), original)

        # The former calculation could claim a complete day whenever all hourly values existed.
        with psycopg.connect(self.dsn) as conn:
            conn.execute("""UPDATE forecast.adoption_reviews
                SET result = jsonb_set(result - 'calculation_version', '{curve,total_actual_mwh}', '"100"')
                WHERE adoption_id=%s AND settlement_revision=2""", (adoption,))
        self.assertEqual(review(self.dsn, adoption, 2), original)
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(conn.execute("""SELECT result, created_at FROM forecast.adoption_reviews
                WHERE adoption_id=%s AND settlement_revision=2""", (adoption,)).fetchone(), (original, created))
            # A cached report with the previous sign also needs a refresh, even with both full-file curves.
            conn.execute("""UPDATE forecast.adoption_reviews
                SET result = jsonb_set(result #- '{curve,error_direction}', '{hours,14,adopted_error_mwh}', '"1"')
                WHERE adoption_id=%s AND settlement_revision=2""", (adoption,))
        self.assertEqual(review(self.dsn, adoption, 2), original)
        with psycopg.connect(self.dsn) as conn:
            conn.execute("""UPDATE forecast.adoption_reviews
                SET result = jsonb_set(result, '{summary,adopted_hourly_absolute_error_sum_mwh}', '"1"')
                WHERE adoption_id=%s AND settlement_revision=2""", (adoption,))
        self.assertEqual(review(self.dsn, adoption, 2), original)
        with psycopg.connect(self.dsn) as conn:
            conn.execute("""UPDATE forecast.adoption_reviews
                SET result = jsonb_set(result #- '{curve,daily_rate_basis}', '{curve,total_error_rate_pct}', '"1.67"')
                WHERE adoption_id=%s AND settlement_revision=2""", (adoption,))
        self.assertEqual(review(self.dsn, adoption, 2), original)

    def test_mixed_meter_scopes_use_market_settlement_scope_in_either_order(self):
        for reverse in (False, True):
            doc = candidate()
            doc["users"][0]["meter_scope"] = "meter:test"
            if reverse:
                doc["users"].reverse()
            name = f"mixed-scope-{reverse}"
            with psycopg.connect(self.dsn) as conn:
                conn.execute("INSERT INTO forecast.candidates VALUES (%s,now(),%s)", (name, Jsonb(doc)))
            report = daily_reports.candidate_review_report(self.dsn, name, 3)
            self.assertEqual(report["comparison"]["user_codes"], ["乙"])
            self.assertEqual(report["frozen_scope"]["summary"]["arrived_mwh"], "180")
            self.assertEqual(report["summary"]["actual_mwh"], "2668")
            self.assertEqual(report["comparison"]["actual_mwh"], "180")

    def test_csv_exports_operator_note_as_literal_text(self):
        report = daily_reports.candidate_review_report(self.dsn, "C1", 1)
        save_review_note(self.dsn, report["review_id"], "- 夜班检修")
        saved = daily_reports.candidate_review_report(self.dsn, "C1", 1)
        self.assertEqual(saved["note"], "- 夜班检修")
        self.assertIn(["复盘说明", "'- 夜班检修"], list(csv.reader(io.StringIO(daily_reports.review_csv_text(saved)))))

    def test_candidate_review_pins_a_full_day_cohort_without_persisting_or_applying_adjustments(self):
        def decision_state(conn):
            counts = []
            for table in ("adjustments", "adoptions", "adoption_reviews"):
                if conn.execute("SELECT to_regclass(%s)", ("forecast."+table,)).fetchone()[0] is None:
                    counts.append(None)
                else:
                    counts.append(conn.execute(sql.SQL("SELECT count(*) FROM forecast.{}").format(
                        sql.Identifier(table))).fetchone()[0])
            return counts

        doc = candidate()
        doc["users"][0]["values"][11] = None
        with psycopg.connect(self.dsn) as conn:
            conn.execute("INSERT INTO forecast.candidates VALUES ('unadopted',now(),%s)", (Jsonb(doc),))
            before = decision_state(conn)
        partial = daily_reports.candidate_review_report(self.dsn, "C1", 2)
        self.assertEqual((partial["status"], partial["adoption_id"], partial["mode"], partial["actor"]),
                         ("partial", None, None, None))
        self.assertEqual((partial["summary"]["arrived_cells"], partial["summary"]["actual_mwh"]), (71, None))
        cohort = partial["comparison"]
        self.assertEqual(cohort["user_codes"], ["甲"])
        attribution = partial["error_attribution"][14]
        self.assertEqual((attribution["paired_users"], attribution["excluded_users"], attribution["under_mwh"],
                          attribution["over_mwh"], attribution["error_mwh"]), (1, 1, "0", "2", "2"))
        self.assertEqual(attribution["contributors"], [{"user_code":"甲", "model_mwh":"10", "forecast_mwh":"10",
                          "actual_mwh":"8", "error_mwh":"2", "reference_dates":["2026-11-20"]}])
        self.assertEqual(attribution["user_edits"], [])
        self.assertEqual(partial["report_context"]["covered_users"], 2)
        self.assertEqual(cohort["hours"][14]["forecast_mwh"], "10")
        self.assertEqual((cohort["hours"][18]["forecast_mwh"], cohort["hours"][18]["actual_mwh"]), ("8", "9"))
        self.assertEqual(cohort["accuracy"]["eligible_hours"], 24)
        self.assertEqual(partial["outside_scope_users"], ["范围外"])
        self.assertEqual(partial["settlement_arrival"], {
            "users": 3, "arrived_users": 2, "arrived_cells": 48, "arrived_mwh": "2488",
            "unforecast_users": ["范围外"], "unforecast_mwh": "2376",
        })

        no_pair = daily_reports.candidate_review_report(self.dsn, "unadopted", 2)
        empty = no_pair["comparison"]
        self.assertEqual((empty["covered_users"], empty["forecast_mwh"], empty["actual_mwh"]), (0, None, None))
        self.assertEqual(empty["accuracy"]["hourly_error_rates_pct"], [None]*24)
        self.assertTrue(all(h["error_mwh"] is None and h["under_mwh"] is None and not h["contributors"]
                            for h in no_pair["error_attribution"]))
        full = daily_reports.candidate_review_report(self.dsn, "C1", 3)
        self.assertEqual((full["comparison"]["forecast_mwh"], full["comparison"]["actual_mwh"],
                          full["comparison"]["error_mwh"]), ("295", "292", "3"))
        self.assertEqual((full["settlement_arrival"]["arrived_users"],
                          full["settlement_arrival"]["arrived_mwh"]), (3, "2668"))
        self.assertNotEqual(full["review_id"], partial["review_id"])
        self.assertEqual(daily_reports.candidate_review_report(self.dsn, "C1", 2), partial)
        missing = daily_reports.candidate_review_report(self.dsn, "C1", 1)
        self.assertEqual((missing["status"], missing["comparison"]["largest_error_hour"]), ("no_data", None))
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(decision_state(conn), before)

    def test_workbench_offers_latest_candidate_with_a_measured_file_hour_even_without_shared_users(self):
        def insert_candidate(conn, name, generated, *, offset=0, user="甲", values=None):
            doc = candidate()
            if offset:
                shift = timedelta(days=offset)
                doc["delivery_date"] = (DAY + shift).isoformat()
                for h in doc["hours"]:
                    for key in ("interval_start", "interval_end"):
                        h[key] = (datetime.fromisoformat(h[key]) + shift).isoformat()
            doc["users"] = [{**doc["users"][0], "user_code": user, "values": values or ["0"] * 24}]
            if values is not None and None in values:
                doc["coverage"] = {"members": 1, "covered": 0, "missing": 1}
                present = [Decimal(v) for v in values if v is not None]
                doc["observed_mwh"] = str(sum(present)) if present else None
            conn.execute("INSERT INTO forecast.candidates VALUES (%s,%s,%s)", (name, generated, Jsonb(doc)))

        with psycopg.connect(self.dsn) as conn:
            # Both the empty day and the previous observed day are inside the batch's date range.
            conn.execute("UPDATE gd_settlement.archive_snapshots SET date_from=%s,date_to=%s",
                         (DAY, DAY+timedelta(days=1)))
            insert_candidate(conn, "default-date-hole", "2081-01-03", offset=1)
            insert_candidate(conn, "default-no-model", "2081-01-03", values=[None]*24)
            insert_candidate(conn, "default-other-user", "2081-01-03", user="没有结算")
            insert_candidate(conn, "default-tie-2", "2081-01-02")
            insert_candidate(conn, "default-tie-1", "2081-01-02")
            insert_candidate(conn, "default-partial", "2081-01-01", values=["0"] + [None]*23)
        versions = candidates.list_candidates(self.dsn)
        self.assertEqual(default_review_candidate(self.dsn, versions, 4), "default-other-user")
        self.assertEqual(
            default_review_candidate(self.dsn, versions, 4, actual_scope="portfolio"),
            "default-tie-1",
        )
        no_pair = [v for v in versions if v["candidate_id"] in {"default-date-hole", "default-no-model"}]
        self.assertIsNone(default_review_candidate(self.dsn, no_pair, 4))
        tied = [v for v in versions if v["candidate_id"].startswith("default-tie-")]
        self.assertEqual(default_review_candidate(self.dsn, tied, 4), "default-tie-1")
        partial = [v for v in versions if v["candidate_id"] == "default-partial"]
        self.assertEqual(default_review_candidate(self.dsn, partial, 4), "default-partial")
        self.assertIsNone(default_review_candidate(self.dsn, versions, 1))
        self.assertIsNone(default_review_candidate(self.dsn, versions, None))

    def test_disjoint_lists_score_the_frozen_forecast_and_all_file_users(self):
        doc = candidate()
        doc["users"] = [{**doc["users"][0], "user_code": code, "values": [value] * 24}
                        for code, value in (("新预测", "2"), ("零预测", "0"), ("待补估", None))]
        with psycopg.connect(self.dsn) as conn:
            conn.execute("INSERT INTO forecast.candidates VALUES ('disjoint',now(),%s)", (Jsonb(doc),))
        empty = daily_reports.candidate_review_report(self.dsn, "disjoint", 1, focus=True)
        self.assertIsNone(empty["participants"]["settlement_users"])
        self.assertIsNone(empty["participants"]["only_forecast_mwh"])
        self.assertEqual(empty["participants"]["only_forecast"], [])
        for revision, file_total in ((3, "2668"), (4, "2667")):
            focused = daily_reports.candidate_review_report(self.dsn, "disjoint", revision, focus=True)
            full = daily_reports.candidate_review_report(self.dsn, "disjoint", revision)
            curve, roster = full["curve"], full["participants"]
            self.assertTrue(focused["has_actuals"])
            self.assertEqual(full["status"], "complete")
            self.assertEqual(focused["comparable_users"], 0)
            self.assertEqual(focused["participants"], roster)
            self.assertEqual((roster["forecast_users"], roster["forecast_complete_users"], roster["shared_users"],
                              roster["settlement_users"]), (3, 2, 0, 3))
            self.assertEqual({row["user_code"]: (row["hours"], row["mwh"]) for row in roster["only_forecast"]},
                             {"新预测": (24, "48"), "零预测": (24, "0"), "待补估": (0, None)})
            self.assertEqual((roster["only_forecast_mwh"], roster["only_settlement_mwh"]), ("48", file_total))
            self.assertEqual(curve["forecast"], empty["curve"]["forecast"])
            self.assertEqual((curve["total_actual_mwh"], curve["total_forecast_mwh"], curve["accuracy"]["error_hours"]),
                             (file_total, "48", 24))
            delta = Decimal(48) - Decimal(file_total)
            self.assertEqual(Decimal(curve["total_error_mwh"]), delta)
            rates = [abs(Decimal("2") - Decimal(actual)) / abs(Decimal(actual)) * 100 for actual in curve["actual"]]
            self.assertAlmostEqual(Decimal(curve["total_error_rate_pct"]), sum(rates) / 24, places=24)
            self.assertEqual((curve["actual"][14], curve["forecast"][14], curve["error"][14]), ("127", "2", "-125"))
            self.assertEqual(full["summary"]["actual_mwh"], file_total)
            self.assertEqual(full["hours"][14]["actual_mwh"], "127")
            self.assertEqual({k: focused["curve"][k] for k in curve}, curve)

    def test_daily_reports_preserve_scope_and_version_in_json_and_csv(self):
        adoption_id = self.adopted["adoption_id"]
        forecast = daily_reports.forecast_report(self.dsn, adoption_id)
        self.assertEqual((forecast["report_type"], forecast["mode"], forecast["scope"]),
                         ("forecast", "trial", "sample"))
        self.assertEqual(forecast["hours"], self.adopted["hours"])
        self.assertEqual(forecast["adjustments"], self.adopted["adjustments"])
        totals = forecast["summary"]
        self.assertEqual([totals[k] for k in ("model_mwh", "estimate_mwh", "user_delta_mwh", "user_mwh",
                                              "group_delta_mwh", "adopted_mwh")],
                         ["295", "0", "-2", "293", "-3", "290"])
        self.assertEqual((totals["expected_cells"], totals["model_cells"], forecast["expected_users"]),
                         (48, 48, 2))

        cases = [(1, "no_data", 0, None, None), (2, "partial", 47, None, None),
                 (3, "complete", 48, "292", "-2"), (4, "complete", 48, "291", "-1")]
        for rev, status, arrived, actual, error in cases:
            with self.subTest(revision=rev):
                report = daily_reports.review_report(self.dsn, adoption_id, rev)
                original = review(self.dsn, adoption_id, rev)
                audit = report["frozen_scope"]
                summary = audit["summary"]
                self.assertEqual(audit["hours"], original["hours"])
                for point, detail in zip(audit["hours"], report["error_attribution"], strict=True):
                    self.assertEqual(detail["error_mwh"], point["adopted_error_mwh"])
                    self.assertEqual(detail["user_error_mwh"], point["comparable_error_mwh"])
                    if detail["paired_users"]:
                        self.assertEqual(Decimal(detail["under_mwh"])+Decimal(detail["over_mwh"]),
                                         Decimal(detail["user_error_mwh"]))
                self.assertEqual(report["review_id"], original["review_id"])
                self.assertEqual((report["status"], report["settlement_revision"], report["snapshot_id"]),
                                 (status, rev, f"S{rev}"))
                self.assertEqual((summary["arrived_cells"], summary["missing_cells"], summary["actual_mwh"],
                                  summary["adopted_error_mwh"]), (arrived, 48-arrived, actual, error))
                self.assertEqual([h["adopted_mwh"] for h in report["hours"]],
                                 [h["adopted_mwh"] for h in forecast["hours"]])
                file = store.get_day(self.dsn, DAY, rev)
                self.assertEqual([h["actual_mwh"] for h in report["hours"]], [h["mwh"] for h in file["hours"]])
                self.assertEqual(report["summary"]["actual_mwh"], file["total_mwh"])
                daily_delta = Decimal(290) - Decimal(file["total_mwh"]) if file["total_mwh"] is not None else None
                self.assertEqual(report["summary"]["total_error_mwh"], str(daily_delta) if daily_delta is not None else None)
                self.assertEqual(report["accuracy"], report["curve"]["accuracy"])
                if not arrived:
                    self.assertIsNone(report["largest_absolute_error_hour"])
                    self.assertIsNone(report["largest_comparable_error_hour"])
                else:
                    self.assertEqual(audit["largest_absolute_error_hour"]["hour"], 14)
                    self.assertEqual(Decimal(report["largest_absolute_error_hour"]["error_mwh"]),
                                     max((Decimal(h["error_mwh"]) for h in report["hours"] if h["error_mwh"] is not None), key=abs))
                    self.assertEqual(report["outside_scope_users"], ["范围外"])

                lines = list(csv.reader(io.StringIO(daily_reports.review_csv(self.dsn, adoption_id, rev))))
                self.assertEqual(lines[0], ["复盘日报", "历史试算"])
                self.assertFalse(any(row[:1] == ["全组逐时绝对偏差之和"] for row in lines))
                self.assertIn(["复盘结算修订", str(rev)], lines)
                self.assertIn(["冻结范围版本", "R1"], lines)
                daily_row = next(row for row in lines if row[:1] == ["偏差（预测减实绩）"])
                self.assertEqual(daily_row[-1], format(daily_delta, ".3f") if daily_delta is not None else "")
                header_index = next(i for i, r in enumerate(lines) if r[:2] == ["时段起", "时段止"])
                header = lines[header_index]
                exported = [dict(zip(header, r, strict=True)) for r in lines[header_index+1:header_index+26]]
                self.assertEqual([r["时段起"] for r in exported[:-1]], [h["interval_start"] for h in report["hours"]])
                self.assertEqual([r["全组采用量"] for r in exported[:-1]],
                                 [f"{Decimal(h['adopted_mwh']):.3f}" for h in forecast["hours"]])
                if rev == 2:
                    self.assertEqual((exported[18]["全组采用偏差"], exported[18]["可比分户偏差"]), ("", "0.000"))
                    self.assertIn([report["hours"][18]["interval_start"], "乙"], lines)
                    hour = report["error_attribution"][18]
                    self.assertEqual((hour["basis"], hour["excluded_users"], hour["user_adjustment_mwh"],
                                      hour["user_error_mwh"], hour["group_delta_mwh"], hour["error_mwh"]),
                                     ("comparable_users", 1, "1", "0", "-3", None))
                    self.assertEqual((hour["user_edits"][0]["user_code"], hour["group_edits"][0]["reason"],
                                      hour["user_edits"][0]["source"]), ("甲", "临时检修", "=1+2"))
                    self.assertIn([report["hours"][18]["interval_start"], "甲", "分户目标值", "9.000",
                                   "1", "临时检修", "'=1+2"], lines)
                self.assertEqual((exported[-1]["时段起"], exported[-1]["已到户段"], exported[-1]["全组实绩"],
                                  exported[-1]["全组采用偏差"]), ("全日合计", str(arrived),
                                  f"{Decimal(actual):.3f}" if actual else "", f"{Decimal(error):.3f}" if error else ""))
        self.assertEqual(daily_reports.forecast_report(self.dsn, adoption_id), forecast)

    def test_manual_selection_survives_confirmation_and_all_report_formats(self):
        days = ["2026-11-20"]
        for method in (candidates.MANUAL_REFERENCE_METHOD, "selected_days_mean_v1"):
            with self.subTest(method=method):
                candidate_id = "test-" + method
                note = "=班次一致"
                frozen = {**candidate(), "method": method, "portfolio": candidate_id, "reference_window_dates": days,
                          "params": {"reference_dates": days, "reference_basis": note}}
                if method == candidates.MANUAL_REFERENCE_METHOD:
                    frozen["shared_reference_dates"] = days
                with psycopg.connect(self.dsn) as conn:
                    conn.execute("INSERT INTO forecast.candidates VALUES (%s,now(),%s)", (candidate_id, Jsonb(frozen)))
                adopted = decisions.confirm(self.dsn, candidate_id, expected_revision=0, expected_current=None,
                                            request_id="选日确认", actor="交易员")
                adoption_id = adopted["adoption_id"]
                for report in (daily_reports.candidate_report(self.dsn, candidate_id),
                               daily_reports.forecast_report(self.dsn, adoption_id),
                               daily_reports.review_report(self.dsn, adoption_id, 3)):
                    self.assertEqual(report["shared_reference_dates"], days)
                    self.assertEqual(report["reference_basis"], note)
                for csv_text in (daily_reports.candidate_csv(self.dsn, candidate_id),
                                 daily_reports.adopted_csv(self.dsn, adoption_id),
                                 daily_reports.review_csv(self.dsn, adoption_id, 3)):
                    rows = list(csv.reader(io.StringIO(csv_text)))
                    self.assertIn(["人工选择的参考日", "2026-11-20"], rows)
                    self.assertIn(["选日说明", "'" + note], rows)
                    self.assertFalse(any(row and row[0] == "气象选样状态" for row in rows))

    def test_daily_report_selects_explicit_modes_and_pins_versions(self):
        trial = self.adopted["adoption_id"]
        with self.assertRaises(candidates.VersionNotFound):
            decisions.current_adoption(self.dsn, "guangdong", "测试组合", DAY, "official")
        self.assertEqual(decisions.current_adoption(self.dsn, "guangdong", "测试组合", DAY, "trial"), trial)
        with self.assertRaises(candidates.VersionNotFound):
            daily_reports.forecast_report(self.dsn, "unknown")
        with self.assertRaises(candidates.VersionNotFound):
            daily_reports.review_report(self.dsn, "unknown", 2)
        with self.assertRaises(candidates.VersionNotFound):
            daily_reports.candidate_report(self.dsn, "unknown")
        with self.assertRaises(candidates.VersionNotFound):
            daily_reports.candidate_review_report(self.dsn, "unknown")
        with self.assertRaises(ValueError):
            daily_reports.review_report(self.dsn, trial, 800)
        with self.assertRaises(ValueError):
            daily_reports.candidate_review_report(self.dsn, "C1", 800)

        candidate_check = daily_reports.candidate_review_report(self.dsn, "C1", 2)
        self.assertEqual(candidate_check["report_status"], "candidate_preview")
        self.assertNotIn("users", candidate_check)
        empty_focus = daily_reports.candidate_review_report(self.dsn, "C1", 1, focus=True)
        self.assertFalse(empty_focus["has_actuals"])
        self.assertEqual(empty_focus["users"], [])
        self.assertEqual(empty_focus["curve"]["actual"], [None] * 24)
        self.assertEqual(empty_focus["curve"]["error"], [None] * 24)
        self.assertIsNone(empty_focus["curve"]["total_error_mwh"])
        self.assertEqual(empty_focus["curve"]["accuracy"]["error_hours"], 0)
        for label, predicted, difference in (("candidate", "10", "2"), ("adoption", "7", "-1")):
            adopted = label == "adoption"
            if adopted:
                focused = daily_reports.review_report(self.dsn, trial, 2, focus=True)
                original = daily_reports.forecast_report(self.dsn, trial)
                detail = daily_reports.review_report(self.dsn, trial, 2, include_users=True)
            else:
                focused = daily_reports.candidate_review_report(self.dsn, "C1", 2, focus=True)
                original = daily_reports.candidate_report(self.dsn, "C1")
                detail = daily_reports.candidate_review_report(self.dsn, "C1", 2, include_users=True)
            [user] = focused["users"]
            self.assertEqual((user["user_code"], user["hour"], user["forecast_mwh"], user["actual_mwh"], user["error_mwh"]),
                             ("甲", 14, predicted, "8", difference))
            self.assertNotIn("error_attribution", focused)
            self.assertNotIn("hours", focused)
            actual = store.get_day(self.dsn, DAY, 2)
            expected = [h["adopted_mwh" if adopted else "model_subtotal_mwh"] for h in original["hours"]]
            self.assertEqual(focused["curve"]["forecast"], expected)
            self.assertEqual(focused["curve"]["actual"], [h["mwh"] for h in actual["hours"]])
            self.assertEqual(focused["curve"]["actual_users"], [h["users"] for h in actual["hours"]])
            self.assertEqual(focused["curve"]["observed_actual_mwh"], actual["observed_mwh"])
            self.assertEqual(focused["curve"]["error"], [
                str(Decimal(f) - Decimal(h["mwh"])) if h["users"] == actual["users"] else None
                for h, f in zip(actual["hours"], expected, strict=True)])
            self.assertEqual(focused["participants"]["only_settlement"], [{"user_code": "范围外", "hours": 24, "mwh": "2376"}])
            errors = [Decimal(e) for e in focused["curve"]["error"] if e is not None]
            mean = sum(errors)/len(errors)
            self.assertEqual(Decimal(focused["curve"]["accuracy"]["mean_error_mwh"]), mean)
            self.assertIsNone(focused["curve"]["total_error_mwh"])
            self.assertIsNone(focused["curve"]["total_error_rate_pct"])
            self.assertEqual(focused["curve"]["accuracy"]["error_hours"], 23)
            self.assertIsNone(focused["curve"]["total_actual_mwh"])
            if adopted:
                self.assertEqual(focused["curve"]["total_forecast_mwh"], "290")
                self.assertEqual((user["model_mwh"], user["edits"][0]["reason"], user["edits"][0]["source"]),
                                 ("10", "临时检修", "=1+2"))
            else:
                self.assertEqual(user["edits"], [])
            self.assertEqual(focused["weather"]["observed_cutoff"], candidate_check["available_at"])
            csv_rows = list(csv.reader(io.StringIO(focus_csv_text(focused))))
            self.assertIn(["甲", "甲", "14:00", predicted+".000", "8.000", difference+".000"], csv_rows)
            self.assertEqual(next(row[19] for row in csv_rows if row[:1] == ["结算实绩"]), "108.000")
            self.assertEqual(next(row[19] for row in csv_rows if row[:1] == ["偏差（预测减实绩）"]), "")
            self.assertEqual(next(row[-1] for row in csv_rows if row[:1] == ["偏差（预测减实绩）"]), "")
            provisional = next(row for row in csv_rows if row[0:1] == ["暂计偏差（预测减已到实绩小计）"])
            self.assertEqual(provisional[19], format(Decimal(expected[18]) - 108, ".3f"))
            self.assertEqual(sum(bool(v) for v in provisional[1:25]), 1)
            self.assertEqual(provisional[-1], format(Decimal(focused["curve"]["total_forecast_mwh"])
                                                    - Decimal(actual["observed_mwh"]), ".3f"))
            provisional_rates = next(row for row in csv_rows if row[:1] == ["暂计分时绝对偏差率（%）"])
            self.assertEqual(Decimal(provisional_rates[19]), abs(Decimal(expected[18]) - 108) * 100 / 108)
            self.assertEqual(sum(bool(v) for v in provisional_rates[1:25]), 1)
            rates = [Decimal(a or b) for a, b in zip(focused["curve"]["accuracy"]["hourly_error_rates_pct"],
                                                    provisional_rates[1:25], strict=True) if a or b]
            if len(rates) == 24:
                self.assertAlmostEqual(Decimal(provisional_rates[-1]), sum(rates) / 24, places=24)
            else:
                self.assertFalse(provisional_rates[-1])
            mae = sum(abs(e) for e in errors) / len(errors)
            self.assertEqual(next(row[1] for row in csv_rows if row[:1] == ["分时平均绝对偏差（MWh）"]), format(mae, ".3f"))
            self.assertEqual(next(row[15] for row in csv_rows if row[:1] == ["误差区间"]), ">10%")
            self.assertTrue(any("平均短波辐射（W/m²）" in row for row in csv_rows))

            rows = detail["users"]
            source = review(self.dsn, trial, 2)
            self.assertEqual(rows, source["users"])
            self.assertEqual([len(r["actuals"]) for r in rows], [24, 24])
            self.assertEqual(detail["settlement_revision"], source["settlement_revision"])
            for field in ("meter_scope", "snapshot_id", "semantics_version", "interval_semantics"):
                self.assertEqual(detail[field], source[field])

        export = list(csv.reader(io.StringIO(review_csv_text(
            daily_reports.candidate_review_report(self.dsn, "C1", 2)
        ))))
        self.assertEqual(export[0], ["复盘日报", "候选模型试算（未采用）"])
        self.assertIn(["固定可比户数", "1", "冻结户数", "2"], export)
        header = next(i for i, row in enumerate(export) if row[:2] == ["时段起", "时段止"])
        self.assertEqual(export[header+19][2:8], ["2", "1", "", "8.000", "9.000", "-1.000"])
        self.assertEqual(daily_reports.candidate_review_report(self.dsn, "C1")["settlement_revision"],
                         store.report_revision(self.dsn, "guangdong", None))
        with self.assertRaises(ValueError):
            daily_reports.review_report(self.dsn, trial, 0)
        with self.assertRaises(ValueError):
            daily_reports.review_report(self.dsn, trial, 800)

        preview = daily_reports.candidate_report(self.dsn, "C1")
        self.assertEqual((preview["report_status"], preview["adoption_id"], preview["actor"]),
                         ("candidate_preview", None, None))
        self.assertEqual(preview["adjustments"], [])
        self.assertEqual((preview["summary"]["model_subtotal_mwh"], preview["summary"]["model_mwh"],
                          preview["summary"]["adopted_mwh"]), ("295", None, None))
        preview_csv = list(csv.reader(io.StringIO(daily_reports.candidate_csv(self.dsn, "C1"))))
        self.assertEqual(preview_csv[0], ["预测日报", "候选模型稿"])
        self.assertEqual(next(r for r in preview_csv if r[:1] == ["全日合计"])[-3:], ["", "295.000", ""])
        adopted_csv = list(csv.reader(io.StringIO(daily_reports.adopted_csv(self.dsn, trial))))
        self.assertEqual(adopted_csv[0], ["预测日报", "历史试算"])
        self.assertIn(["采用版本", trial], adopted_csv)
        self.assertIn(["候选版本", "C1"], adopted_csv)
        with psycopg.connect(self.dsn) as conn:
            conn.execute("""
                INSERT INTO gd_settlement.archive_snapshots(snapshot_id, ingested_at, summary)
                VALUES ('future', now() + interval '1 day', '{}')
            """)
            conn.execute("INSERT INTO gd_settlement.settlement_batches VALUES ('future',99)")
            latest_revision = conn.execute("""
                SELECT max(revision) FROM gd_settlement.settlement_batches
                JOIN gd_settlement.archive_snapshots USING (snapshot_id) WHERE ingested_at <= now()
            """).fetchone()[0]
        self.assertEqual(daily_reports.review_report(self.dsn, trial),
                         daily_reports.review_report(self.dsn, trial, latest_revision))
        available = [r["revision"] for r in store.get_catalog(self.dsn)["revisions"] if r["available_for_reports"]]
        self.assertEqual(max(available), latest_revision)
        self.assertNotIn(99, available)
        with self.assertRaises(ValueError):
            daily_reports.review_report(self.dsn, trial, 99)
        self.assertEqual(
            list(csv.reader(io.StringIO(review_csv_text(daily_reports.review_report(self.dsn, trial, 2))))),
            list(csv.reader(io.StringIO(daily_reports.review_csv(self.dsn, trial, 2)))),
        )

        # A separately confirmed roster for the same date must be independent of the historical trial.
        doc = dict(candidate(), scope="roster", adoptable=True)
        with psycopg.connect(self.dsn) as conn:
            conn.execute("INSERT INTO forecast.candidates VALUES ('official',%s,%s)",
                         (doc["cutoff"], Jsonb(doc)))
        with patch.object(decisions, "_confirmation_time", return_value=datetime.fromisoformat(doc["cutoff"])):
            earlier = decisions.confirm(self.dsn, "official", expected_revision=0, expected_current=None,
                                        request_id="first", actor="验收一")
            decisions.edit(self.dsn, "official", expected_revision=0, request_id="raise", actor="验收二",
                           reason="计划增产", source="生产安排", items=[{"kind": "group_delta", "hour": 0, "value": "2"}])
            official = decisions.confirm(self.dsn, "official", expected_revision=1,
                                         expected_current=earlier["adoption_id"], request_id="second", actor="验收二")
        selected_official = decisions.current_adoption(self.dsn, "guangdong", "测试组合", DAY, "official")
        selected_trial = decisions.current_adoption(self.dsn, "guangdong", "测试组合", DAY, "trial")
        for kind in ("forecast", "review"):
            if kind == "forecast":
                latest = daily_reports.forecast_report(self.dsn, selected_official)
                prior = daily_reports.forecast_report(self.dsn, earlier["adoption_id"])
                trial_report = daily_reports.forecast_report(self.dsn, selected_trial)
                latest_csv = daily_reports.adopted_csv(self.dsn, selected_official)
            else:
                latest = daily_reports.review_report(self.dsn, selected_official, actual_scope="portfolio")
                prior = daily_reports.review_report(self.dsn, earlier["adoption_id"])
                trial_report = daily_reports.review_report(self.dsn, selected_trial, actual_scope="portfolio")
                latest_csv = review_csv_text(latest)
            self.assertEqual((latest["adoption_id"], latest["mode"], latest["actor"]),
                             (official["adoption_id"], "official", "验收二"))
            self.assertEqual((prior["actor"], prior["summary"]["adopted_mwh"], latest["summary"]["adopted_mwh"]),
                             ("验收一", "295", "297"))
            self.assertEqual(trial_report["adoption_id"], trial)
            self.assertEqual(list(csv.reader(io.StringIO(latest_csv)))[0][1], "正式采用")

    def test_model_missing_and_measured_zero(self):
        doc = candidate()
        doc["portfolio"] = "单户补估"
        doc["users"] = doc["users"][:1]
        doc["users"][0]["values"][18] = None
        with psycopg.connect(self.dsn) as c:
            c.execute("INSERT INTO forecast.candidates VALUES ('C2',now(),%s)", (Jsonb(doc),))
        decisions.edit(
            self.dsn,
            "C2",
            expected_revision=0,
            request_id="estimate",
            actor="甲",
            reason="已停产",
            source="书面通知",
            items=[{"kind": "estimate", "hour": 18, "user_code": "甲", "value": "0"}],
        )
        fixed = decisions.confirm(
            self.dsn, "C2", expected_revision=1, expected_current=None, request_id="confirm", actor="甲"
        )
        result = review(self.dsn, fixed["adoption_id"], 3)
        h = result["hours"][18]
        self.assertEqual(
            (h["model_comparable_cells"], h["comparable_cells"], h["comparable_user_mwh"]), (0, 1, "0")
        )
        self.assertIsNone(h["model_error_mwh"])
        self.assertIsNone(h["user_improvement_mwh"])
        self.assertEqual(h["adopted_error_mwh"], "-9")
        with psycopg.connect(self.dsn) as c:
            c.execute("SET LOCAL search_path TO gd_settlement")
            c.execute("INSERT INTO archive_snapshots(snapshot_id, ingested_at, summary) VALUES ('S5',now(),'{}')")
            c.execute("INSERT INTO settlement_batches VALUES ('S5',5)")
            c.execute("UPDATE settlement_curve_versions SET next_revision=5 WHERE electricity_user_code='甲'")
            c.execute("INSERT INTO settlement_curve_versions VALUES ('甲',%s,5,NULL,%s)", (DAY, [0] * 24))
        zero = review(self.dsn, fixed["adoption_id"], 5)["hours"][18]
        self.assertEqual(
            (zero["arrived_users"], zero["actual_mwh"], zero["adopted_error_mwh"]), (1, "0", "0")
        )
        settlement = daily_reports.review_report(self.dsn, fixed["adoption_id"], 5)
        period = settlement["frozen_scope"]["hours"][18]
        detail = settlement["error_attribution"][18]
        self.assertEqual((detail["equal_users"], detail["error_mwh"], detail["under_mwh"], detail["over_mwh"]),
                         (1, "0", "0", "0"))
        self.assertEqual((detail["user_edits"][0]["value"], detail["user_edits"][0]["source"]), ("0", "书面通知"))
        self.assertEqual((period["model_error_mwh"], period["comparable_error_mwh"],
                          period["actual_mwh"], period["adopted_error_mwh"]), (None, "0", "0", "0"))
        forecast = daily_reports.forecast_report(self.dsn, fixed["adoption_id"])
        self.assertIsNone(forecast["summary"]["model_mwh"])
        self.assertEqual(forecast["summary"]["estimated_cells"], 1)
        self.assertEqual(forecast["model_gaps"][0]["estimated_hours"], [18])


if __name__ == "__main__":
    unittest.main()
