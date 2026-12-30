"""Hainan weather comparison: cutoff-safe forecast/observation selection and equal weights."""

from datetime import date, datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
import csv
import gzip
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from src.forecast.report_context import report_weather_days
from src.markets import open_meteo
from src.markets.hainan import weather_archive, weather_comparison, weather_weights
from src.markets.hainan.weather_locations import CITY_NAMES, CITIES


LOCAL = ZoneInfo("Asia/Shanghai")
CUTOFF = datetime.fromisoformat("2026-11-29T10:00:00+08:00")
FIELDS = ("apparent_temperature", "temperature_2m", "relative_humidity_2m", "precipitation", "shortwave_radiation")
UNITS = {"apparent_temperature": "°C", "temperature_2m": "°C", "relative_humidity_2m": "%",
         "precipitation": "mm", "shortwave_radiation": "W/m²"}


def _write(path, fields, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def _hours(day):
    for hour in range(24):
        local = datetime(day.year, day.month, day.day, hour, tzinfo=LOCAL)
        yield hour, local.astimezone(timezone.utc)


def _variables(model, values, *, fetched_at=None, run=None):
    payload = {"model": model, "units": {"time": "iso8601", **UNITS}, **values}
    if fetched_at:
        payload["fetched_at"] = fetched_at
    if run:
        payload["run"] = run
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class HainanWeatherArchiveTest(unittest.TestCase):
    def test_weather_timestamps_respect_explicit_offsets(self):
        expected = datetime(2026, 11, 27, 2, tzinfo=timezone.utc)
        for stamp in ("2026-11-27T10:00", "2026-11-27T10:00+08:00", "2026-11-27T02:00Z"):
            self.assertEqual(open_meteo.utc(stamp), expected)

    def setUp(self):
        self.archive = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.database = self.archive / "database"
        self.enterContext(patch.object(weather_archive, "ARCHIVE", self.archive))
        self.enterContext(patch.object(weather_archive, "DATABASE", self.database))
        self.temp_c = 20
        self.fail_runs = set()
        self.empty_observations = set()
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(patch.object(open_meteo, "request", side_effect=self.response))

    def response(self, url):
        params = parse_qs(urlsplit(url).query)
        if "run" in params:
            stamp = params["run"][0]
            if stamp[-5:] in self.fail_runs:
                raise RuntimeError("批次暂不可用")
        else:
            stamp = params["start_date"][0] + "T00:00"
            if params["start_date"][0] in self.empty_observations:
                return [{"hourly": {"time": []}} for _ in CITIES]
        return [{"hourly": {"time": [stamp], **{f: [self.temp_c] for f in FIELDS}}, "hourly_units": UNITS} for _ in CITIES]

    def acquire(self, day, *extra):
        weather_archive.main(["--observations-start", day, "--observations-end", day,
                              "--runs-start", day, "--runs-end", day, "--models", "gfs_global", *extra])
        return json.loads((self.archive / "气象来源.json").read_text())

    def records(self, product):
        with gzip.open(self.database / f"weather_{product}.csv.gz", "rt", newline="") as stream:
            return list(csv.DictReader(stream))

    def files(self):
        return {p.relative_to(self.archive): p.read_bytes() for p in self.archive.rglob("*") if p.is_file()}

    def test_incremental_retries_keep_old_values_provenance_and_skipped_product(self):
        first, second = "2026-11-01", "2026-11-02"
        self.acquire(first)
        old_obs, old_fc = self.records("observations"), self.records("forecasts")
        self.temp_c = 23
        self.fail_runs = {"00:00"}
        partial = self.acquire(second)
        self.assertEqual(partial["status"], "PARTIAL")
        self.assertEqual(len(partial["skipped_runs"]), 1)
        self.assertEqual(partial["forecasts"]["rows"], 3 * len(CITIES))
        self.fail_runs.clear()
        complete = self.acquire(second, "--skip-observations")
        self.assertIsNone(complete["request"]["observations"])
        self.assertEqual(complete["observations"], partial["observations"])
        self.assertEqual(complete["forecasts"]["rows"], 4 * len(CITIES))
        final = self.acquire(first)
        self.assertEqual((final["observations"]["start"], final["observations"]["end"],
                          final["forecasts"]["runs_start"], final["forecasts"]["runs_end"]),
                         (first, second, first, second))
        self.assertEqual(final["request"]["observations"]["end"], first)
        self.assertEqual(len(final["acquisitions"]), 4)
        self.assertEqual(final, json.loads(Path(final["acquisitions"][-1]).read_text()))
        for product, old, total in (("observations", old_obs, 2), ("forecasts", old_fc, 4)):
            rows = self.records(product)
            self.assertEqual(rows[:len(old)], old)
            self.assertEqual(len(rows), total * len(CITIES))
            self.assertEqual(len({(r["source_version"], r["valid_time"], r["location_id"]) for r in rows}), len(rows))

    def test_failed_fetch_or_publication_preserves_files_and_receipts(self):
        self.acquire("2026-11-01")
        before = self.files()
        dirs = {p for p in self.archive.rglob("*") if p.is_dir()}
        self.fail_runs = {"00:00", "18:00"}
        with self.assertRaisesRegex(RuntimeError, "有效气象记录"):
            self.acquire("2026-11-02")
        self.assertEqual(self.files(), before)
        self.fail_runs.clear()
        original = Path.replace
        index = self.archive / "气象来源.json"
        def fail_index(source, target):
            if target == index and source.name == index.name:
                raise OSError("无法发布索引")
            return original(source, target)
        with patch.object(Path, "replace", fail_index), self.assertRaisesRegex(OSError, "发布索引"):
            self.acquire("2026-11-02")
        self.assertEqual(self.files(), before)
        self.assertEqual({p for p in self.archive.rglob("*") if p.is_dir()}, dirs)

    def test_concurrent_acquisitions_retain_both_days(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(self.acquire, ["2026-11-01", "2026-11-02"]))
        index = json.loads((self.archive / "气象来源.json").read_text())
        self.assertEqual(len(index["acquisitions"]), 2)
        self.assertEqual(index["observations"]["rows"], len(self.records("observations")))
        self.assertEqual(index["forecasts"]["rows"], len(self.records("forecasts")))
        self.assertEqual((index["observations"]["rows"], index["forecasts"]["rows"]),
                         (2 * len(CITIES), 4 * len(CITIES)))

    def test_empty_month_is_recorded_and_total_observation_failure_preserves_last_publication(self):
        self.acquire("2026-11-01")
        self.empty_observations.add("2026-12-01")
        weather_archive.main(["--skip-forecasts", "--observations-start", "2026-11-30",
                              "--observations-end", "2026-12-01"])
        published = json.loads((self.archive / "气象来源.json").read_text())
        self.assertEqual(published["status"], "PARTIAL")
        self.assertEqual(published["skipped_observations"][0]["start"], "2026-12-01")
        self.assertEqual(published["request"]["observations"]["end"], "2026-12-01")
        self.assertEqual(published["observations"]["end"], "2026-11-30")
        before = self.files()
        with self.assertRaisesRegex(RuntimeError, "没有取得有效气象记录"):
            self.acquire("2026-12-01", "--skip-forecasts")
        self.assertEqual(self.files(), before)

    def test_refresh_legacy_index_uses_retained_rows_without_fetching_or_rewriting_receipts(self):
        correct = self.acquire("2026-11-01")
        before = self.files()
        index_path = self.archive / "气象来源.json"
        wrong = json.loads(index_path.read_text())
        wrong["observations"].update(end="2026-12-02", rows=0)
        wrong["forecasts"]["runs_end"] = "2026-12-03"
        index_path.write_text(json.dumps(wrong))
        with patch.object(open_meteo, "request", side_effect=AssertionError("不应重新采集")):
            weather_archive.main(["--refresh-index"])
            inode = index_path.stat().st_ino
            weather_archive.main(["--refresh-index"])
        self.assertEqual(json.loads(index_path.read_text()), correct)
        self.assertEqual(index_path.stat().st_ino, inode)
        self.assertEqual(self.files(), before)


class HainanWeatherComparison(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)

    def _forecast(self, day=date(2026, 11, 30), issued="2026-11-28T18:00:00+00:00", available="2026-11-29T00:00:00+00:00"):
        fields = ("location_id", "model_name", "issued_at", "valid_time", "source_version",
                  "available_at", "ingested_at", "variables_and_units")
        rows = []
        for city in CITIES:
            for hour, valid in _hours(day):
                values = {"temperature_2m": 20 + hour / 10, "apparent_temperature": 21 + hour / 10,
                          "relative_humidity_2m": 60, "precipitation": 0, "shortwave_radiation": 100}
                rows.append({"location_id": city["location_id"], "model_name": "gfs_global",
                             "issued_at": issued, "valid_time": valid.isoformat(sep=" "),
                             "source_version": "synthetic-forecast", "available_at": available,
                             "ingested_at": available,
                             "variables_and_units": _variables("GFS", values, fetched_at=available, run=issued)})
        _write(self.dir / "weather_forecasts.csv.gz", fields, rows)

    def _observation(self, day, latency_days=3):
        fields = ("location_id", "valid_time", "source_version", "available_at", "ingested_at", "variables_and_units")
        rows = []
        available = datetime(day.year, day.month, day.day, 10, tzinfo=LOCAL) + timedelta(days=latency_days)
        available = available.astimezone(timezone.utc).isoformat()
        for city in CITIES:
            for hour, valid in _hours(day):
                values = {"temperature_2m": 10 + hour / 10, "apparent_temperature": 11 + hour / 10,
                          "relative_humidity_2m": 70, "precipitation": 0, "shortwave_radiation": 50}
                rows.append({"location_id": city["location_id"], "valid_time": valid.isoformat(sep=" "),
                             "source_version": "synthetic-observation", "available_at": available,
                             "ingested_at": available,
                             "variables_and_units": _variables("ERA5", values, fetched_at=available)})
        _write(self.dir / "weather_observations.csv.gz", fields, rows)

    def weights(self, cutoff=CUTOFF):
        return weather_weights.province_weights(cutoff=cutoff)

    def test_report_replays_corrected_roster_with_weather_known_at_original_cutoff(self):
        self.enterContext(patch.object(weather_comparison, "ARCHIVE_DIR", self.dir))
        known_at = (CUTOFF + timedelta(days=2)).isoformat()
        weights = {**self.weights(), "available_at": known_at, "basis": "roster_city_actuals"}
        roster = {"basis": "frozen_version", "retrospective": True, "roster_version": "r2", "roster_known_at": known_at}
        candidate = {"market": "hainan", "scope": "roster", "delivery_date": "2026-11-30",
                     "shared_reference_dates": ["2026-11-26"], "cutoff": CUTOFF.isoformat(), "roster_version": "r2",
                     "roster_evidence": roster, "reference_weather": {"weights": weights, "weight_gap": None}}
        self._forecast()
        self._observation(date(2026, 11, 26))
        report = report_weather_days(None, candidate)
        self.assertEqual(report["retrospective_weight_at"], known_at)
        fields = ("temperature_c", "apparent_temperature_c", "relative_humidity_pct", "precipitation_mm",
                  "shortwave_radiation_w_m2", "radiation_mj_m2")
        self.assertEqual([report["target"][k] for k in fields], ["21.15", "22.15", "60", "0", "100", "8.64"])
        self.assertEqual([report["references"][0]["weather"][k] for k in fields], ["11.15", "12.15", "70", "0", "50", "4.32"])

        for invalid in ({"retrospective": False}, {"roster_version": "other"}, {"roster_known_at": CUTOFF.isoformat()}):
            with self.subTest(invalid=invalid):
                result = report_weather_days(None, {**candidate, "roster_evidence": {**roster, **invalid}})
                self.assertIsNone(result["retrospective_weight_at"])
                self.assertEqual(result["target"]["status"], "missing")

        self._forecast(available=(CUTOFF + timedelta(hours=1)).isoformat())
        self._observation(date(2026, 11, 26), latency_days=4)
        unavailable = report_weather_days(None, candidate)
        self.assertEqual(unavailable["target"]["status"], "missing")
        self.assertEqual(unavailable["references"][0]["weather"]["status"], "missing")

    def test_available_forecast_and_reference_observation(self):
        self._forecast()
        self._observation(date(2026, 11, 26))
        target, references = weather_comparison.compare_days(
            date(2026, 11, 30), [date(2026, 11, 26)], CUTOFF, self.weights(), archive_dir=self.dir)
        self.assertEqual(target["status"], "available")
        self.assertEqual(target["field_hours"]["temperature_c"], 24)
        self.assertEqual(target["hours"][0]["temperature_c"], "20.0")
        self.assertEqual(target["hours"][23]["temperature_c"], "22.3")
        self.assertIn("issued_at", target)
        self.assertEqual(references[0]["status"], "available")
        self.assertEqual(references[0]["hours"][0]["temperature_c"], "10.0")
        self.assertIsNone(references[0].get("issued_at"))

    def test_recent_observation_after_cutoff_is_missing(self):
        self._forecast()
        self._observation(date(2026, 11, 28))
        target, references = weather_comparison.compare_days(
            date(2026, 11, 30), [date(2026, 11, 28)], CUTOFF, self.weights(), archive_dir=self.dir)
        self.assertEqual(target["status"], "available")
        self.assertEqual(references[0]["status"], "missing")
        self.assertIn("资料截止", references[0]["reason"])

    def test_forecast_run_after_cutoff_is_missing(self):
        self._forecast(available="2026-11-29T12:00:00+00:00")
        self._observation(date(2026, 11, 26))
        target, _ = weather_comparison.compare_days(
            date(2026, 11, 30), [], CUTOFF, self.weights(), archive_dir=self.dir)
        self.assertEqual(target["status"], "missing")

    def test_equal_city_weight_and_published_rejection(self):
        weights = self.weights()
        self.assertEqual(weights["basis"], "equal_city_average")
        self.assertEqual(set(weights["cities"]), set(CITY_NAMES))
        self.assertEqual(weights["city_names"], CITY_NAMES)
        with self.assertRaises(ValueError):
            weather_weights.province_weights(cutoff=CUTOFF, weight_basis="published_city_consumption")


if __name__ == "__main__":
    unittest.main()
