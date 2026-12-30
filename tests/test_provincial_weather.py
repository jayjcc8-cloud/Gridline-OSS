import csv
import gzip
import json
import unittest
from unittest.mock import patch
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from src.markets import weather_archive
from src.markets.guangdong.forecast_input import LOCAL
from src.markets.guangdong.weather_comparison import UNITS, compare_days
from src.markets.guangdong.weather_similarity import CITY_IDS, select_reference_days
from src.markets.weather_monitor import browse, extremes
from src.markets.weather_publish import publish, weather_writer
from src.modeling.pattern_inputs import _temperatures


class ProvincialWeatherTest(unittest.TestCase):
    target = date(2026, 11, 26)
    cutoff = datetime(2026, 11, 25, 10, tzinfo=LOCAL)

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.archive = Path(directory.name)
        self.locations = sorted(CITY_IDS)
        # Two actual contributors; the other 19 cities deliberately have explicit zero weight.
        cities = dict.fromkeys(self.locations, "0")
        self.a, self.b = self.locations[:2]
        cities.update({self.a: "3", self.b: "1"})
        self.weights = {"source": "测试权重", "version": "W1", "available_at": "2026-01-01T10:00:00+08:00",
                        "cities": cities}

    def rows(self, day, batch, measurements, *, forecast=False, cities=None, arrived=None):
        arrived = arrived or (self.cutoff - timedelta(hours=1))
        rows = []
        for city in cities or [self.a, self.b]:
            for hour in range(24):
                temperature, rain = measurements(city, hour)
                data = {"units": {"temperature_2m": "°C", "precipitation": "mm"},
                        "temperature_2m": temperature, "precipitation": rain, "model": "ERA5",
                        "fetched_at": arrived.isoformat()}
                row = {"location_id": city, "valid_time": datetime.combine(day, time(hour), LOCAL).isoformat(),
                       "source_version": batch, "available_at": arrived.isoformat() if forecast else "",
                       "ingested_at": arrived.isoformat(), "variables_and_units": json.dumps(data)}
                if forecast:
                    row.update(issued_at=(arrived - timedelta(hours=2)).isoformat(), model_name="GFS")
                rows.append(row)
        return rows

    def write(self, name, rows):
        with gzip.open(self.archive / ("weather_" + name + ".csv.gz"), "wt", newline="") as stream:
            writer = csv.DictWriter(stream, rows[0].keys())
            writer.writeheader()
            writer.writerows(rows)

    def select(self, *days):
        return select_reference_days(delivery_date=self.target, cutoff=self.cutoff, candidate_dates=list(days),
                                     weights=self.weights, archive_dir=self.archive)

    def test_legacy_cloud_forecast_requires_a_matching_local_receipt(self):
        self.archive = self.archive / "database"
        self.archive.mkdir()
        early = self.rows(self.target, "local", lambda *_: (20, 0), forecast=True,
                          arrived=self.cutoff - timedelta(hours=2))
        late = self.rows(self.target, "cloud", lambda *_: (30, 0), forecast=True)
        for row in late:
            data = json.loads(row["variables_and_units"])
            data["availability_basis"] = "服务器实际取回时间"
            row["variables_and_units"] = json.dumps(data)
        self.write("forecasts", early + late)
        path = self.archive / "weather_forecasts.csv.gz"
        later = self.cutoff + timedelta(hours=1)

        def version(at):
            _, issued = _temperatures(path, {self.target}, later, {self.a}, forecast=True,
                                      day_cutoffs={self.target: at})
            return issued[self.a][self.target]["source_version"]

        self.assertEqual(version(later), "local")
        # Receipt folder name is UTC. Neither another product nor a newer cursor proves arrival.
        folder = self.archive.parent / "acquisitions"
        older = folder / "weather-20261120T010000Z"
        older.mkdir(parents=True)
        (older / "receipt.json").write_text('[{"product":"forecasts"}]')
        broken = folder / "weather-20261121T010000Z"
        broken.mkdir()
        (broken / "receipt.json").write_text("{")
        for hour, product in ((2, "observations"), (3, "forecasts")):
            receipt = folder / f"weather-20261125T{hour:02d}0000000000Z"
            receipt.mkdir(parents=True)
            (receipt / "receipt.json").write_text(json.dumps({
                "products": [f"weather_{product}.csv.gz"], "acquired_at": data["fetched_at"],
                "forecasts_batch_id": 12, "observations_batch_id": 5,
            }))
        with self.assertLogs(weather_archive.__name__, level="WARNING") as logs:
            self.assertEqual(version(later), "cloud")
        self.assertIn(broken.name, logs.output[0])
        self.assertEqual(version(self.cutoff), "local")

    def test_strict_read_during_receipt_publication_does_not_hide_committed_batch(self):
        root = self.archive
        self.archive = root / "database"
        self.archive.mkdir()
        rows = self.rows(self.target, "cloud", lambda *_: (0, 0), forecast=True)
        for row in rows:
            data = json.loads(row["variables_and_units"])
            data["availability_basis"] = "服务器实际取回时间"
            row["variables_and_units"] = json.dumps(data)
        self.write("forecasts", rows)
        product = self.archive / "weather_forecasts.csv.gz"
        receipt = root / "acquisitions/weather-20261125T020000Z/receipt.json"

        def forecast(at):
            _, issued = _temperatures(product, {self.target}, self.cutoff, {self.a}, forecast=True,
                                      day_cutoffs={self.target: at} if at else None)
            return issued.get(self.a, {}).get(self.target)

        self.assertEqual(forecast(None)["blocks"], [0] * 4)
        seen = []
        replace = Path.replace

        def read_before_replace(source, target):
            if target == receipt:
                self.assertTrue(receipt.parent.is_dir())
                seen.append(forecast(self.cutoff))
            return replace(source, target)

        with weather_writer(root), TemporaryDirectory(dir=root) as temp:
            stage = Path(temp)
            (stage / "receipt.json").write_text(json.dumps({
                "products": [product.name], "acquired_at": data["fetched_at"], "received_at": self.cutoff.isoformat(),
            }))
            with patch.object(Path, "replace", read_before_replace):
                publish(stage, [("receipt.json", receipt)])
        self.assertEqual(seen, [None])
        committed = forecast(self.cutoff)
        self.assertIsNotNone(committed)
        self.assertEqual(committed["blocks"], [0] * 4)
        self.assertIsNone(forecast(self.cutoff - timedelta(microseconds=1)))
        with patch.object(Path, "glob", side_effect=AssertionError("热查不应扫描回执")):
            self.assertEqual(forecast(self.cutoff), committed)
        receipt.parent.rename(root / "withdrawn")
        self.assertIsNone(forecast(self.cutoff))
        self.assertEqual(forecast(None)["blocks"], [0] * 4)

    def test_inferred_history_requires_local_import_and_remains_browsable(self):
        self.archive = self.archive / "database"
        self.archive.mkdir()
        day = self.target - timedelta(days=7)
        rows = self.rows(day, "old", lambda *_: (20, 0))
        for row in rows:
            data = json.loads(row["variables_and_units"])
            data["availability_basis"] = "ERA5T 3日延迟推定"
            row.update(available_at=data["fetched_at"], variables_and_units=json.dumps(data))
        self.write("observations", rows)
        receipt = self.archive.parent / "acquisitions/weather-20261125T030000Z"
        receipt.mkdir(parents=True)
        later = self.cutoff + timedelta(hours=1)
        (receipt / "receipt.json").write_text(json.dumps({
            "status": "IMPORTED", "source": {"observation_model": "ERA5"}, "fetched_at": later.isoformat(),
            "observations": {"rows": len(rows), "start": str(day), "end": str(day)},
        }))
        args = self.archive / "weather_observations.csv.gz", {day}, later, {self.a}
        self.assertFalse(_temperatures(*args, day_cutoffs={day: self.cutoff})[1])
        self.assertEqual(_temperatures(*args, day_cutoffs={day: later})[1][self.a][day], [20] * 4)
        self.assertEqual(_temperatures(*args)[1][self.a][day], [20] * 4)

    def test_same_version_and_receipt_prefer_latest_fetch_in_either_file_order(self):
        day = self.target - timedelta(days=2)
        old = self.rows(day, "history", lambda *_: (20, 0), arrived=self.cutoff - timedelta(hours=2))
        new = self.rows(day, "history", lambda *_: (30, 0))
        path = self.archive / "weather_observations.csv.gz"
        for row in old + new:
            row["ingested_at"] = self.cutoff.isoformat()
        for rows in (old + new, new + old):
            self.write("observations", rows)
            _, profile = _temperatures(path, {day}, self.cutoff, {self.a}, day_cutoffs={day: self.cutoff})
            self.assertEqual(profile[self.a][day], [30] * 4)

    def test_weather_index_keeps_local_days_conflicts_and_cutoffs_across_replacement(self):
        day = self.target - timedelta(days=2)
        rows = self.rows(day, "original", lambda *_: (20, 0))
        rows[0]["valid_time"] = (day - timedelta(days=1)).isoformat() + "T16:00:00Z"
        future = self.rows(day, "later", lambda *_: (35, 0), arrived=self.cutoff + timedelta(seconds=1))
        conflict = self.rows(day, "original", lambda *_: (99, 0))[:1]
        path = self.archive / "weather_observations.csv.gz"
        self.write("observations", rows + future + conflict)

        def batches(when):
            return list(weather_archive.weather_batches(
                path, {day}, when, {self.a}, forecast=False, measurements=weather_archive.measurements,
                merge_conflicts=weather_archive.merge_measurements))

        original = batches(self.cutoff)
        self.assertIsNone(original[0][2][self.a, 0][0])
        with patch.object(weather_archive, "_INDEX_MIN_BYTES", 0), patch.object(
                weather_archive.gzip, "open", wraps=gzip.open) as opened:
            self.assertEqual(batches(self.cutoff), original)
            self.assertEqual(batches(self.cutoff + timedelta(seconds=1))[0][1]["source_version"], "later")
            self.assertEqual(opened.call_count, 1)
            self.write("observations", rows)
            self.assertEqual(batches(self.cutoff)[0][2][self.a, 0][0], 20)
            rows[0]["variables_and_units"] = json.dumps(json.loads(rows[0]["variables_and_units"]), indent=2)
            self.write("observations", rows)
            self.assertEqual(batches(self.cutoff)[0][2][self.a, 0][0], 20)

    def test_indexed_rows_keep_dict_reader_order_duplicate_columns_and_overflow(self):
        path = self.archive / "weather_observations.csv.gz"
        prefix = [self.a, f"{self.target}T00:00:00+08:00", "first"]
        with gzip.open(path, "wt", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["location_id", "valid_time", "source_version", "data", "source_version"])
            writer.writerow(prefix)
            writer.writerow(prefix + ['{"value":"a,b"}', "second"])
            writer.writerow(prefix + ["", "last", "a,b", '"quoted"', ""])
        with gzip.open(path, "rt", encoding="utf-8-sig", newline="") as stream:
            expected = [list(row.items()) for row in csv.DictReader(stream)]
        with patch.object(weather_archive, "_INDEX_MIN_BYTES", 0):
            self.assertIsNotNone(weather_archive._archive_index(path, weather_archive.file_identity(path)))
            rows = weather_archive._weather_rows(path, {self.target}, {self.a})
            self.assertEqual([list(row.items()) for row in rows], expected)

    def test_indexed_rows_preserve_decode_errors_and_skip_non_hourly_json(self):
        path = self.archive / "weather_forecasts.csv.gz"
        fields = ["location_id", "valid_time", "source_version", "variables_and_units"]
        row = [self.a, f"{self.target}T00:00:00+08:00", "v"]
        for error, header, values in (
            (TypeError, fields, row),
            (KeyError, fields[:-1], row),
            (json.JSONDecodeError, fields, row + ["{} []"]),
            (csv.Error, fields, row + ["x" * (csv.field_size_limit() + 1)]),
        ):
            with self.subTest(error=error), patch.object(weather_archive, "_INDEX_MIN_BYTES", 0):
                with gzip.open(path, "wt", newline="") as stream:
                    writer = csv.writer(stream)
                    writer.writerows([header, [self.a, f"{self.target}T00:00:00.001+08:00", "v", "{"], values])
                self.assertIsNotNone(weather_archive._archive_index(path, weather_archive.file_identity(path)))
                with self.assertRaises(error):
                    list(weather_archive.weather_batches(path, {self.target}, self.cutoff, {self.a},
                                                         forecast=True, measurements=weather_archive.measurements))

    def test_valid_hour_reuse_is_per_scan_and_never_shares_measurements(self):
        day = self.target - timedelta(days=2)
        rows = self.rows(day, "batch", lambda city, _: (0 if city == self.a else 20, 0))
        self.write("observations", rows)
        path = self.archive / "weather_observations.csv.gz"
        with patch.object(weather_archive, "timestamp", wraps=weather_archive.timestamp) as parse:
            for _ in range(2):
                batch, = weather_archive.weather_batches(path, {day}, self.cutoff, {self.a, self.b},
                                                          forecast=False, measurements=weather_archive.measurements)
                self.assertEqual([batch[2][city, 0][0] for city in (self.a, self.b)], [0, 20])
                self.assertEqual(sum(c.args[0] == rows[0]["valid_time"] for c in parse.call_args_list), 1)
                parse.reset_mock()

    def test_weather_number_preserves_decimal_scale_and_rejects_nonfinite_values(self):
        class LegacyNumber(Decimal):
            def __str__(self):
                return "7.000"

        for value in (Decimal("-0.000"), Decimal("1.23456789012345678901234567890"), LegacyNumber("6")):
            self.assertEqual(weather_archive.number(value).as_tuple(), Decimal(str(value)).as_tuple())
        for value in (Decimal("NaN"), Decimal("sNaN"), Decimal("Infinity"), True, None):
            self.assertIsNone(weather_archive.number(value))

    def test_pattern_temperatures_do_not_mix_cities_batches_or_future_records(self):
        day = self.target - timedelta(days=2)
        base = self.rows(day, "first", lambda city, hour: (hour, 0))
        late = self.rows(day, "late", lambda city, hour: (99, 0), arrived=self.cutoff + timedelta(minutes=1))
        self.write("observations", base[:24 + 17] + late)
        values, blocks = _temperatures(self.archive / "weather_observations.csv.gz", {day}, self.cutoff, {self.a, self.b})
        self.assertEqual(values[self.a][day], 14.5)
        self.assertNotIn(day, values[self.b])
        self.assertEqual(blocks[self.a][day], [2.5, 8.5, 14.5, 20.5])
        self.assertNotIn(day, blocks[self.b])

    def test_rolling_windows_reuse_only_visible_days_and_isolate_returned_blocks(self):
        day = self.target
        day2 = day + timedelta(days=1)
        later = self.cutoff + timedelta(minutes=1)
        first = self.rows(day, "first", lambda *_: (19, 0), forecast=True)
        second = self.rows(day, "next", lambda *_: (32, 0), forecast=True, arrived=self.cutoff)
        second[0]["ingested_at"] = later.isoformat()
        other = self.rows(day2, "other", lambda *_: (21, 0), forecast=True)
        self.write("forecasts", first + second + other)
        path = self.archive / "weather_forecasts.csv.gz"

        def query(limit, days=(day,), cities=None):
            _, data = _temperatures(path, days, later, cities or {self.a, self.b}, forecast=True,
                                    day_cutoffs=dict.fromkeys(days, limit), complete_batch=True)
            return data[self.a][day]

        with patch.object(weather_archive, "_weather_rows", wraps=weather_archive._weather_rows) as scan:
            query(self.cutoff)["blocks"][0] = 999
            self.assertEqual(query(self.cutoff + timedelta(seconds=1))["blocks"], [19] * 4)
            self.assertEqual(scan.call_count, 1)
            query(self.cutoff, (day, day2))
            self.assertEqual(set(scan.call_args.args[1]), {day2})
            self.assertEqual(query(later)["blocks"], [32] * 4)
            self.assertEqual(query(self.cutoff)["blocks"], [19] * 4)
            self.assertEqual(query(self.cutoff, cities={self.a})["blocks"], [19] * 4)
            self.write("forecasts", first)
            self.assertEqual(query(later)["blocks"], [19] * 4)

    @patch.object(weather_archive, "_INDEX_MIN_BYTES", 0)
    def test_forecast_decoding_is_shared_but_cutoffs_and_conflicts_are_replayed(self):
        day = self.target
        path = self.archive / "weather_forecasts.csv.gz"
        tick = timedelta(microseconds=1)
        first = self.rows(day, "early", lambda *_: (10, 0), forecast=True)
        second = self.rows(day, "new", lambda *_: (20, 0), forecast=True, arrived=self.cutoff)
        second[-1]["ingested_at"] = (self.cutoff + tick).isoformat()
        conflict = self.rows(day, "new", lambda *_: (99, 0), forecast=True, arrived=self.cutoff)[0]
        conflict["ingested_at"] = (self.cutoff + 2 * tick).isoformat()
        self.write("forecasts", first + second + [conflict])

        def query(limit, *, cities=(self.a, self.b), cutoff=self.cutoff + 2 * tick):
            _, profiles = _temperatures(path, {day}, cutoff, set(cities), forecast=True, complete_batch=True,
                                        day_cutoffs={day: limit})
            return profiles[self.a][day]

        with patch.object(weather_archive, "_weather_rows", wraps=weather_archive._weather_rows) as scan:
            self.assertEqual(query(self.cutoff + 2 * tick)["source_version"], "early")
            visible = query(self.cutoff + tick)
            self.assertEqual(visible["source_version"], "new")
            self.assertEqual(visible["available_at"], (self.cutoff + tick).isoformat())
            visible["blocks"][0] = 999
            self.assertEqual(query(self.cutoff)["blocks"], [10] * 4)
            self.assertEqual(query(self.cutoff + 2 * tick, cutoff=self.cutoff + tick)["blocks"], [20] * 4)
            self.assertEqual(scan.call_count, 1)
            self.assertEqual(query(self.cutoff, cities=(self.a,))["blocks"], [20] * 4)
            self.assertEqual(scan.call_count, 2)
            self.write("forecasts", first)
            self.assertEqual(query(self.cutoff + tick)["blocks"], [10] * 4)

    @patch.object(weather_archive, "_INDEX_MIN_BYTES", 0)
    def test_forecast_decoding_isolates_markets_and_respects_receipt_withdrawal(self):
        root = self.archive
        self.archive = root / "hainan" / "database"
        other = root / "guangdong" / "database"
        for folder in (self.archive, other):
            folder.mkdir(parents=True)
        rows = self.rows(self.target, "cloud", lambda *_: (0, 0), forecast=True)
        for row in rows:
            data = json.loads(row["variables_and_units"])
            data["availability_basis"] = "服务器实际取回时间"
            row["variables_and_units"] = json.dumps(data)
        self.write("forecasts", rows)
        name = "weather_forecasts.csv.gz"
        (other / name).hardlink_to(self.archive / name)

        def query(folder):
            return _temperatures(folder / name, {self.target}, self.cutoff, {self.a}, forecast=True,
                                 day_cutoffs={self.target: self.cutoff})[1]

        with patch.object(weather_archive, "_weather_rows", wraps=weather_archive._weather_rows) as scan:
            self.assertFalse(query(self.archive))
            self.assertFalse(query(other))
            self.assertEqual(scan.call_count, 2)
        receipt = self.archive.parent / "acquisitions/weather-20261125T020000Z"
        receipt.mkdir(parents=True)
        (receipt / "receipt.json").write_text(json.dumps({
            "products": [name], "acquired_at": data["fetched_at"], "received_at": self.cutoff.isoformat(),
        }))
        self.assertEqual(query(self.archive)[self.a][self.target]["blocks"], [0] * 4)
        self.assertFalse(query(other))
        receipt.rename(root / "withdrawn")
        self.assertFalse(query(self.archive))

    @patch.object(weather_archive, "_INDEX_MIN_BYTES", 0)
    def test_forecast_decoding_uses_the_reloaded_receipts_after_a_read_error(self):
        root = self.archive
        rows = self.rows(self.target, "cloud", lambda *_: (20, 0), forecast=True, cities=[self.a])
        for row in rows:
            data = json.loads(row["variables_and_units"])
            data["availability_basis"] = "服务器实际取回时间"
            row["variables_and_units"] = json.dumps(data)

        def query(complete):
            _, issued = _temperatures(path, {self.target}, self.cutoff, {self.a}, forecast=True,
                                      complete_batch=complete, day_cutoffs={self.target: self.cutoff})
            return issued.get(self.a, {}).get(self.target, {}).get("source_version")

        def read(complete, readable):
            if readable:
                return query(complete)
            with patch.object(Path, "read_text", side_effect=OSError), self.assertLogs(weather_archive.__name__):
                return query(complete)

        for first_readable in (False, True):
            with self.subTest(first_readable=first_readable):
                self.archive = root / str(first_readable) / "database"
                self.archive.mkdir(parents=True)
                self.write("forecasts", rows)
                path = self.archive / "weather_forecasts.csv.gz"
                receipt = self.archive.parent / "acquisitions/weather-20261125T020000Z"
                receipt.mkdir(parents=True)
                (receipt / "receipt.json").write_text(json.dumps({
                    "products": [path.name], "acquired_at": data["fetched_at"], "received_at": self.cutoff.isoformat(),
                }))
                self.assertEqual(read(False, first_readable), "cloud" if first_readable else None)
                # Evict only the receipt lookup. A different completeness rule reuses the decoded day.
                weather_archive._receipts.cache_clear()
                self.assertEqual(read(True, not first_readable), None if first_readable else "cloud")

    @patch.object(weather_archive, "_INDEX_MIN_BYTES", 0)
    def test_cached_forecast_keeps_offsets_decimal_scale_and_original_details(self):
        day = self.target
        rows = self.rows(day, "run", lambda *_: (0, 0), forecast=True, arrived=self.cutoff, cities=[self.a])
        rows[-1]["available_at"] = rows[-1]["ingested_at"] = self.cutoff.astimezone(UTC).isoformat()
        for row, number in zip(rows[:2], ["-0.000", "0.00"], strict=True):
            data = json.loads(row["variables_and_units"])
            data.update(temperature_2m="placeholder", interval_hours=3, issued_at_semantics="retrieval_time_proxy")
            row["variables_and_units"] = json.dumps(data).replace('"placeholder"', number)
        self.write("forecasts", rows)
        path = self.archive / "weather_forecasts.csv.gz"
        arrivals = {day: set()}

        def query(details=False):
            batch, = weather_archive.weather_batches(
                path, {day}, self.cutoff, {self.a}, forecast=True, day_cutoffs={day: self.cutoff},
                measurements=weather_archive.temperature_measurements, arrivals=arrivals,
                include_product_details=details)
            return batch

        _, source, cells = query()
        self.assertEqual(arrivals[day], {self.cutoff})
        self.assertEqual(source["available_at"], rows[-1]["ingested_at"])
        self.assertEqual([str(cells[self.a, h][0]) for h in [0, 1]], ["-0.000", "0.00"])
        cells.clear()
        self.assertEqual(len(query()[2]), 24)
        self.assertEqual(query(True)[1], dict(source, interval_hours=3, issue_basis="retrieval"))

    @patch.object(weather_archive, "_INDEX_MIN_BYTES", 0)
    def test_forecast_fallback_keeps_oversized_days_and_defers_invalid_measurements(self):
        day = self.target
        path = self.archive / "weather_forecasts.csv.gz"
        later = self.cutoff + timedelta(seconds=1)
        early = self.rows(day, "early", lambda *_: (5, 0), forecast=True)
        late = self.rows(day, "late", lambda *_: (15, 0), forecast=True, arrived=later)
        self.write("forecasts", early + late)

        def query(limit):
            _, profiles = _temperatures(path, {day}, later, {self.a}, forecast=True, day_cutoffs={day: limit})
            return profiles[self.a][day]["blocks"]

        with patch.object(weather_archive, "_FORECAST_DAY_MAX_ROWS", 1):
            self.assertEqual(query(self.cutoff), [5] * 4)
            self.assertEqual(query(later), [15] * 4)
        data = json.loads(late[0]["variables_and_units"])
        late[0]["variables_and_units"] = json.dumps(dict(data, units="invalid"))
        self.write("forecasts", early + late)
        self.assertEqual(query(self.cutoff), [5] * 4)
        with self.assertRaises(AttributeError):
            query(later)

    def test_pattern_forecast_uses_one_complete_vintage_available_at_cutoff(self):
        ready = self.rows(self.target, "ready", lambda city, h: (h, 0), forecast=True)
        partial = self.rows(self.target, "partial", lambda city, h: (80, 0), forecast=True,
                            arrived=self.cutoff - timedelta(minutes=15))[:23]
        late = self.rows(self.target, "late", lambda city, h: (99, 0), forecast=True,
                         arrived=self.cutoff + timedelta(seconds=1))
        self.write("forecasts", ready + partial + late)
        _, profiles = _temperatures(self.archive / "weather_forecasts.csv.gz", {self.target}, self.cutoff,
                                    {self.a}, forecast=True)
        selected = profiles[self.a][self.target]
        self.assertEqual(selected["source_version"], "ready")
        self.assertEqual(selected["blocks"], [2.5, 8.5, 14.5, 20.5])

    def test_weather_timing_wins_shared_selection_and_preserves_exact_ties(self):
        def target(city, hour):
            return (18 + (hour >= 12) * 6 + (city == self.b) * 4, int(city == self.b and hour >= 12))
        older, b, a = [self.target - timedelta(days=d) for d in (8, 7, 6)]
        self.write("forecasts", self.rows(self.target, "target-forecast", target, forecast=True))
        wrong = self.rows(a, "A", lambda city, hour: target(city, 23 - hour))
        correct = lambda city, hour: (target(city, hour)[0] + 1, target(city, hour)[1])
        self.write("observations", wrong + self.rows(b, "B", correct) + self.rows(older, "C", correct))
        result = self.select(a, b, older)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["selected_dates"], [b.isoformat(), older.isoformat()])
        self.assertEqual([r["source_version"] for r in result["ranked_days"]], ["B", "C", "A"])
        first = result["ranked_days"][0]
        self.assertEqual([Decimal(first[key]) for key in ("temperature_level_distance", "temperature_change_distance",
                                                          "rain_distance", "distance")], [1, 0, 0, 1])
        province = result["target"]["hours"][12]
        self.assertEqual(tuple(Decimal(province[k]) for k in ("temperature_c", "precipitation_mm", "wet_weight_share")),
                         (Decimal("25"), Decimal("0.25"), Decimal("0.25")))
        self.assertEqual(result["ranked_days"][-1]["largest_hour_differences"][0]["hour"], 12)
        self.assertEqual(self.select(older, a, b), result)

    def test_incomplete_mixed_late_or_missing_source_never_count_as_zero(self):
        one = self.target - timedelta(days=6)
        constant = lambda city, hour: (20, 0)
        early = self.cutoff - timedelta(hours=3)
        new = self.rows(self.target, "late", lambda city, h: (100, 100), forecast=True,
                        arrived=self.cutoff + timedelta(seconds=1))
        self.write("forecasts", self.rows(self.target, "early", constant, forecast=True, arrived=early) + new)
        # No complete vintage, despite both cities having measurements in this export.
        self.write("observations", self.rows(one, "obs", constant, cities=[self.a], arrived=early)
                   + self.rows(one, "obs", constant, cities=[self.b])
                   + self.rows(one, "future", constant, arrived=self.cutoff + timedelta(seconds=1)))
        result = self.select(one)
        self.assertEqual(result["target"]["source_version"], "early")
        self.assertEqual(result["status"], "missing_reference_weather")
        self.assertEqual(result["selected_dates"], [])
        self.assertEqual(result["excluded_days"][0]["date"], one.isoformat())
        good = self.rows(one, "good", constant)
        self.write("observations", good)
        first = self.select(one)
        self.assertEqual(first["selected_dates"], [one.isoformat()])
        self.assertEqual(Decimal(first["ranked_days"][0]["distance"]), 0)
        self.write("forecasts", new + self.rows(self.target, "missing-rain",
                   lambda city, hour: (20, None if (city, hour) == (self.b, 23) else 0), forecast=True))
        self.assertEqual(self.select(one)["status"], "missing_target_weather")

    def test_manual_comparison_keeps_independently_verified_fields_and_explicit_zeros(self):
        day = self.target - timedelta(days=7)
        rows = self.rows(self.target, "three-fields", lambda city, hour: (None, None), forecast=True)
        for row in rows:
            data = json.loads(row["variables_and_units"])
            data["units"] = {"apparent_temperature": "°C", "relative_humidity_2m": "%", "shortwave_radiation": "W/m²"}
            data.update(apparent_temperature=18 if row["location_id"] == self.a else 26,
                        relative_humidity_2m=10 if row["location_id"] == self.a else 90, shortwave_radiation=0)
            row["variables_and_units"] = json.dumps(data)
        # A conflicting city-hour and a bad unit affect two distinct fields, independently.
        duplicate = dict(rows[3])
        data = json.loads(duplicate["variables_and_units"])
        data["relative_humidity_2m"] += 1
        duplicate["variables_and_units"] = json.dumps(data)
        data = json.loads(rows[4]["variables_and_units"])
        data["units"]["apparent_temperature"] = "°F"
        rows[4]["variables_and_units"] = json.dumps(data)
        late = self.rows(self.target, "late", lambda c, h: (99, 99), forecast=True,
                         arrived=self.cutoff + timedelta(seconds=1))
        self.write("forecasts", [*rows, duplicate, *late])
        self.write("observations", self.rows(day, "archived", lambda city, hour: (25, 0)))
        target, refs = compare_days(self.target, [day], self.cutoff, self.weights, self.archive)
        self.assertEqual((target["source_version"], target["status"]), ("three-fields", "partial"))
        self.assertEqual(target["field_hours"], dict(temperature_c=0, apparent_temperature_c=23, relative_humidity_pct=23,
                                                    shortwave_radiation_w_m2=24, precipitation_mm=0))
        self.assertEqual(target["hours"][3]["apparent_temperature_c"], "20")
        self.assertIsNone(target["hours"][3]["relative_humidity_pct"])
        self.assertEqual(target["hours"][4]["relative_humidity_pct"], "30")
        self.assertEqual(target["hours"][4]["shortwave_radiation_w_m2"], "0")
        self.assertIsNone(target["hours"][4]["precipitation_mm"])
        self.assertEqual(refs[0]["hours"][0]["precipitation_mm"], "0")

    def test_manual_comparison_returns_history_without_target_and_invalidates_replaced_archive(self):
        one, two = self.target - timedelta(days=7), self.target - timedelta(days=8)
        constant = lambda city, hour: (20, 0)
        self.write("observations", self.rows(one, "first", constant) + self.rows(two, "too-late", constant,
                                               arrived=self.cutoff + timedelta(seconds=1)))
        with patch.object(weather_archive, "weather_batches", wraps=weather_archive.weather_batches) as batches:
            target, refs = compare_days(self.target, iter([two, one, one]), self.cutoff, self.weights, self.archive)
        self.assertEqual([call.args[1] for call in batches.call_args_list], [{two, one}])
        self.assertEqual([r["date"] for r in refs], [two.isoformat(), one.isoformat(), one.isoformat()])
        self.assertEqual(target["hours"], [])
        self.assertEqual(refs[0]["field_hours"], dict.fromkeys(UNITS, 0))
        self.assertEqual(refs[1]["source_version"], "first")
        refs[1]["hours"][0]["temperature_c"] = "99"
        self.assertEqual(refs[2]["hours"][0]["temperature_c"], "20")
        _, again = compare_days(None, [one], self.cutoff, self.weights, self.archive)
        self.assertEqual(again[0]["hours"][0]["temperature_c"], "20")
        self.write("observations", self.rows(one, "corrected", lambda c, h: (22, 0)))
        _, refs = compare_days(self.target, [one], self.cutoff, self.weights, self.archive)
        self.assertEqual(refs[0]["hours"][0]["temperature_c"], "22")
        self.assertEqual(refs[0]["source_version"], "corrected")

    def test_cutoff_and_explicit_weight_validation(self):
        self.weights["available_at"] = (self.cutoff + timedelta(minutes=1)).isoformat()
        with self.assertRaisesRegex(ValueError, "权重版本"):
            self.select()
        self.weights["available_at"] = self.cutoff.isoformat()
        del self.weights["cities"][self.b]
        with self.assertRaisesRegex(ValueError, "21 个地市"):
            self.select()
        with self.assertRaisesRegex(ValueError, "已完整结束"):
            self.select(self.target)

    def test_moving_cutoff_reuses_only_unchanged_visible_weather(self):
        day = self.target - timedelta(days=3)
        arrival = self.cutoff + timedelta(seconds=1)
        self.write("observations", self.rows(day, "first", lambda *_: (10, 0)) +
                   self.rows(day, "second", lambda *_: (20, 0), arrived=arrival))
        def read(when):
            _, [profile] = compare_days(None, [day], when, self.weights, self.archive)
            return profile["source_version"]

        with patch("src.markets.weather_archive.gzip.open", wraps=gzip.open) as opened:
            self.assertEqual(read(self.cutoff), "first")
            self.assertEqual(read(arrival - timedelta(microseconds=1)), "first")
            self.assertEqual(read(arrival), "second")
            self.assertEqual(read(arrival + timedelta(microseconds=1)), "second")
            self.assertEqual(read(self.cutoff), "first")
            self.assertEqual(opened.call_count, 2)

    def test_city_monitor_browses_exact_vintage_partial_horizon_and_attributed_hours(self):
        day = self.cutoff.date()
        arrived = self.cutoff - timedelta(hours=2)
        old = self.rows(day, "overnight", lambda *_: (20, 0), cities=[self.a], forecast=True,
                        arrived=arrived-timedelta(days=1))
        new = self.rows(day, "today", lambda *_: (21, 0), cities=[self.a], forecast=True, arrived=arrived)
        future = self.rows(self.target, "future", lambda *_: (99, 9), cities=[self.a], forecast=True,
                           arrived=self.cutoff+timedelta(minutes=1))
        far = self.target + timedelta(days=25)
        seasonal = self.rows(far, "six-hour", lambda *_: (30, 0), cities=[self.a], forecast=True,
                             arrived=arrived)[::6]
        for i, row in enumerate(seasonal):
            data = json.loads(row["variables_and_units"])
            data.update(interval_hours=6, issued_at_semantics="retrieval_time_proxy; issue unavailable",
                        wind_speed_10m=i, cloud_cover=101 if i == 0 else 50)
            data["units"].update(wind_speed_10m="m/s", cloud_cover="%")
            row["variables_and_units"] = json.dumps(data)
        self.write("forecasts", old + new + seasonal + future)
        previous = day - timedelta(days=1)
        self.write("observations", self.rows(previous, "obs", lambda c,h: (h-4 if h<23 else None, 0), cities=[self.a]) +
                   self.rows(previous, "later", lambda *_: (90, 5), cities=[self.a], arrived=self.cutoff+timedelta(hours=1)))
        historical = browse(self.archive, self.a, "history", day, None, self.cutoff, metric="temperature_c")
        self.assertEqual(historical["dates"], [previous])
        self.assertEqual(historical["history_metric_days"][previous], {"hours": 23, "range": ("-4", "18")})
        wind = browse(self.archive, self.a, "history", previous, None, self.cutoff, metric="wind_speed_10m_ms")
        self.assertEqual(wind["history_metric_days"][previous], {"hours": 0, "range": None})
        no_forecast = browse(self.archive, self.a, "history", previous, None, self.cutoff,
                             metric="temperature_c", calendar_source="forecast")
        self.assertEqual(no_forecast["history_metric_days"][previous], {"hours": 0, "range": None})
        self.assertIn(day, no_forecast["dates"])
        self.assertEqual(no_forecast["history_metric_days"][day], {"hours": 24, "range": ("20", "20")})
        self.assertNotIn(far, no_forecast["dates"])
        self.assertFalse(historical["observation"]["hours"])
        self.assertEqual(historical["forecast"]["source_version"], "overnight")
        by_version = {r["source_version"]: r for r in historical["runs"]}
        self.assertEqual(set(by_version), {"overnight", "today", "six-hour"})
        selected = by_version["six-hour"]
        self.assertEqual((selected["interval_hours"], selected["issue_basis"]), (6, "retrieval"))
        actual = browse(self.archive, self.a, "forecast", None, selected["id"], self.cutoff)
        self.assertEqual((actual["date"], actual["dates"]), (far, [far]))
        self.assertEqual(actual["forecast"]["field_hours"]["cloud_cover_pct"], 3)
        self.assertEqual(actual["forecast_days"][0]["ranges"]["wind_speed_10m_ms"], ("0", "3"))
        self.assertEqual(actual["forecast_days"][0]["field_hours"]["wind_speed_10m_ms"], 4)
        self.assertIsNone(actual["forecast"]["hours"][1]["temperature_c"])
        self.assertEqual(actual["forecast"]["hours"][0]["wind_speed_10m_ms"], "0")
        self.assertFalse(browse(self.archive, self.a, "forecast", day, selected["id"], self.cutoff)["forecast"]["hours"])
        with self.assertRaisesRegex(ValueError, "批次"):
            browse(self.archive, self.b, "forecast", far, selected["id"], self.cutoff)
        self.write("forecasts", future)
        self.assertEqual(browse(self.archive, self.a, "forecast", None, None, self.cutoff)["runs"], [])

    def test_risk_screen_thresholds_partial_coverage_and_source(self):
        day = self.cutoff.date() - timedelta(days=2)
        temps = {0: 12, 10: 35, 11: 36, 13: 37}
        observations = self.rows(day, "obs-real", lambda _, h: (temps.get(h, None if h == 12 else 24),
                                 20 if h == 8 else 0), cities=[self.a])
        for i, row in enumerate(observations):
            data = json.loads(row["variables_and_units"])
            data.update(wind_speed_10m=10.8 if i == 6 else 10.7)
            data["units"]["wind_speed_10m"] = "m/s"
            row["variables_and_units"] = json.dumps(data)
        self.write("observations", observations + self.rows(day, "post-cutoff", lambda *_: (99, 99),
                   cities=[self.a], arrived=self.cutoff+timedelta(seconds=1)))
        start = day - timedelta(days=1)
        result = extremes(self.archive, self.a, "history", None, "observation", start, day, self.cutoff)
        rules = {r["kind"]: r for r in result["rules"]}
        self.assertEqual(result["hours"], 48)
        self.assertEqual([(r["kind"], r["hits"]) for r in result["rules"]],
                         [("heat", 3), ("cold", 1), ("rain", 1), ("wind", 1)])
        self.assertEqual((rules["heat"]["assessed"], rules["heat"]["missing"]), (23, 25))
        self.assertEqual((rules["heat"]["extreme"]["hour"], rules["heat"]["extreme"]["value"]), (13, "37"))
        heat = [e for e in result["events"] if e["kind"] == "heat"]
        self.assertEqual([(e["start_hour"], e["end_hour"], e["peak_hour"], e["peak"]) for e in heat],
                         [(13, 13, 13, "37"), (10, 11, 11, "36")])
        self.assertTrue(all(e["source_version"] == "obs-real" for e in result["events"]))
        other_city = extremes(self.archive, self.b, "history", None, "observation", day, day, self.cutoff)
        self.assertTrue(all((r["missing"], r["hits"]) == (24, 0) for r in other_city["rules"]))
        self.assertTrue(all(r["extreme"] is None for r in other_city["rules"]))

    def test_risk_screen_pins_vintage_and_rejects_six_hour_rain(self):
        day = self.cutoff.date()
        old = self.rows(day, "overnight", lambda *_: (36, 22), cities=[self.a], forecast=True,
                        arrived=self.cutoff - timedelta(days=1))
        newer = self.rows(day, "intraday", lambda *_: (20, 0), cities=[self.a], forecast=True)
        coarse = self.rows(day, "six-hour", lambda *_: (36, 22), cities=[self.a], forecast=True)[::6]
        for row in coarse:
            data = json.loads(row["variables_and_units"])
            data.update(interval_hours=6, issued_at_semantics="retrieval_time_proxy")
            row["variables_and_units"] = json.dumps(data)
        self.write("forecasts", old + newer + coarse)
        result = extremes(self.archive, self.a, "history", None, "forecast", day, day, self.cutoff)
        self.assertTrue(result["events"])
        self.assertEqual({e["source_version"] for e in result["events"]}, {"overnight"})
        versions = {r["source_version"]: r["id"] for r in browse(self.archive, self.a, "forecast", day, None, self.cutoff)["runs"]}
        result = extremes(self.archive, self.a, "forecast", versions["six-hour"], "forecast", day, day, self.cutoff)
        rules = {r["kind"]: r for r in result["rules"]}
        self.assertEqual((rules["rain"]["hits"], rules["rain"]["assessed"], rules["rain"]["incompatible"],
                          rules["rain"]["missing"]), (0, 0, 4, 20))
        self.assertEqual([(e["peak_hour"], e["end_hour"], e["issue_basis"]) for e in result["events"]],
                         [(h, h, "retrieval") for h in [18, 12, 6, 0]])
        quiet = extremes(self.archive, self.a, "forecast", versions["intraday"], "forecast", day, day, self.cutoff)
        self.assertEqual((quiet["rules"][0]["hits"], quiet["rules"][0]["assessed"], quiet["events"]), (0, 24, []))
        self.assertEqual(quiet["rules"][0]["extreme"]["source_version"], "intraday")
        with self.assertRaisesRegex(ValueError, "可用预报批次"):
            extremes(self.archive, self.a, "forecast", "unknown", "forecast", day, day, self.cutoff)
