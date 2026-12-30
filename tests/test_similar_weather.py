import csv
import gzip
import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from src.markets import LOCAL
from src.modeling import pattern_inputs, similar_base
from src.modeling import similar_weather as weather


class HistoricalForecastErrors(TestCase):
    def setUp(self):
        self.day = date(2026, 12, 15)
        self.cutoff = datetime(2026, 12, 14, 21, tzinfo=LOCAL)
        self.past = self.day-timedelta(days=5)
        self.limit = self.cutoff-timedelta(days=5)
        self.current = {"issued_at": (self.cutoff-timedelta(hours=7)).isoformat(), "model": "GFS",
                        "source_version": "live", "available_at": self.cutoff.isoformat(), "blocks": [24.0]*4}
        self.issued = {"A": {self.day: self.current, self.past: {"blocks": [10]*4}},
                       "B": {self.day: self.current}}
        self.audit = {"weights": {"A": .75, "B": .25}, "weather_used": True}

    def test_backfilled_day_cannot_replace_forecast_available_at_historical_cutoff(self):
        rows = []
        for name, early in (("first", True), ("next", False)):
            arrived = self.limit-timedelta(hours=int(early))
            for h in range(24):
                rows.append({"model_name": "GFS", "source_version": name, "location_id": "A",
                             "issued_at": (arrived-timedelta(hours=6)).isoformat(), "available_at": arrived.isoformat(),
                             "ingested_at": (arrived if early or h else self.cutoff).isoformat(),
                             "valid_time": datetime.combine(self.past, time(h), LOCAL).isoformat(),
                             "variables_and_units": json.dumps({"temperature_2m": 20 if early else 28,
                                                                "units": {"temperature_2m": "°C"}})})
        with TemporaryDirectory() as temp:
            path = Path(temp)/"forecast.gz"
            with gzip.open(path, "wt", newline="") as dest:
                writer = csv.DictWriter(dest, fieldnames=rows[0].keys())
                writer.writeheader()
                writer.writerows(rows)
            args = path, {self.past}, self.cutoff, {"A"}
            _, strict = pattern_inputs._temperatures(*args, forecast=True, complete_batch=True,
                                                     day_cutoffs={self.past: self.limit})
            _, legacy = pattern_inputs._temperatures(*args, forecast=True)
        self.assertEqual(strict["A"][self.past]["source_version"], "first")
        self.assertEqual(legacy["A"][self.past]["source_version"], "next")

    def test_coherent_city_errors_and_unchanged_prior_day(self):
        dates = [self.past, self.past-timedelta(days=1)]
        base = {"reference_dates": dates[:1], "predictions": {"u": ["5"]*24}, "sample_fallbacks": {}}
        errors = {"A": [1, -2, 3, -4], "B": [-1, 2, -3, 4]}
        historical = []
        for n in range(4):
            limit = self.limit-timedelta(days=n)
            vintage = {**self.current, "issued_at": (limit-timedelta(hours=7)).isoformat(),
                       "available_at": limit.isoformat()}
            historical.append((self.past-timedelta(days=n), limit, vintage, errors, dict.fromkeys(errors, [25]*4)))

        def rank(pool, shifted):
            self.assertEqual(shifted["A"][self.day]["blocks"], [25, 22, 27, 20])
            self.assertEqual(shifted["B"][self.day]["blocks"], [23, 26, 21, 28])
            self.assertEqual(shifted["A"][self.past]["blocks"], [10]*4)
            return {**self.audit, "choices": {"similar": pool[1:]}}
        predict = Mock(return_value=base)
        with patch.object(weather, "_errors", return_value=historical):
            result = weather.evaluate("hainan", self.day, self.cutoff, base, dates, {"u": 1},
                                      self.issued, self.audit, rank, predict)
        self.assertEqual((result["status"], result["same_age_changed"]), ("trial", 4))
        self.assertEqual(result["same_age_exposure"]["samples"], 4)
        self.assertEqual(result["scenarios"][0]["weighted_errors_c"], [.5, -1, 1.5, -2])
        self.assertEqual(result["cities"]["A"][2]["same_band"]["days"], 0)
        self.assertEqual(self.current["blocks"], [24]*4)
        predict.assert_called_once()

    def test_matched_exposures_do_not_count_coverage_as_a_curve_warning_twice(self):
        row = {"reference_dates": ["a", "b"], "status": "review", "lost": ["u"], "gained": [],
               "scale_shift_users": ["v"]}
        rows = [row, dict(row, reference_dates=["b", "a"], gained=["w"]),
                dict(row, reference_dates=["a"], lost=[]), dict(row, lost=[], scale_shift_users=[], status="ready")]
        result = weather._exposure(rows)
        self.assertEqual(result, {"samples": 4, "distinct_choices": 2, "coverage_changed": 2, "same_coverage_review": 1,
                                  "lost_users": {"u": 2}, "gained_users": {"w": 1}, "scale_shift_users": {"v": 3}})
        self.assertEqual(weather._exposure([])["samples"], 0)

    def test_mixed_sources_and_missing_history_cannot_imply_stability(self):
        args = "hainan", self.day, self.cutoff, {}, [], {}, self.issued, self.audit, None, None
        with patch.object(weather, "_errors", return_value=[]) as errors:
            r = weather.evaluate(*args)
            self.assertEqual((r["status"], r["same_age_samples"]), ("insufficient", 0))
            self.issued["B"][self.day] = {**self.current, "model": "other"}
            self.assertEqual(weather.evaluate(*args)["status"], "insufficient")
            errors.assert_called_once()

    def test_local_lead_and_future_vintage(self):
        wrong = {**self.current, "available_at": self.cutoff.isoformat()}
        past = {c: {self.day: self.current, self.past: wrong} for c in self.issued}
        actual = {c: {self.past: [21]*4} for c in self.issued}
        with (patch.object(pattern_inputs, "_temperatures", side_effect=[({}, past), ({}, actual)]) as read,
              self.assertRaisesRegex(ValueError, "晚于")):
            list(weather._errors("guangdong", self.day, self.cutoff, set(self.issued), self.issued))
        self.assertEqual(read.call_args_list[0].kwargs["day_cutoffs"][self.past], self.limit)
        self.assertNotIn(self.day, read.call_args_list[1].kwargs["day_cutoffs"])

    def test_live_window_excludes_late_or_missing_receipts_for_both_weather_files(self):
        def write(kind, day, forecast):
            rows = []
            for tag in ("ok", "late", "unknown", "fetched"):
                arrived = self.cutoff-timedelta(hours=4 if tag == "ok" else 2)
                for h in range(24):
                    receipt = arrived.isoformat()
                    fetched = receipt
                    if not h:
                        if tag == "unknown":
                            receipt = ""
                        if tag == "late":
                            receipt = (self.cutoff+timedelta(minutes=1)).isoformat()
                        if tag == "fetched":
                            fetched = (self.cutoff+timedelta(minutes=1)).isoformat()
                    rows.append({"model_name": "GFS", "source_version": tag, "location_id": "A",
                                 "issued_at": (arrived-timedelta(hours=1)).isoformat() if forecast else "",
                                 "available_at": arrived.isoformat(), "ingested_at": receipt,
                                 "valid_time": datetime.combine(day, time(h), LOCAL).isoformat(),
                                 "variables_and_units": json.dumps({"temperature_2m": 19 if tag == "ok" else 31,
                                     "model": "obs", "fetched_at": fetched, "units": {"temperature_2m": "°C"}})})
            with gzip.open(root/f"weather_{kind}.csv.gz", "wt", newline="") as dest:
                writer = csv.DictWriter(dest, fieldnames=rows[0].keys())
                writer.writeheader()
                writer.writerows(rows)

        with TemporaryDirectory() as directory:
            root = Path(directory)
            write("forecasts", self.day, True)
            write("observations", self.past, False)
            args = "hainan", {"U": "A"}, self.day, self.cutoff, {self.past: "工"}
            with patch("src.markets.hainan.weather_comparison.ARCHIVE_DIR", root):
                obs, issued = similar_base._weather(*args, similar_base.VERSION)
                self.assertEqual(obs["A"][self.past], [19]*4)
                self.assertEqual(issued["A"][self.day]["source_version"], "ok")
                _, old = pattern_inputs.weather_window(*args, 1)
                self.assertNotEqual(old["A"][self.day]["source_version"], "ok")
                with self.assertRaises(similar_base.UnverifiedWeather):
                    similar_base._weather(*args, similar_base.LEGACY_VERSION)
