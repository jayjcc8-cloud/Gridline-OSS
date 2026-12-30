"""The report must compare the same customers, dates and settlement revision as its frozen forecast."""

from datetime import date, datetime
from unittest.mock import patch
import unittest

import psycopg

from tests.db_fixture import temporary_database

from src.forecast.report_context import build_report_context, report_weather_days, review_reference_curves
from src.local_db import ROOT


class ReportContextTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = cls.enterClassContext(temporary_database("report_context"))
        with psycopg.connect(cls.dsn) as conn:
            conn.execute((ROOT / "src/markets/guangdong/schema.sql").read_text())
            conn.execute("""INSERT INTO semantics_confirmations(confirmation_id,status,interval_semantics,unit)
                         VALUES ('test','APPLIED','HOUR_STARTING','MWh')""")
            for rev, arrived in ((1, "2026-12-01 09:00+08"), (2, "2026-12-02 13:00+08")):
                tag = f"snapshot-{rev}"
                conn.execute("INSERT INTO archive_snapshots(snapshot_id,ingested_at,summary) VALUES (%s,%s,'{}')",
                             (tag, arrived))
                conn.execute("INSERT INTO settlement_batches VALUES (%s,%s)", (tag, rev))
            for user, day, value in (("A",3,0), ("A",4,2), ("A",29,0), ("A",30,4),
                                     ("B",3,100), ("B",29,100), ("B",30,100),
                                     ("C",4,50), ("C",29,50), ("C",30,50),
                                     ("outside",3,90), ("outside",4,90)):
                revised = 2 if (user,day) == ("A",3) else None
                d = f"2026-11-{day:02d}"
                conn.execute("INSERT INTO settlement_day_versions VALUES (%s,%s,1,NULL,'VALID',NULL,'{}')", (user,d))
                conn.execute("INSERT INTO settlement_curve_versions VALUES (%s,%s,1,%s,%s)",
                             (user,d,revised,[value]*24))
            conn.execute("INSERT INTO settlement_curve_versions VALUES ('A','2026-11-03',2,NULL,%s)", ([900]*24,))

    def candidate(self):
        return {"market":"guangdong", "portfolio":"demo", "scope":"roster", "delivery_date":"2026-12-02",
                "cutoff":"2026-12-01T10:00:00+08:00", "input":{"snapshot_id":"snapshot-1"},
                "settlement_revision":1, "method":"manual_reference_days_v1",
                "shared_reference_dates":["2026-11-30","2026-11-29"],
                "users":[{"user_code":u, "meter_scope":"settlement_user", "values":[v]*24,
                          "reference_dates":["2026-11-30"]} for u,v in (("A","5"),("B","6"),("C","7"))]}

    def test_exact_same_cohort_and_date_mean_aggregate(self):
        context = build_report_context(self.dsn,self.candidate())
        self.assertEqual((context["scope"],context["day_type"],context["covered_users"],context["expected_users"]),
                         ("roster","工",1,3))
        self.assertFalse(context["full_group"])
        self.assertEqual(context["comparable_forecast_hours"],["5"]*24)
        self.assertEqual(context["comparable_forecast_total_mwh"],"120")
        previous = context["previous_month"]
        self.assertEqual(previous["dates"],["2026-11-03","2026-11-04"])
        self.assertEqual(previous["hours"],["1"]*24)
        self.assertEqual(previous["total_mwh"],"24")
        self.assertIn("2026-11-05",previous["missing_dates"])
        a,b = context["reference_days"]
        self.assertEqual((a["day_type"],a["available_users"],a["covered_users"],a["total_mwh"]),("一",3,1,"96"))
        self.assertEqual((b["day_type"],b["hours"],b["total_mwh"]),("日",["0"]*24,"0"))

    def test_other_markets_never_read_hainan_hourly_batches(self):
        doc = self.candidate()
        doc["reference_source"] = {"origin": {"user_hourly_batches": {"2026-11-30": 123}}}
        with patch("src.markets.hainan.forecast_load.readings") as readings:
            context = build_report_context(self.dsn, doc)
        readings.assert_not_called()
        self.assertEqual(context["reference_days"][0]["hours"], ["4"] * 24)

    def test_review_references_keep_the_delivery_cohort_across_sparse_month_and_reference_days(self):
        doc = self.candidate()
        doc["shared_reference_dates"] = ["2026-11-30", "2026-11-04"]
        normal = build_report_context(self.dsn, doc)
        self.assertEqual(normal["covered_users"], 1)
        review = build_report_context(self.dsn, doc, review_user_codes=["A", "B"])
        self.assertEqual((review["covered_users"], review["expected_users"]), (2, 3))
        full, short = review["reference_days"]
        self.assertEqual((full["covered_users"], full["expected_users"], full["hours"], full["total_mwh"]),
                         (2, 3, ["104"] * 24, "2496"))
        self.assertEqual((short["available_users"], short["covered_users"], short["total_mwh"]), (1, 0, None))
        self.assertEqual(short["hours"], [None] * 24)
        self.assertIn("1/2", short["reason"])
        ledger = review_reference_curves(self.dsn, doc, {"A", "B"}, review["reference_days"])
        for row, context in zip(ledger, review["reference_days"], strict=True):
            self.assertEqual((row["hours"], row["total_mwh"]), (context["hours"], context["total_mwh"]))
        self.assertEqual(review["previous_month"]["dates"], ["2026-11-03"])
        self.assertEqual(review["previous_month"]["hours"], ["100"] * 24)
        empty = build_report_context(self.dsn, doc, review_user_codes=[])
        self.assertEqual(empty["covered_users"], 0)
        self.assertTrue(all(row["total_mwh"] is None for row in empty["reference_days"]))

    def test_legacy_selected_dates_and_sparse_month(self):
        doc = self.candidate()
        del doc["shared_reference_dates"]
        doc.update(delivery_date="2027-01-06", scope="roster", method="weekday_replay_v1",
                   reference_window_dates=["2026-11-30","2026-11-29"])
        doc["users"][-1].update(gap="缺数",reference_dates=["2026-11-29"],values=[None]*24)
        context = build_report_context(self.dsn, doc)
        self.assertEqual(context["previous_month"]["status"], "no_data")
        self.assertEqual(context["previous_month"]["hours"], [None]*24)
        self.assertIsNone(context["previous_month"]["total_mwh"])
        [ref] = context["reference_days"]
        self.assertEqual((ref["date"],ref["covered_users"],ref["total_mwh"]),("2026-11-30",2,"2496"))
        self.assertFalse(ref["full_group"])

    def test_frozen_weather_is_bound_to_its_own_date(self):
        doc = self.candidate()
        doc["weather_selection"] = {
            "target": {"date": doc["delivery_date"], "model": "forecast",
                       "hours": [{"hour": h, "precipitation_mm": "0.5", "temperature_c": str(h)} for h in range(24)]},
            "ranked_days": [{"date": "2026-11-30", "selected": True, "model": "archive",
                             "hours": [{"hour": h, "precipitation_mm": "0"} for h in range(24)]}],
        }
        context = build_report_context(self.dsn, doc)
        self.assertEqual(context["weather"]["precipitation_mm"], "12.0")
        self.assertEqual(context["weather"]["temperature_c"], "11.5")
        first, second = context["reference_days"]
        self.assertEqual((first["weather"]["source"], first["weather"]["precipitation_mm"]), ("archive", "0"))
        self.assertIsNone(second["weather"])

    def test_review_weather_separates_prediction_and_observation_cutoffs(self):
        candidate = self.candidate()
        candidate["reference_weather"] = {"weights":{"basis":"portfolio_actuals","cities":{"A":"1"}}, "weight_gap":None}
        review_at = "2026-12-03T12:00:00+08:00"
        day = date.fromisoformat(candidate["delivery_date"])
        dates = [date.fromisoformat(d) for d in candidate["shared_reference_dates"]]
        def profile(d, value):
            return {"date":d.isoformat(),"status":"available","field_hours":{"temperature_c":24},
                    "hours":[{"hour":h,"temperature_c":value} for h in range(24)]}
        with patch("src.forecast.reference_weather.reference_profiles", side_effect=[
            (profile(day,"18"), [profile(d,"11") for d in dates]), (None,[profile(day,"22")]),
        ]) as read:
            result = report_weather_days(self.dsn, candidate, observed_at=review_at)
        first, second = [call.args for call in read.call_args_list]
        self.assertEqual((first[1:4], second[1:4]),
                         ((day, dates, datetime.fromisoformat(candidate["cutoff"])), (None,[day],datetime.fromisoformat(review_at))))
        self.assertEqual(first[4], second[4])
        self.assertEqual((result["target"]["temperature_c"],result["observed"]["temperature_c"]), ("18","22"))
        self.assertEqual([r["weather"]["temperature_c"] for r in result["references"]], ["11","11"])

    def test_review_fills_observation_that_arrived_after_the_settlement_revision(self):
        candidate = self.candidate()
        candidate["reference_weather"] = {"weights":{"basis":"portfolio_actuals","cities":{"A":"1"}}, "weight_gap":None}
        review_at = "2026-12-03T12:00:00+08:00"
        day = date.fromisoformat(candidate["delivery_date"])
        dates = [date.fromisoformat(d) for d in candidate["shared_reference_dates"]]
        def profile(d, value, status="available"):
            available = status == "available"
            return {"date":d.isoformat(),"status":status,
                    "field_hours":{"temperature_c":24} if available else {},
                    "hours":[{"hour":h,"temperature_c":value} for h in range(24)] if available else [],
                    "reason":None if available else "资料截止时没有可核验的天气批次"}
        with patch("src.forecast.reference_weather.reference_profiles", side_effect=[
            (profile(day,"18"), [profile(d,"11") for d in dates]),
            (None, [profile(day,"22", status="missing")]),
            (None, [profile(day,"23")]),
        ]) as read:
            result = report_weather_days(self.dsn, candidate, observed_at=review_at)
        self.assertTrue(result["observed_backfilled"])
        self.assertEqual((result["observed"]["status"], result["observed"]["temperature_c"]), ("available", "23"))
        self.assertEqual(result["observed_cutoff"], review_at)
        calls = [call.args for call in read.call_args_list]
        self.assertEqual(calls[1][3], datetime.fromisoformat(review_at))
        self.assertGreater(calls[2][3], datetime.fromisoformat(review_at))

    def test_settlement_totals_keep_full_decimal_scale_with_cancellation(self):
        from decimal import Decimal, localcontext
        from src.markets import settlement_day_totals
        values = ["123456789012345678901234567890.1234500", "-123456789012345678901234567890.1234400"]
        rows = [{"record_status": "VALID", "amounts": [Decimal(v)] + [Decimal(0)] * 23} for v in values]
        with localcontext() as ctx:
            ctx.prec = 8
            day = settlement_day_totals(rows)
        self.assertEqual((day["hours"][0]["mwh"], day["total_mwh"]), ("0.0000100", "0.0000100"))

    def test_frozen_semantics_must_match_the_forecast_cutoff(self):
        from src.markets import frozen_source_id
        from src.markets.guangdong import store
        doc = self.candidate()
        cutoff = datetime.fromisoformat(doc["cutoff"])
        with psycopg.connect(self.dsn, row_factory=psycopg.rows.dict_row) as conn:
            conn.execute("SET LOCAL search_path TO gd_settlement, pg_catalog")
            conn.execute("""UPDATE semantics_confirmations SET imported_at = %s, version='one', measure_type='ENERGY'
                            WHERE confirmation_id='test'""", (cutoff,))
            doc["input"].update(semantics_id="test", semantics_version="one", meter_scope=store.METER_SCOPE)
            self.assertEqual(frozen_source_id(conn, doc, cutoff), "snapshot-1")
            doc["input"]["semantics_version"] = "future"
            self.assertIsNone(frozen_source_id(conn, doc, cutoff))
            conn.rollback()

    def test_unavailable_snapshot_and_empty_roster_keep_gaps(self):
        doc = self.candidate()
        doc["input"]["snapshot_id"] = "wrong"
        context = build_report_context(self.dsn, doc)
        self.assertIsNone(context["snapshot_id"])
        self.assertIn("快照",context["previous_month"]["reason"])
        for ref in context["reference_days"]:
            self.assertEqual(ref["hours"], [None]*24)
        doc["input"].clear()
        doc["users"] = []
        context = build_report_context(self.dsn, doc)
        self.assertEqual(context["snapshot_id"],"snapshot-1")
        self.assertEqual(context["previous_month"]["reason"],"冻结范围为空")
        self.assertFalse(context["full_group"])
        doc["settlement_revision"] = 2
        self.assertIsNone(build_report_context(self.dsn, doc)["snapshot_id"])
