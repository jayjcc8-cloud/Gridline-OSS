"""Frozen sample selection and decimal arithmetic, including revisions and incomplete curves."""

import csv
from datetime import date, datetime
from decimal import Decimal
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import psycopg

from tests.db_fixture import temporary_database

from src.forecast import candidates, daily_reports, decisions, entrypoints, evidence, recent_load, report_csv, review
from src.portfolio.rosters import import_roster


class ForecastEvidence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = cls.enterClassContext(temporary_database("evidence"))
        cls.new, cls.mid, cls.old = "2026-11-20", "2026-11-13", "2026-11-06"
        with psycopg.connect(cls.dsn) as conn:
            schema = Path(__file__).resolve().parents[1] / "src/markets/guangdong/schema.sql"
            conn.execute(schema.read_text())
            for revision, timestamp in ((1, "08:00"), (2, "12:00")):
                conn.execute("""INSERT INTO archive_snapshots
                    (snapshot_id,ingested_at,date_from,date_to,summary) VALUES (%s,%s,%s,%s,'{}')
                """, (f"S{revision}", f"2026-11-26T{timestamp}+08:00", cls.old, cls.new))
                conn.execute("INSERT INTO settlement_batches VALUES (%s,%s)", (f"S{revision}", revision))
            conn.execute("""INSERT INTO semantics_confirmations
                (confirmation_id, imported_at, unit, measure_type, interval_semantics, status, version)
                VALUES ('C1','2026-11-26T08:00+08:00','MWh','ENERGY','HOUR_STARTING','APPLIED','v1')""")
            for code, day, head in [
                ("甲", cls.new, [0, 2]), ("甲", cls.mid, [0, 3]), ("甲", cls.old, [1, 1]),
                ("乙", cls.new, [0, 4]), ("乙", cls.mid, [None, 8]),
                ("丙", cls.mid, [4, 4]), ("丙", cls.old, [8, 4]),
            ]:
                conn.execute("INSERT INTO settlement_day_versions VALUES (%s,%s,1,NULL,'VALID',NULL,'{}')", (code, day))
                next_rev = 2 if (code, day) == ("甲", cls.mid) else None
                conn.execute("INSERT INTO settlement_curve_versions VALUES (%s,%s,1,%s,%s)",
                             (code, day, next_rev, head + [1] * 22))
            conn.execute("INSERT INTO settlement_curve_versions VALUES ('甲',%s,2,NULL,%s)",
                         (cls.mid, [30, 73] + [1] * 22))
        with TemporaryDirectory() as folder:
            path = Path(folder) / "roster.json"
            path.write_text(json.dumps({
                "market": "guangdong", "portfolio": "样本", "batch_id": "样本基准", "kind": "baseline",
                "baseline_date": "2026-11-01", "known_at": "2026-11-02T09:00:00+08:00",
                "evidence": "构造名单", "known_at_evidence": "构造回执",
                "records": [{
                    "relation_id": user, "version": 1, "user_code": user, "scope": "settlement_user",
                    "source_row": "构造行", "valid_from": "2026-11-01", "valid_to": None,
                } for user in ("甲", "乙", "丙")],
            }, ensure_ascii=False))
            import_roster(cls.dsn, path)
        cls.candidate = candidates.generate(
            cls.dsn, market="guangdong", portfolio="样本", delivery_date=date(2026, 11, 27),
            cutoff=datetime.fromisoformat("2026-11-26T10:00+08:00"), scope="roster",
            lookback_days=21, max_days=2, min_days=2,
        )


    def test_segmented_manual_plan_keeps_only_each_hours_selected_days(self):
        from src.forecast import decisions
        from src.forecast.reference_days import roster_preview

        # At the frozen revision, 乙 has only the recent day. 丙 has only the two older days.
        request = dict(market="guangdong", portfolio="样本", delivery_date=date(2026, 11, 27),
                       cutoff=datetime.fromisoformat("2026-11-26T10:00+08:00"), scope="roster")
        segments = [{"start_hour": 0, "end_hour": 1, "reference_dates": [self.old, self.mid]},
                    {"start_hour": 1, "end_hour": 10, "reference_dates": [self.new]},
                    {"start_hour": 10, "end_hour": 24, "reference_dates": [self.mid, self.old]}]
        plan = candidates.generate(self.dsn, **request, reference_segments=segments, request_id="segmented")
        self.assertEqual(plan["shared_reference_dates"], [self.mid, self.old])
        self.assertEqual(plan["params"]["reference_dates"], plan["shared_reference_dates"])
        self.assertEqual(plan["reference_window_dates"], [self.new, self.mid, self.old])
        self.assertEqual(plan["params"]["reference_segments"][0]["reference_dates"], [self.mid, self.old])
        self.assertEqual(plan["params"]["reference_segments"][1], segments[1])
        users = {row["user_code"]: row for row in plan["users"]}
        self.assertEqual(users["甲"]["values"], ["0.5", "2"] + ["1"] * 22)
        self.assertEqual(users["乙"]["values"], [None, "4"] + ["1"] * 8 + [None] * 14)
        self.assertEqual(users["丙"]["values"], ["6"] + [None] * 9 + ["1"] * 14)
        self.assertIsNotNone(users["丙"]["reference_segments"][1]["gap"])
        self.assertIsNone(users["丙"]["reference_segments"][0]["gap"])
        self.assertEqual([h["covered"] for h in plan["hours"]], [2] * 24)
        self.assertEqual([h["observed_mwh"] for h in plan["hours"]], ["6.5", "6"] + ["2"] * 22)
        self.assertEqual(plan["coverage"], {"members": 3, "covered": 1, "missing": 2})
        self.assertIsNone(plan["total_mwh"])
        self.assertEqual(plan["observed_mwh"], "56.5")
        self.assertEqual(decisions.draft(self.dsn, plan["candidate_id"])["missing_cells"], 24)
        preview = roster_preview(self.dsn, **{k: v for k, v in request.items() if k != "scope"},
                                 reference_dates=[date.fromisoformat(day) for day in plan["reference_window_dates"]])
        self.assertEqual(plan["roster_reconciliation"], preview)
        same = candidates.generate(self.dsn, **request, reference_segments=segments, request_id="segmented")
        self.assertEqual(plan, same)
        header = next(r for r in candidates.list_candidates(self.dsn) if r["candidate_id"] == plan["candidate_id"])
        self.assertEqual(header["reference_segments"], plan["params"]["reference_segments"])
        changed = [dict(s) for s in segments]
        changed[0]["end_hour"] = changed[1]["start_hour"] = 2
        with self.assertRaises(candidates.ForecastInputsChanged):
            candidates.generate(self.dsn, **request, reference_segments=changed, request_id="segmented")
        adjusted = candidates.generate(self.dsn, **request, reference_segments=changed)
        self.assertNotEqual(adjusted["candidate_id"], plan["candidate_id"])
        self.assertEqual(candidates.read(self.dsn, plan["candidate_id"]), plan)

        # One substitute supplies both outer segments of 丙 without changing its midday selection.
        segments[0]["reference_dates"] = segments[2]["reference_dates"] = [self.new]
        segments[1]["reference_dates"] = [self.old]
        replacement = candidates.generate(self.dsn, **request, reference_segments=segments, fill_missing_samples=True)
        rows = {row["user_code"]: row for row in replacement["users"]}
        self.assertEqual(rows["丙"]["reference_segments"][0]["reference_dates"], [self.mid])
        self.assertEqual(rows["丙"]["reference_segments"][2]["reference_dates"], [self.mid])
        self.assertEqual(rows["丙"]["reference_segments"][1]["reference_dates"], [self.old])
        self.assertIsNone(rows["丙"]["gap"])
        self.assertEqual(rows["丙"]["values"][:2], ["4", "4"])
        self.assertEqual(rows["乙"]["reference_segments"][1]["reference_dates"], [])
        self.assertIsNotNone(rows["乙"]["gap"])

        cid = plan["candidate_id"]
        items = [{"kind": "estimate", "user_code": r["user_code"], "hour": h["hour"], "value": "0.25"}
                 for r in plan["users"] for h, value in zip(plan["hours"], r["values"], strict=True) if value is None]
        edited = decisions.edit(self.dsn, cid, items=items, expected_revision=0, request_id="fill-segments",
                                actor="测试", reason="补齐缺样段", source="逐户分时核对")
        self.assertEqual(edited["missing_cells"], 0)
        self.assertEqual(edited["total_mwh"], "62.50")
        adopted = decisions.confirm(self.dsn, cid, expected_revision=1, expected_current=edited["current_adoption_id"],
                                    request_id="adopt-segments", actor="测试")
        self.assertEqual(adopted["params"]["reference_segments"], plan["params"]["reference_segments"])
        for row in adopted["users"]:
            expected = [v if v is not None else "0.25" for v in users[row["user_code"]]["values"]]
            self.assertEqual(row["final"], expected)

    def test_segmented_manual_plan_rejects_invalid_boundaries_and_dates(self):
        request = dict(market="guangdong", portfolio="样本", delivery_date=date(2026, 11, 27),
                       cutoff=datetime.fromisoformat("2026-11-26T10:00+08:00"), scope="roster")
        segments = [{"start_hour": 0, "end_hour": 10, "reference_dates": [self.old]},
                    {"start_hour": 10, "end_hour": 15, "reference_dates": [self.mid]},
                    {"start_hour": 15, "end_hour": 24, "reference_dates": [self.old]}]
        for index, change in [(0, {"start_hour": 1}), (1, {"end_hour": 10}), (1, {"start_hour": 9}),
                              (1, {"start_hour": 11}), (2, {"end_hour": 23}), (1, {"reference_dates": []}),
                              (2, {"reference_dates": [self.mid]}), (1, {"reference_dates": [self.mid] * 2}),
                              (1, {"reference_dates": ["2026-11-26"]})]:
            with self.subTest(index=index, change=change), self.assertRaises(ValueError):
                bad = [s | change if i == index else s for i, s in enumerate(segments)]
                candidates.generate(self.dsn, **request, reference_segments=bad)
        for options in ({"reference_dates": [date.fromisoformat(self.mid)]},
                        {"min_days": 2}, {"method": candidates.PROVINCE_WEATHER_METHOD}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                candidates.generate(self.dsn, **request, reference_segments=segments, **options)

        def generate(plan):
            model = entrypoints.RosterForecastRequest(**request, reference_segments=plan)
            return candidates.generate(self.dsn, **model.model_dump())

        saved = generate(segments)
        self.assertEqual(saved["params"]["reference_segments"], segments)
        for invalid in (segments[:2], [*segments[:2], segments[2] | {"reference_dates": [self.new]}],
                        [segments[0] | {"end_hour": True}, *segments[1:]]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                generate(invalid)

    def test_user_history_shows_the_fifteen_days_seen_at_the_frozen_cutoff(self):
        history = recent_load.history(self.dsn, self.candidate, "甲", days=15)
        self.assertEqual((history["latest_date"], history["window_start"]), ("2026-11-20", "2026-11-06"))
        self.assertEqual(len(history["days"]), 15)
        by_date = {row["date"]: row for row in history["days"]}
        self.assertTrue(by_date["2026-11-20"]["reference"])
        self.assertTrue(by_date["2026-11-13"]["reference"])
        self.assertFalse(by_date["2026-11-06"]["reference"])
        self.assertEqual(by_date["2026-11-13"]["status"], "complete")
        self.assertEqual(by_date["2026-11-06"]["values"][:2], ["1", "1"])
        self.assertEqual(history["model_values"], next(
            row["values"] for row in self.candidate["users"] if row["user_code"] == "甲"))
        self.assertIsNone(history["name"])

        partial = recent_load.history(self.dsn, self.candidate, "乙", days=15)
        partial_by_date = {row["date"]: row for row in partial["days"]}
        self.assertEqual(partial_by_date["2026-11-13"]["status"], "partial")
        self.assertEqual(partial_by_date["2026-11-13"]["values"][0], None)
        self.assertEqual(partial_by_date["2026-11-06"]["status"], "missing")
        self.assertEqual(partial_by_date["2026-11-20"]["status"], "complete")
        from src.markets.guangdong import store
        facts = [{"reading_date": date.fromisoformat(self.new), "record_status": "PARTIAL", "amounts": None}]
        with patch.object(store, "_user_days", return_value=facts):
            last = recent_load.history(self.dsn, self.candidate, "乙", days=1)["days"][0]
        self.assertEqual((last["status"], last["values"], last["total_mwh"]), ("partial", [None] * 24, None))

        with self.assertRaises(LookupError):
            recent_load.history(self.dsn, self.candidate, "未入范围", days=15)
        with self.assertRaisesRegex(ValueError, "1 至 31"):
            recent_load.history(self.dsn, self.candidate, "甲", days=0)

    def test_bank_distinguishes_across_dates_and_scope(self):
        result = evidence.sample_library(self.candidate, self.old)
        self.assertEqual(result["selected_date"], self.old)
        self.assertEqual(result["snapshot_id"], "S1")
        self.assertEqual(result["dates"], [
            {"date": self.new, "used": 1, "qualified_only": 1, "rejected": 1, "limit": 0, "scope": 0},
            {"date": self.mid, "used": 2, "qualified_only": 0, "rejected": 1, "limit": 0, "scope": 0},
            {"date": self.old, "used": 1, "qualified_only": 0, "rejected": 1, "limit": 1, "scope": 0},
        ])
        self.assertEqual({r["user_code"]: r["status"] for r in result["users"]},
                         {"甲": "limit", "乙": "rejected", "丙": "used"})
        with self.assertRaises(LookupError):
            evidence.sample_library(self.candidate, "2026-11-19")
        mismatch = {"user_code": "丁", "meter_scope": None, "reference_dates": [],
                    "rejected_dates": [], "gap": "同一户计量范围有冲突"}
        roster = {**self.candidate, "users": [mismatch]}
        self.assertTrue(all(day["scope"] == 1 for day in evidence.sample_library(roster)["dates"]))

    def test_frozen_roster_and_correction_must_match_the_forecast(self):
        from src.forecast.reference_days import available_dates
        args = dict(market="guangdong", portfolio="样本", delivery_date=date(2026, 11, 27),
                    cutoff=datetime.fromisoformat("2026-11-26T10:00+08:00"), scope="roster")
        with self.assertRaisesRegex(ValueError, "组合"):
            available_dates(self.dsn, **(args | {"portfolio": "其他"}), roster_version=self.candidate["roster_version"])
        with self.assertRaisesRegex(ValueError, "交付日"):
            candidates.generate(self.dsn, **(args | {"delivery_date": date(2026, 11, 28)}),
                                reference_dates=[date.fromisoformat(self.mid)], correction_of=self.candidate["candidate_id"])

    def test_sample_fallbacks_complete_short_users_from_their_own_days(self):
        request = dict(market="guangdong", portfolio="样本", delivery_date=date(2026, 11, 27),
                       cutoff=datetime.fromisoformat("2026-11-26T10:00+08:00"), scope="roster",
                       method=candidates.MANUAL_REFERENCE_METHOD, lookback_days=21,
                       reference_dates=[date(2026, 11, 13)])
        options = candidates.sample_fallback_options(
            self.dsn, **{key: value for key, value in request.items() if key != "method"}, limit=5,
        )
        [short] = options["users"]
        long_window = {k: value for k, value in request.items() if k != "method"}
        long_window["lookback_days"] = 10**30
        self.assertEqual(candidates.sample_fallback_options(self.dsn, **long_window, limit=5), options)
        one = candidates.sample_fallback_options(self.dsn, **long_window, limit=1)
        self.assertEqual(one["users"][0]["options"], short["options"][:1])
        self.assertEqual((short["user_code"], short["missing_days"]), ("乙", 1))
        self.assertEqual(short["options"][0]["date"], self.new)
        self.assertEqual(short["options"][0]["values"][:2], ["0", "4"])
        with self.assertRaisesRegex(ValueError, "重复"):
            candidates.generate(self.dsn, **request, sample_fallbacks={"乙": [date.fromisoformat(self.new)],
                                                                       " 乙": [date.fromisoformat(self.new)]})
        auto = candidates.generate(self.dsn, **request, fill_missing_samples=True)
        self.assertTrue({"date_from", "date_to"}.isdisjoint(auto["input"]))
        [user] = [row for row in auto["users"] if row["user_code"] == "乙"]
        self.assertIsNone(user["gap"])
        self.assertEqual(user["reference_dates"], [self.new])
        self.assertEqual(user["values"][:2], ["0", "4"])
        self.assertEqual(auto["shared_reference_dates"], [self.mid])
        self.assertEqual(auto["reference_window_dates"], [self.mid, self.new])
        self.assertEqual(auto["params"]["sample_fallbacks"], {"乙": [self.new]})
        self.assertEqual(auto["coverage"], {"members": 3, "covered": 3, "missing": 0})
        explicit = candidates.generate(
            self.dsn, **request, sample_fallbacks={"乙": [date.fromisoformat(self.new)]},
        )
        [same] = [row for row in explicit["users"] if row["user_code"] == "乙"]
        self.assertEqual((same["reference_dates"], same["values"]), (user["reference_dates"], user["values"]))
        library = evidence.sample_library(auto, self.new)
        second = next(row for row in library["dates"] if row["date"] == self.new)
        self.assertEqual((second["used"], second["unused"]), (1, 2))

    def test_zero_partial_and_revision_keep_exact_source(self):
        result = evidence.calculation(self.dsn, self.candidate, "甲")
        self.assertEqual(result["hours"][0]["calculated_mwh"], "0")
        expected = [{"date": self.new, "mwh": "2"}, {"date": self.mid, "mwh": "3"}]
        hour = result["hours"][1]
        self.assertEqual((hour["terms"], hour["divisor"], hour["calculated_mwh"]), (expected, 2, "2.5"))
        self.assertEqual((hour["covered_users"], hour["group_sum_mwh"]), (2, "6.5"))
        self.assertTrue(all(h["matches"] and h["group_matches"] for h in result["hours"]))
        gap = evidence.calculation(self.dsn, self.candidate, "乙")
        self.assertEqual(gap["samples"][0]["values"][0], "0")
        self.assertEqual(gap["samples"][1]["status"], "rejected")
        self.assertEqual(gap["samples"][1]["values"][:2], [None, "8"])
        self.assertIsNone(gap["samples"][-1]["record_status"])
        self.assertTrue(all(not h["terms"] and h["calculated_mwh"] is None for h in gap["hours"]))
        with self.assertRaises(LookupError):
            evidence.calculation(self.dsn, self.candidate, "未入范围")
        changed = {**self.candidate, "input": {**self.candidate["input"], "snapshot_id": "S2"}}
        with self.assertRaisesRegex(ValueError, "快照不一致"):
            evidence.calculation(self.dsn, changed, "甲")

    def test_province_weather_evidence_keeps_one_selection_and_each_users_gaps(self):
        users = [u for u in self.candidate["users"] if u["user_code"] in ("甲", "乙")]
        complete = next(u for u in users if u["user_code"] == "甲")
        shared = [self.new, self.mid]
        candidate = {**self.candidate, "method": candidates.PROVINCE_WEATHER_METHOD,
            "params": {"lookback_days": 21}, "shared_reference_dates": shared, "users": users,
            "hours": [{**h, "observed_mwh": complete["values"][i]} for i, h in enumerate(self.candidate["hours"])],
            "weather_selection": {"selected_dates": shared, "reason": None, "excluded_days": [],
                "ranked_days": [{"date": day, "distance": "0.8" if day in shared else "2.1", "selected": day in shared}
                                for day in (self.new, self.mid, self.old)]}}
        new = evidence.sample_library(candidate)
        self.assertEqual(new["selected_date"], self.new)
        self.assertEqual(new["dates"][0]["qualified_only"], 1)
        self.assertEqual(new["dates"][2]["weather_out"], 2)
        self.assertNotIn("limit", new["dates"][0])
        calc = evidence.calculation(self.dsn, candidate, "甲")
        self.assertEqual(calc["hours"][1]["terms"], [{"date": self.new, "mwh": "2"}, {"date": self.mid, "mwh": "3"}])
        self.assertTrue(all(h["matches"] and h["group_matches"] for h in calc["hours"]))
        self.assertIn("2.1", calc["samples"][2]["reason"])
        partial = evidence.calculation(self.dsn, candidate, "乙")
        self.assertEqual([s["status"] for s in partial["samples"]], ["qualified_only", "rejected", "weather_out"])
        self.assertIsNone(partial["hours"][1]["calculated_mwh"])
        with self.assertRaisesRegex(ValueError, "选样记录"):
            evidence.sample_library({**candidate, "weather_selection": None})
        with self.assertRaisesRegex(ValueError, "气象排名"):
            evidence.sample_library({**candidate, "weather_selection": {**candidate["weather_selection"], "ranked_days": []}})

    def test_manual_dates_explain_partial_users_with_no_weather_ranking(self):
        doc = candidates.generate(
            self.dsn, market="guangdong", portfolio="样本", delivery_date=date(2026, 11, 27),
            cutoff=datetime.fromisoformat("2026-11-26T10:00+08:00"), scope="roster",
            reference_dates=[date.fromisoformat(self.mid), date.fromisoformat(self.new)],
        )
        result = evidence.sample_library(doc, self.mid)
        self.assertEqual(result["shared_reference_dates"], [self.new, self.mid])
        self.assertIsNone(result["reference_basis"])
        self.assertEqual(result["dates"][1], {"date": self.mid, "used": 1, "qualified_only": 1, "rejected": 1, "scope": 0})
        calc = evidence.calculation(self.dsn, doc, "甲")
        self.assertEqual(calc["hours"][1]["divisor"], 2)
        self.assertEqual(calc["hours"][1]["calculated_mwh"], "2.5")
        self.assertTrue(all(h["matches"] and h["group_matches"] for h in calc["hours"]))
        gap = evidence.calculation(self.dsn, doc, "乙")
        self.assertEqual([s["status"] for s in gap["samples"]], ["qualified_only", "rejected"])
        self.assertTrue(all(h["model_mwh"] is None and h["matches"] for h in gap["hours"]))
        with self.assertRaisesRegex(ValueError, "人工选择的日期"):
            evidence.sample_library({**doc, "shared_reference_dates": [self.mid]})

    def test_segmented_evidence_and_reports_replay_each_hours_frozen_dates(self):
        # Day 20 serves both groups. 乙 can use it in the outer hours even though the middle group is short.
        segments = [{"start_hour": 0, "end_hour": 1, "reference_dates": [self.new]},
                    {"start_hour": 1, "end_hour": 2, "reference_dates": [self.new, self.mid]},
                    {"start_hour": 2, "end_hour": 24, "reference_dates": [self.new]}]
        candidate = candidates.generate(
            self.dsn, market="guangdong", portfolio="样本", delivery_date=date(2026, 11, 27),
            cutoff=datetime.fromisoformat("2026-11-26T10:00+08:00"), scope="roster", reference_segments=segments,
        )
        library = evidence.sample_library(candidate, self.new)
        full = evidence.calculation(self.dsn, candidate, "甲")["hours"]
        self.assertEqual(library["reference_segments"], segments)
        self.assertIn("02:00–24:00", next(u["reason"] for u in library["users"] if u["user_code"] == "乙"))
        self.assertTrue(all(h["matches"] and h["group_matches"] for h in full))
        self.assertEqual([h["divisor"] for h in full[:3]], [1, 2, 1])
        self.assertEqual([h["calculated_mwh"] for h in full[:3]], ["0", "2.5", "1"])
        partial = evidence.calculation(self.dsn, candidate, "乙")["hours"]
        self.assertEqual(partial[1]["qualified_dates"], [self.new])
        self.assertEqual(partial[1]["terms"], [])
        self.assertIsNone(partial[1]["model_mwh"])
        self.assertTrue(all(h["matches"] for h in partial))
        actuals = {"甲": [Decimal(7)] * 24}
        attribution = review.hourly_attribution(candidate, actuals, model_codes={"甲"})
        self.assertEqual([h["contributors"][0]["reference_dates"] for h in attribution[:3]],
                         [[self.new], [self.new, self.mid], [self.new]])
        forecast = daily_reports.candidate_report(self.dsn, candidate["candidate_id"])
        focused = daily_reports.candidate_review_report(self.dsn, candidate["candidate_id"], 1, focus=True)
        self.assertEqual([r["date"] for r in forecast["report_context"]["reference_days"]], [self.new, self.mid])
        self.assertEqual([r["date"] for r in focused["curve"]["reference_days"]], [self.new, self.mid])
        for report, exporter in ((forecast, report_csv.candidate_csv_text), (focused, report_csv.focus_csv_text)):
            self.assertEqual(report["reference_segments"], segments)
            rows = list(csv.reader(StringIO(exporter(report))))
            self.assertIn(["分段参考日", "01:00–02:00", self.new + "、" + self.mid], rows)
        sample = next(u for u in forecast["reference_samples"] if u["user_code"] == "乙")
        self.assertEqual(sample["reference_segments"][1]["reference_dates"], [self.new])
        self.assertTrue(sample["reference_segments"][1]["gap"])

    def test_segmented_adoption_distinguishes_fallback_days_and_trader_zero(self):
        segments = [{"start_hour": 0, "end_hour": 9, "reference_dates": [self.new]},
                    {"start_hour": 9, "end_hour": 17, "reference_dates": [self.old]},
                    {"start_hour": 17, "end_hour": 24, "reference_dates": [self.new]}]
        candidate = candidates.generate(
            self.dsn, market="guangdong", portfolio="样本", delivery_date=date(2026, 11, 27),
            cutoff=datetime.fromisoformat("2026-11-26T10:00+08:00"), scope="roster", reference_segments=segments,
            fill_missing_samples=True, zeroed_users=["乙"], zero_basis="人工确认停用",
        )
        replacement = evidence.calculation(self.dsn, candidate, "丙")
        self.assertEqual([replacement["hours"][h]["qualified_dates"] for h in (8, 9, 17)],
                         [[self.mid], [self.old], [self.mid]])
        self.assertTrue(all(h["matches"] and h["group_matches"] for h in replacement["hours"]))
        zeroed = evidence.calculation(self.dsn, candidate, "乙")
        self.assertEqual(zeroed["zero_basis"], "人工确认停用")
        self.assertTrue(all(h["matches"] and h["calculated_mwh"] == "0" and not h["terms"] for h in zeroed["hours"]))
        cid = candidate["candidate_id"]
        draft = decisions.draft(self.dsn, cid)
        adoption = decisions.confirm(self.dsn, cid, expected_revision=0, expected_current=draft["current_adoption_id"],
                                     request_id="audit-segment-zero", actor="测试")
        report = daily_reports.forecast_report(self.dsn, adoption["adoption_id"])
        self.assertEqual(report["reference_segments"], segments)
        self.assertEqual([r["date"] for r in report["report_context"]["reference_days"]], [self.new, self.old])
        rows = list(csv.reader(StringIO(daily_reports.adopted_csv(self.dsn, adoption["adoption_id"]))))
        subgroup = next(row[-1] for row in rows if row and row[0] == "丙")
        self.assertIn("00:00–09:00 " + self.mid, subgroup)
        self.assertIn("09:00–17:00 " + self.old, subgroup)
