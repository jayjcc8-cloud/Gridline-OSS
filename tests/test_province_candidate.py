"""The candidate uses one provincial selection, even for users with different histories."""

import argparse
from contextlib import redirect_stdout
import csv
from datetime import date, datetime, time, timedelta
import gzip
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import psycopg

from tests.db_fixture import temporary_database

from src.forecast import candidates, daily_reports, decisions, entrypoints, reference_days
from src.local_db import ROOT
from src.markets.guangdong import store, weather_comparison, weather_similarity, weather_weights
from src.portfolio.rosters import import_roster, resolve_latest


class ProvinceCandidateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = cls.enterClassContext(temporary_database("province_candidate"))
        cls.request = dict(market="guangdong", portfolio="构造组合", delivery_date=date(2026, 11, 26),
                           cutoff=datetime.fromisoformat("2026-11-25T10:00+08:00"), scope="roster",
                           lookback_days=8, method=candidates.PROVINCE_WEATHER_METHOD)
        with psycopg.connect(cls.dsn) as conn:
            conn.execute((ROOT / "src/markets/guangdong/schema.sql").read_text())
            conn.execute("""INSERT INTO archive_snapshots (snapshot_id,ingested_at,date_from,date_to,summary)
                VALUES ('S','2026-11-24T23:00+08:00','2026-11-15','2026-11-22','{}')""")
            conn.execute("INSERT INTO settlement_batches VALUES ('S',1)")
            conn.execute("""INSERT INTO semantics_confirmations
                (confirmation_id,imported_at,unit,measure_type,interval_semantics,status,version)
                VALUES ('C','2026-11-20T10:00+08:00','MWh','ENERGY','HOUR_STARTING','APPLIED','v1')""")
            for user, day, mwh in (("甲",17,3), ("甲",18,6), ("甲",20,0), ("甲",22,5), ("乙",17,9), ("乙",20,10),
                                   ("丙",16,1), ("丙",22,1)):
                d = date(2026, 11, day)
                conn.execute("INSERT INTO settlement_day_versions VALUES (%s,%s,1,NULL,'VALID',NULL,'{}')", (user,d))
                conn.execute("INSERT INTO settlement_curve_versions VALUES (%s,%s,1,NULL,%s)", (user,d,[mwh]*24))
        with TemporaryDirectory() as directory:
            file = Path(directory)/"roster.json"
            file.write_text(json.dumps({
                "market":"guangdong", "portfolio":"构造组合", "batch_id":"基准", "kind":"baseline",
                "baseline_date":"2026-11-01", "known_at":"2026-11-02T09:00+08:00",
                "evidence":"构造合同", "known_at_evidence":"收件时刻", "records":[{
                    "relation_id":"1", "version":1, "user_code":"甲", "scope":"settlement_user",
                    "source_row":"1", "valid_from":"2026-11-01", "valid_to":None,
                    "weather_city_id":"GD_440100", "weather_city_evidence":"构造的计量点属地证明",
                }, {
                    "relation_id":"2", "version":1, "user_code":"乙", "scope":"settlement_user",
                    "source_row":"2", "valid_from":"2026-11-01", "valid_to":None,
                    "weather_city_id":"GD_440100", "weather_city_evidence":"构造的计量点属地证明",
                }, {
                    "relation_id":"3", "version":1, "user_code":"丙", "scope":"settlement_user",
                    "source_row":"3", "valid_from":"2026-11-01", "valid_to":None,
                    "weather_city_id":"GD_440300", "weather_city_evidence":"构造的计量点属地证明",
                }],
            }, ensure_ascii=False))
            import_roster(cls.dsn, file)
            roster = json.loads(file.read_text())
            file.write_text(json.dumps(dict(roster, portfolio="单户组合", records=roster["records"][:1])))
            import_roster(cls.dsn, file)

    def forecast(self, **overrides):
        args = self.request | overrides
        return candidates.generate(self.dsn, **entrypoints.RosterForecastRequest(**args).model_dump())

    def test_weight_history_keeps_latest_arrival_and_latest_usable_revision(self):
        start, zero, latest = (date(2026, 11, d) for d in (17, 20, 22))
        with psycopg.connect(self.dsn) as conn:
            conn.execute("SET LOCAL search_path TO gd_settlement, pg_catalog")

            def history(revision, before=date(2026, 11, 23)):
                source = dict(revision=revision, date_from=start, date_to=latest)
                return store.portfolio_weight_history(conn, source, before, ["甲", "乙"])

            # On the 22nd only one member has arrived. On the 20th 甲 has 24 real zeroes.
            self.assertEqual(set(history(1)["甲"]), {zero, latest})
            self.assertEqual(set(history(1, latest)["甲"]), {zero})
            conn.execute("""INSERT INTO archive_snapshots (snapshot_id,ingested_at,date_from,date_to,summary)
                            VALUES ('S2','2026-11-25T10:00+08:00',%s,%s,'{}')""", (start, latest))
            conn.execute("INSERT INTO settlement_batches VALUES ('S2',2)")
            conn.execute("""UPDATE settlement_curve_versions SET next_revision=2
                            WHERE reading_date=%s AND electricity_user_code='甲'""", (zero,))
            conn.execute("INSERT INTO settlement_curve_versions VALUES ('甲',%s,2,NULL,%s)", (zero, [-1]*24))
            self.assertEqual(set(history(2)["甲"]), {start, latest})
            self.assertEqual(set(history(1)["甲"]), {zero, latest})
            conn.rollback()

    def test_roster_options_follow_the_delivery_eve_schedule_and_keep_explicit_timestamps(self):
        settings = dict(portfolios={"hainan": ["海南零售"]}, cutoff="11:00",
                        cutoff_through={"2025-12-27": "10:00", "2025-12-28": "09:00"})
        with (patch.object(reference_days, "local_connection", return_value=self.dsn),
              patch.object(reference_days.schedule, "configured_settings", return_value=settings) as load):
            day = date(2025, 12, 30)
            exact = datetime.fromisoformat("2025-12-29T01:50:00.123456+00:00")
            old = reference_days.roster_options("hainan", day, exact)
            self.assertEqual((old["cutoff"], old["cutoff_basis"]), (exact.isoformat(), "explicit"))
            load.assert_not_called()
            for n, hour in ((28, "10"), (29, "09"), (30, "11")):
                row = reference_days.roster_options("hainan", day.replace(day=n), portfolio="海南零售")
                self.assertEqual(row["cutoff_basis"], "schedule")
                self.assertEqual(row["cutoff"], f"2025-12-{n-1}T{hour}:00:00+08:00")
            for market, portfolio in (("guangdong", None), ("hainan", "另一业务盘")):
                row = reference_days.roster_options(market, day, portfolio=portfolio)
                self.assertEqual((row["cutoff"], row["cutoff_basis"]), (None, "manual"))

        timing = {k: self.request[k] for k in ("delivery_date", "cutoff")}
        with patch.object(reference_days, "local_connection", return_value=self.dsn):
            gd = reference_days.roster_options("guangdong", **timing)["weight_options"]
            hn = reference_days.roster_options("hainan", **timing)["weight_options"]
        self.assertEqual(gd["portfolio_actuals"], "组合最近完整实绩")
        self.assertEqual(hn["portfolio_actuals"], "地市等权（试算）")
        self.assertEqual(set(gd) - set(hn), {"published_city_consumption"})
        self.assertIn("roster_city_actuals", hn)
        request = dict(**timing, market="hainan", portfolio="海南零售", scope="roster",
                       reference_dates=[date(2026, 11, 17)], weight_basis="published_city_consumption")
        for call in (reference_days.reference_weather_data, candidates.generate):
            with self.subTest(call=call.__name__), self.assertRaisesRegex(ValueError, "不支持城市权重"):
                call(self.dsn, **request)

    def test_same_dates_for_every_member_and_fixed_source(self):
        selected = ["2026-11-20", "2026-11-18"]
        def rank(**kwargs):
            self.assertEqual(kwargs["candidate_dates"], [date(2026,11,d) for d in (20,18,17)])
            return {"status":"ready", "reason":None, "selected_dates":selected, "ranked_days":[],
                    "excluded_days":[], "weather_version":"GW_test", "target":{}, "weights":kwargs["weights"],
                    "distance_method":{}}
        with patch("src.markets.guangdong.weather_similarity.select_reference_days", side_effect=rank) as chooser:
            doc = self.forecast(weight_basis="published_city_consumption")
            self.assertEqual(chooser.call_count, 1)
            self.assertEqual(doc["day_type"], "工")
            self.assertEqual(doc["shared_reference_dates"], selected)
            self.assertEqual(doc["input"]["window_end"], "2026-11-22")
            rows = {r["user_code"]:r for r in doc["users"]}
            self.assertEqual(rows["甲"]["values"], ["3"]*24)
            self.assertEqual(rows["乙"]["reference_dates"], [selected[0]])
            self.assertEqual(rows["乙"]["values"], [None]*24)
            self.assertEqual(rows["乙"]["rejected_dates"], [{"date":selected[1], "reason":"未到件"}])
            self.assertEqual(doc["coverage"], {"members":3, "covered":1, "missing":2})
            self.assertEqual(doc["observed_mwh"], "72")
            self.assertIsNone(doc["total_mwh"])
            self.assertEqual(doc, self.forecast(weight_basis="published_city_consumption"))
            self.assertEqual(doc, candidates.read(self.dsn, doc["candidate_id"]))
            roster = self.forecast(weight_basis="published_city_consumption")
            self.assertFalse(roster["adoptable"])
            self.assertEqual(decisions._scope(roster)[-1], "trial")

    def test_manual_weather_readonly_weights_and_partial_days(self):
        args = {k: v for k, v in self.request.items() if k not in {"lookback_days", "method"}}
        reference = date(2026, 11, 20)
        with psycopg.connect(self.dsn) as conn:
            before = conn.execute("SELECT count(*) FROM portfolio.roster_versions").fetchone()
        gap = reference_days.reference_weather_data(self.dsn, **args, reference_dates=[reference])
        self.assertEqual(gap["weight_basis"], "portfolio_actuals")
        self.assertIn("共同日期", gap["weight_gap"])
        self.assertEqual(gap["references"][0]["hours"], [])
        with patch.object(weather_comparison, "compare_days", return_value=({}, [])) as compare:
            public = reference_days.reference_weather_data(self.dsn, **args, reference_dates=[reference, reference],
                                                      weight_basis="published_city_consumption")
            self.assertIsNone(public["weight_gap"])
            self.assertEqual(compare.call_args.args[1], [reference])
        with self.assertRaises(ValueError):
            reference_days.reference_weather_data(self.dsn, **args, reference_dates=[args["cutoff"].date()])
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM portfolio.roster_versions").fetchone(), before)

    def test_weights_unavailable_and_replay_constraints(self):
        with patch("src.markets.guangdong.weather_similarity.select_reference_days") as choose:
            doc = self.forecast()
            choose.assert_not_called()
        self.assertEqual(doc["weather_selection"]["status"], "missing_weights")
        self.assertTrue(doc["weather_selection"]["reason"])
        self.assertEqual(doc["shared_reference_dates"], [])
        self.assertEqual(doc["coverage"]["covered"], 0)
        self.assertIsNone(doc["observed_mwh"])
        self.assertTrue(all(row["values"] == [None]*24 and row["gap"] for row in doc["users"]))
        for change in ({"min_days":2}, {"reference_dates":[]}, {"cutoff":datetime.fromisoformat("2026-11-26T00:00+08:00")}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                candidates.generate(self.dsn, **(self.request | change))

    def use_synthetic_weather(self, *references, receipts=None):
        """Supply hourly input without reading the operator's archive."""
        archive = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(weather_similarity, "ARCHIVE_DIR", archive))
        arrival = "2026-11-25T08:00:00+08:00"
        issued = "2026-11-25T06:00:00+08:00"
        for mode, dates in (("forecasts", [self.request["delivery_date"]]), ("observations", references)):
            rows = []
            for day in dates:
                for city in sorted(weather_similarity.CITY_IDS):
                    for hour in range(24):
                        rows.append({
                            "location_id": city,
                            "valid_time": datetime.combine(day, time(hour), weather_similarity.LOCAL).isoformat(),
                            "source_version": f"fixture-{mode}", "available_at": arrival,
                            "ingested_at": (receipts or {}).get(mode, arrival),
                            "variables_and_units": json.dumps({"units": {"temperature_2m": "°C", "apparent_temperature": "°C",
                                                                        "relative_humidity_2m": "%", "shortwave_radiation": "W/m²",
                                                                        "precipitation": "mm"},
                                                              "temperature_2m": 18 + hour % 4, "apparent_temperature": 19 + hour % 4,
                                                              "relative_humidity_2m": 60, "shortwave_radiation": 0, "precipitation": 0,
                                                              "model": "ERA5", "fetched_at": arrival}),
                        })
                        if mode == "forecasts":
                            rows[-1].update(issued_at=issued, model_name="GFS")
            with gzip.open(archive / f"weather_{mode}.csv.gz", "wt", encoding="utf-8", newline="") as stream:
                writer = csv.DictWriter(stream, rows[0].keys())
                writer.writeheader()
                writer.writerows(rows)

    def test_provincial_selection_requires_received_forecast_and_observations(self):
        cutoff = self.request["cutoff"]
        second = timedelta(seconds=1)
        self.use_synthetic_weather(date(2026, 11, 17), receipts={
            "forecasts": cutoff.isoformat(), "observations": (cutoff + second).isoformat(),
        })
        early = self.forecast(portfolio="单户组合", cutoff=cutoff - second)
        pending = self.forecast(portfolio="单户组合")
        ready = self.forecast(portfolio="单户组合", cutoff=cutoff + second)
        self.assertEqual(early["weather_selection"]["status"], "missing_target_weather")
        self.assertEqual(pending["weather_selection"]["status"], "missing_reference_weather")
        self.assertFalse(early["adoptable"] or pending["adoptable"])
        self.assertTrue(ready["adoptable"])
        self.assertEqual(ready["weather_selection"]["target"]["available_at"], cutoff.isoformat())
        self.assertEqual(ready["shared_reference_dates"], ["2026-11-17"])
        self.assertEqual(candidates.read(self.dsn, pending["candidate_id"]), pending)
        trial = self.forecast(portfolio="单户组合", weight_basis="published_city_consumption")
        self.assertEqual(trial["weather_selection"]["status"], "ready")
        self.assertFalse(trial["adoptable"])

    def test_manual_reports_keep_the_chosen_weight_and_the_original_gap(self):
        self.use_synthetic_weather(date(2026, 11, 17))
        group = "缺少属地的代理组"
        with TemporaryDirectory() as folder:
            source = Path(folder) / "roster.json"
            source.write_text(json.dumps({
                "market": "guangdong", "portfolio": group, "batch_id": "测试基准", "kind": "baseline",
                "baseline_date": "2026-11-01", "known_at": "2026-11-02T09:00+08:00",
                "evidence": "测试名单", "known_at_evidence": "收件时刻", "records": [{
                    "relation_id": "1", "version": 1, "user_code": "甲", "scope": "settlement_user",
                    "source_row": "1", "valid_from": "2026-11-01",
                }],
            }))
            import_roster(self.dsn, source)
        request = dict(portfolio=group, scope="roster", method=candidates.MANUAL_REFERENCE_METHOD,
                       reference_dates=[date(2026, 11, 17)], lookback_days=None)
        missing = self.forecast(**request)
        public = self.forecast(**request, weight_basis="published_city_consumption")
        evidence = missing["reference_weather"]
        self.assertIn("用电城市", evidence["weight_gap"])
        self.assertEqual(evidence["weights"]["basis"], "portfolio_actuals")
        self.assertIsNone(public["reference_weather"]["weight_gap"])
        self.assertFalse(public["adoptable"])
        self.assertNotEqual(missing["candidate_id"], public["candidate_id"])
        args = {key: self.request[key] for key in ("market", "delivery_date", "cutoff")}
        with patch.object(weather_weights, "comparison_weights", side_effect=AssertionError("重新计算了冻结权重")):
            report = daily_reports.candidate_report(self.dsn, missing["candidate_id"])["report_context"]
            trial = daily_reports.candidate_report(self.dsn, public["candidate_id"])["report_context"]
            replay = reference_days.reference_weather_data(
                self.dsn, **args, portfolio=group, scope="roster", reference_dates=request["reference_dates"],
                weight_from_candidate=missing["candidate_id"])
            self.assertEqual(replay["weight_gap"], evidence["weight_gap"])
            self.assertEqual(self.forecast(**request, weight_from_candidate=missing["candidate_id"]), missing)
        with self.assertRaisesRegex(ValueError, "已移除"):
            reference_days.reference_weather_data(self.dsn, **args, portfolio=group, scope="sample",
                                                  reference_dates=[], weight_from_candidate=missing["candidate_id"])
        self.assertEqual(public, self.forecast(**request, weight_basis="published_city_consumption",
                                               weight_from_candidate=missing["candidate_id"]))
        published = public["reference_weather"]
        late = {**published, "weights": {**published["weights"], "available_at": "2026-11-26T10:00+08:00"}}
        with patch.object(candidates, "read", return_value={**public, "reference_weather": late}):
            delayed = reference_days.reference_weather_data(
                self.dsn, **args, portfolio=group, scope="roster", reference_dates=request["reference_dates"],
                weight_basis="published_city_consumption", weight_from_candidate=public["candidate_id"])
        self.assertIn("资料截止时", delayed["weight_gap"])
        self.assertEqual(delayed["references"][0]["hours"], [])
        self.assertEqual(delayed["weights"]["version"], published["weights"]["version"])
        self.assertIsNone(late["weight_gap"])
        self.assertEqual(report["weather"]["status"], "missing")
        self.assertEqual(report["weather"]["reason"], evidence["weight_gap"])
        self.assertEqual(report["reference_days"][0]["weather"]["reason"], evidence["weight_gap"])
        self.assertEqual(trial["weather"]["weight_basis"], "published_city_consumption")
        self.assertEqual(trial["weather"]["weight_version"], public["reference_weather"]["weights"]["version"])
        self.assertEqual(trial["weather"]["status"], "available")

    def test_reports_complete_a_missing_portfolio_mix_from_profile_cities(self):
        self.use_synthetic_weather(date(2026, 11, 20))
        group = "迟到名单组合"
        with TemporaryDirectory() as folder:
            source = Path(folder) / "roster.json"
            source.write_text(json.dumps({
                "market": "guangdong", "portfolio": group, "batch_id": "迟到基准", "kind": "baseline",
                "baseline_date": "2026-11-01", "known_at": "2026-11-26T09:00+08:00",
                "evidence": "迟到名单", "known_at_evidence": "收件时刻", "records": [{
                    "relation_id": code, "version": 1, "user_code": code, "scope": "settlement_user",
                    "source_row": code, "valid_from": "2026-11-01", "valid_to": None,
                } for code in ("甲", "乙", "丙")],
            }, ensure_ascii=False))
            import_roster(self.dsn, source)
        with psycopg.connect(self.dsn) as conn:
            conn.execute("INSERT INTO gd_settlement.profile_releases VALUES ('P','S','2026-11-20T10:00+08:00',3)")
            for code, city in (("甲", "广州"), ("乙", "广州"), ("丙", "深圳")):
                conn.execute("INSERT INTO gd_settlement.profile_entries (release_id,electricity_user_code,city) VALUES ('P',%s,%s)",
                             (code, city))
            roster = resolve_latest(conn, "guangdong", group, date(2026, 11, 26))
        request = {**self.request, "portfolio": group, "method": candidates.MANUAL_REFERENCE_METHOD,
                   "reference_dates": [date(2026, 11, 20)], "lookback_days": None,
                   "roster_version": roster["roster_version"], "weight_basis": "portfolio_actuals"}
        missing = self.forecast(**request)
        self.assertIn("用电城市", missing["reference_weather"]["weight_gap"])
        report = daily_reports.candidate_report(self.dsn, missing["candidate_id"])["report_context"]
        weather = report["weather"]
        self.assertEqual(report["weather_weight_basis"], "roster_city_actuals")
        self.assertIsNone(report["weather_weight_gap"])
        completion = report["weight_evidence"]
        self.assertEqual(completion["weights"]["basis"], "roster_city_actuals")
        self.assertEqual(completion["weights"]["observation_date"], "2026-11-22")
        self.assertEqual(weather["status"], "available")
        self.assertEqual(report["reference_days"][0]["weather"]["status"], "available")

    def test_shutdown_city_weights_preview_persistence_and_restore(self):
        group = "三户两市"
        with TemporaryDirectory() as folder:
            file = Path(folder) / "roster.json"
            records = [{"relation_id": code, "version": 1, "user_code": code, "source_row": code,
                        "scope": "settlement_user", "valid_from": "2026-11-01",
                        "weather_city_id": city, "weather_city_evidence": "计量属地"}
                       for code, city in [("甲", "GD_440100"), ("丁", "GD_440100"), ("丙", "GD_440300")]]
            file.write_text(json.dumps({"market":"guangdong", "portfolio":group, "batch_id":"初始",
                "kind":"baseline", "baseline_date":"2026-11-01", "known_at":"2026-11-02T09:00+08:00",
                "evidence":"计量合同", "known_at_evidence":"收件", "records":records}))
            import_roster(self.dsn, file)
        with psycopg.connect(self.dsn) as conn:
            conn.execute("INSERT INTO gd_settlement.settlement_day_versions VALUES ('丁','2026-11-22',1,NULL,'VALID',NULL,'{}')")
            conn.execute("INSERT INTO gd_settlement.settlement_curve_versions VALUES ('丁','2026-11-22',1,NULL,%s)", ([2]*24,))
        def remove_fixture():
            with psycopg.connect(self.dsn) as conn:
                conn.execute("DELETE FROM gd_settlement.settlement_curve_versions WHERE electricity_user_code='丁'")
                conn.execute("DELETE FROM gd_settlement.settlement_day_versions WHERE electricity_user_code='丁'")
        self.addCleanup(remove_fixture)
        args = dict(market="guangdong", scope="roster", portfolio=group, cutoff=self.request["cutoff"],
                    delivery_date=self.request["delivery_date"], reference_dates=[date(2026, 11, 22)])
        plan = candidates.generate(self.dsn, **args, shutdown_users=["甲"])
        cid = plan["candidate_id"]
        original = plan["full_roster_weather"]
        effective = plan["reference_weather"]
        self.assertEqual(original["weights"]["cities"]["GD_440100"], "168")
        self.assertEqual(effective["weights"]["cities"]["GD_440100"], "48")
        self.assertEqual(effective["weights"]["cities"]["GD_440300"], "24")
        self.assertEqual(effective["shutdown_users"], ["甲"])
        self.assertEqual(effective, decisions.draft(self.dsn, cid)["reference_weather"])
        with patch.object(store, "portfolio_weight_history", side_effect=AssertionError("重新计算了选日权重")):
            preview = reference_days.reference_weather_data(self.dsn, **(args | {"reference_dates":[]}), shutdown_users=["甲"])
            self.assertEqual(effective["weights"], preview["weights"])
        def toggle(codes, stopped, revision):
            return decisions.set_shutdown(self.dsn, cid, actor="值班员", request_id=str(revision),
                                          user_codes=codes, stopped=stopped, expected_revision=revision)
        restored = toggle(["甲"], False, 0)
        self.assertEqual(restored["reference_weather"], original)
        adjusted = toggle(["丁"], True, 1)
        self.assertEqual(adjusted["reference_weather"]["weights"]["cities"]["GD_440100"], "120")
        with patch.object(store, "portfolio_weight_history", side_effect=AssertionError("未使用已保存的修订权重")):
            self.assertEqual(adjusted, decisions.draft(self.dsn, cid))
            self.assertEqual(adjusted, toggle(["丁"], True, 1))
            adoption = decisions.confirm(self.dsn, cid, expected_revision=2, expected_current=None, request_id="采用", actor="交易员")
        self.assertEqual(toggle(["甲", "丙"], True, 2)["reference_weather"]["weight_gap"], "交付日没有参与天气加权的用户")
        self.assertEqual(toggle(["甲","丙","丁"], False, 3)["reference_weather"], original)
        report = daily_reports.forecast_report(self.dsn, adoption["adoption_id"])
        self.assertEqual(report["reference_weather"], adjusted["reference_weather"])
        self.assertEqual(report["report_context"]["weather"]["weight_version"], adjusted["reference_weather"]["weights"]["version"])
        with self.assertRaisesRegex(ValueError, "名单"):
            reference_days.reference_weather_data(self.dsn, **args, shutdown_users=["名单外"])
        published = reference_days.reference_weather_data(self.dsn, **args, weight_basis="published_city_consumption",
                                                         shutdown_users=["甲"])
        self.assertEqual(published["weights"]["version"], weather_weights.published_weights(args["cutoff"])["version"])

    def test_default_candidate_and_cli_method_and_legacy_arguments(self):
        with self.assertRaisesRegex(ValueError, "至少选择一个参考日"):
            self.forecast(method=None)
        days = [date(2026, 11, 18), date(2026, 11, 20)]
        default = self.forecast(method=None, reference_dates=days, lookback_days=None)
        self.assertEqual(default["method"], candidates.MANUAL_REFERENCE_METHOD)
        self.assertEqual(default["shared_reference_dates"], ["2026-11-20", "2026-11-18"])
        self.assertTrue(default["adoptable"])
        self.assertIsNone(default["total_mwh"])
        self.assertEqual(default["observed_mwh"], "72")
        self.assertEqual(default["coverage"], {"members": 3, "covered": 1, "missing": 2})
        users = {row["user_code"]: row for row in default["users"]}
        self.assertEqual(users["甲"]["values"], ["3"] * 24)
        self.assertEqual(users["乙"]["values"], [None] * 24)
        self.assertEqual(users["乙"]["rejected_dates"], [{"date": "2026-11-18", "reason": "未到件"}])
        self.assertEqual(default, self.forecast(method=candidates.MANUAL_REFERENCE_METHOD,
                                              reference_dates=list(reversed(days)), lookback_days=None,
                                              reference_basis="  "))
        self.assertEqual(self.forecast(method=None, weight_basis="portfolio_actuals"), self.forecast())
        legacy = self.forecast(method=None, min_days=1, max_days=1)
        self.assertEqual(legacy["method"], candidates.METHOD)
        self.assertIsNone(legacy["weather_version"])
        self.assertNotEqual(legacy["candidate_id"], default["candidate_id"])

        parser = argparse.ArgumentParser()
        entrypoints.add_commands(parser.add_subparsers(dest="action", required=True))
        args = parser.parse_args([
            "forecast-generate", "--market", "guangdong", "--portfolio", self.request["portfolio"],
            "--date", "2026-11-26", "--cutoff", "2026-11-25T10:00+08:00", "--scope", "roster",
            "--reference-dates", "2026-11-20", "2026-11-18",
        ])
        with patch.object(entrypoints, "local_connection", return_value=self.dsn), redirect_stdout(StringIO()) as out:
            entrypoints.run_command(args)
        self.assertEqual(json.loads(out.getvalue()), default)

    def test_manual_dates_checked_against_frozen_scope_and_cutoff(self):
        request = self.request | {"method": candidates.MANUAL_REFERENCE_METHOD, "lookback_days": None}
        old_day = date(2026, 11, 17)
        far = candidates.generate(self.dsn, **(request | {"delivery_date":date(2026, 12, 26)}),
                                  reference_dates=[old_day])
        self.assertEqual(far["shared_reference_dates"], ["2026-11-17"])
        self.assertNotIn("lookback_days", far["params"])
        for change, message in (
            ({"reference_dates":[]}, "至少选择"),
            ({"reference_dates":[old_day, old_day]}, "重复"),
            ({"reference_dates":[date(2026,11,19)]}, "没有合格"),
            ({"reference_dates":[date(2026,11,21)]}, "没有合格"),
            ({"reference_dates":[date(2026,11,23)]}, "归档范围"),
            ({"reference_dates":[date(2026,11,25)]}, "截止前结束"),
            ({"reference_dates":[old_day], "cutoff":datetime.fromisoformat("2026-11-26T00:00+08:00")}, "早于交付"),
            ({"reference_dates":[old_day], "min_days":1}, "省略"),
        ):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, message):
                candidates.generate(self.dsn, **(request | change))
