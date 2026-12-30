import csv
import gzip
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlparse
import unittest
from unittest.mock import patch

import psycopg

from src import cloud_sync, update_data
from src.markets import weather_publish, weather_sync
from src.migrations import migrate
from src.markets.guangdong.sync import publish
from src.markets import open_meteo as weather
from src.markets.weather_archive import file_identity, read_profile
from src.markets.weather_publish import stage_index, sync_weather
from tests.db_fixture import temporary_database


class SettlementPublicationTest(unittest.TestCase):
    def test_pending_settlement_preserves_newer_weather_on_replay(self):
        dsn = self.enterContext(temporary_database("gd_sync"))
        with psycopg.connect(dsn) as conn:
            conn.execute("CREATE SCHEMA gd_settlement")
            conn.execute("CREATE TABLE gd_settlement.settlement_batches (snapshot_id text, revision integer)")
            conn.execute("INSERT INTO gd_settlement.settlement_batches VALUES ('new', 2)")
        root = Path(self.enterContext(TemporaryDirectory()))
        pending = root / ".pending-settlement"
        pending.mkdir()
        index = "数据库导出清单.json"
        table = "settlements.csv.gz"
        plan = {"before": "old", "after": "new", "paths": [table, index]}
        (pending / "plan.json").write_text(json.dumps(plan))
        (pending / table).write_bytes(b"second revision")
        settlement = {"文件": table, "行数": 2}
        latest_weather = {"文件": "weather.csv.gz", "行数": 48}
        (pending / index).write_text(json.dumps({
            "导出时间": "2026-12-11", "数据表": [settlement, {**latest_weather, "行数": 24}]}))
        (root / index).write_text(json.dumps({
            "导出时间": "2026-12-10", "数据表": [{**settlement, "行数": 1}, latest_weather]}))
        for _ in range(2):
            publish(root, pending, dsn)
            self.assertEqual(json.loads((root / index).read_text()),
                             {"导出时间": "2026-12-11", "数据表": [settlement, latest_weather]})
            self.assertEqual((root / table).read_bytes(), (pending / table).read_bytes())


class WeatherSyncTest(unittest.TestCase):
    def test_reconstructed_availability_is_not_local_receipt(self):
        assumed = datetime(2020, 1, 4, tzinfo=timezone.utc)
        before = datetime.now(timezone.utc)
        hourly = {"time": ["2020-01-01T00:00"], "temperature_2m": [0]}
        row, = weather.rows({"hourly": hourly, "hourly_units": weather.UNITS}, model="ERA5T",
                            source_version="legacy", source_url="", issued=None,
                            available_of=lambda _: assumed, cities=[{"location_id": "city"}])
        self.assertEqual(row["available_at"], assumed.isoformat())
        self.assertGreaterEqual(datetime.fromisoformat(row["ingested_at"]), before)

    def test_reject_duplicate_and_non_hourly_slots(self):
        for invalid in ("2020-01-01T00:01", "2019-12-31T16:00Z"):
            hourly = {"time": ["2020-01-01T00:00", invalid], "temperature_2m": [1, 2]}
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "时段"):
                list(weather.rows({"hourly": hourly, "hourly_units": weather.UNITS}, model="ERA5T",
                                  source_version="legacy", source_url="", issued=None,
                                  available_of=lambda t: t, cities=[{"location_id": "city"}]))

    def test_hainan_staging_preserves_unchanged_coverage(self):
        root = Path(self.enterContext(TemporaryDirectory())) / "hainan/weather"
        stage = root / "stage"
        stage.mkdir(parents=True)
        index = {"source": {"models": ["gfs"]}, "acquisitions": [], "observations": {},
                 "forecasts": {"rows": 21, "acquisition": "prior"}}
        (root / "气象来源.json").write_text(json.dumps(index))
        name = "weather_observations.csv.gz"
        with gzip.open(stage / name, "wt") as stream:
            stream.write("valid_time\n2020-01-01T16:00:00Z\n")
        stage_index(root, stage, [(name, root / "database" / name)], "new", datetime.now(timezone.utc))
        saved = json.loads((stage / "气象来源.json").read_text())
        self.assertEqual(saved["observations"], {"rows": 1, "start": "2020-01-02", "end": "2020-01-02",
                                                "acquisition": "new"})
        self.assertEqual(saved["forecasts"], index["forecasts"])
        self.assertEqual(saved["source"], index["source"])

    def test_weather_index_updates_only_the_registered_legacy_export(self):
        home = Path(self.enterContext(TemporaryDirectory()))
        name = "weather_forecasts.csv.gz"
        for market in ("guangdong", "hainan", "test"):
            root = home / market / "weather"
            stage = root / "stage"
            stage.mkdir(parents=True)
            index = root.parent / "数据库导出清单.json"
            old = {"数据表": [{"文件": "weather/database/" + name, "行数": 9}, {"文件": "settlements/daily"}]}
            index.write_text(json.dumps(old))
            with gzip.open(stage / name, "wt") as stream:
                stream.write("value\n1\n2\n")
            files = [(name, root / "database" / name)]
            stage_index(root, stage, files, root / "receipt.json", datetime.now(timezone.utc))
            self.assertEqual(json.loads(index.read_text()), old)
            if market == "guangdong":
                self.assertEqual(files[-1], (index.name, index))
                data = json.loads((stage / index.name).read_text())
                self.assertEqual(data["数据表"][0]["行数"], 2)
                self.assertEqual(data["数据表"][1], old["数据表"][1])
            else:
                self.assertEqual(len(files), 1)
                self.assertFalse((stage / index.name).exists())

    def test_retry_waits_for_all_hours_and_preserves_completed_batch(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "database"
            db.mkdir()
            with gzip.open(db / "weather_locations.csv.gz", "wt") as stream:
                stream.write("location_id,latitude,longitude\nA,20,110\n")
            fields = [
                "location_id",
                "valid_time",
                "source_version",
                "available_at",
                "ingested_at",
                "variables_and_units",
            ]
            for product in ["observations", "forecasts"]:
                with gzip.open(db / f"weather_{product}.csv.gz", "wt") as stream:
                    csv.writer(stream).writerow(fields)
            first = datetime.now(weather.LOCAL).date() - timedelta(days=7)
            times = [
                (datetime.fromisoformat(str(first)) + timedelta(hours=i)).isoformat()
                for i in range(168)
            ]
            hourly = {k: [1] * len(times) for k in weather.FIELDS}
            hourly["time"] = times
            hourly["precipitation"][-1] = None
            with patch.object(
                weather, "request", return_value=[{"hourly": hourly, "hourly_units": weather.UNITS}]
            ) as request:
                with self.assertRaisesRegex(ValueError, "完整城市小时"):
                    sync_weather(root, "observations")
                self.assertFalse((root / "sync-state.json").exists())
                hourly["precipitation"][-1] = 0
                expected = sync_weather(root, "observations")
                self.assertEqual(sync_weather(root, "observations"), expected)
                self.assertEqual(request.call_count, 2)
            with gzip.open(db / "weather_observations.csv.gz", "rt") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(len(rows), 168)
            self.assertEqual(
                json.loads(rows[-1]["variables_and_units"])["precipitation"], 0
            )

            # Upgrade a five-field archive for the very same date. The original vintage remains replayable.
            old_cutoff = datetime.fromisoformat(rows[-1]["available_at"])
            state_file = root / "sync-state.json"
            state_file.write_text(json.dumps({"observations": expected["observations"]}))
            hourly["temperature_2m"] = [12] * len(times)
            hourly["wind_speed_10m"] = [2] * len(times)
            hourly["cloud_cover"] = [60] * len(times)
            with patch.object(weather, "request", return_value=[{"hourly": hourly, "hourly_units": weather.UNITS}]) as request:
                updated = sync_weather(root, "observations")
                self.assertEqual(sync_weather(root, "observations"), updated)
                self.assertEqual(request.call_count, 1)
            with gzip.open(db / "weather_observations.csv.gz", "rt") as stream:
                after = list(csv.DictReader(stream))
            self.assertEqual(after[:len(rows)], rows)
            self.assertEqual(len(after), 2 * len(rows))
            self.assertNotEqual(after[-1]["source_version"], rows[-1]["source_version"])
            self.assertEqual(read_profile(db, first, old_cutoff, (("A", Decimal(1)),),
                                          forecast=False)["hours"][0]["temperature_c"], "1")
            self.assertEqual(json.loads(after[-1]["variables_and_units"])["wind_speed_10m"], 2)

    def test_forecast_uses_existing_export_column_order(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "database"
            db.mkdir()
            with gzip.open(db / "weather_locations.csv.gz", "wt") as stream:
                stream.write("location_id,latitude,longitude\nA,20,110\n")
            fields = [
                "location_id",
                "model_name",
                "issued_at",
                "valid_time",
                "source_version",
                "available_at",
                "ingested_at",
                "variables_and_units",
            ]
            for product in ["forecasts", "observations"]:
                with gzip.open(db / f"weather_{product}.csv.gz", "wt") as stream:
                    csv.writer(stream).writerow(fields)
            first = datetime.now(weather.LOCAL).date()
            hourly = {k: [1] * 168 for k in weather.FIELDS}
            hourly["time"] = [
                (datetime.fromisoformat(str(first)) + timedelta(hours=i)).isoformat()
                for i in range(168)
            ]
            hourly["wind_speed_10m"] = [0] * 168
            hourly["cloud_cover"] = [75] * 168
            hourly["temperature_2m"][-1] = None
            units = {**weather.UNITS, "wind_speed_10m": "km/h"}
            with patch.object(weather, "request", return_value=[{"hourly": hourly, "hourly_units": units}]) as request:
                with self.assertRaisesRegex(RuntimeError, "wind_speed_10m 单位不符"):
                    sync_weather(root, "forecasts")
                units["wind_speed_10m"] = "m/s"
                sync_weather(root, "forecasts")
                params = parse_qs(urlparse(request.call_args.args[0]).query)
                self.assertEqual(params["wind_speed_unit"], ["ms"])
                self.assertEqual(params["forecast_days"], ["16"])
                self.assertIn("cloud_cover", params["hourly"][0].split(","))
            with gzip.open(db / "weather_forecasts.csv.gz", "rt") as stream:
                reader = csv.DictReader(stream)
                self.assertEqual(reader.fieldnames, fields)
                rows = list(reader)
                self.assertEqual(rows[0]["model_name"], "gfs_global")
                last = json.loads(rows[-1]["variables_and_units"])
                self.assertEqual((last["temperature_2m"], last["wind_speed_10m"], last["cloud_cover"]), (None, 0, 75))

    def test_forecast_falls_back_to_latest_published_run(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "database"
            db.mkdir()
            with gzip.open(db / "weather_locations.csv.gz", "wt") as stream:
                stream.write("location_id,latitude,longitude\nA,20,110\n")
            fields = [
                "location_id",
                "model_name",
                "issued_at",
                "valid_time",
                "source_version",
                "available_at",
                "ingested_at",
                "variables_and_units",
            ]
            for product in ["forecasts", "observations"]:
                with gzip.open(db / f"weather_{product}.csv.gz", "wt") as stream:
                    csv.writer(stream).writerow(fields)
            first = datetime.now(weather.LOCAL).date() - timedelta(days=1)
            hourly = {k: [1] * 168 for k in weather.FIELDS}
            hourly["time"] = [
                (datetime.fromisoformat(str(first)) + timedelta(hours=i)).isoformat()
                for i in range(168)
            ]
            requested = []

            def request(url):
                requested.append(url)
                if len(requested) == 1:
                    raise weather.ModelRunUnavailable("该起报尚未发布")
                if len(requested) == 2:
                    empty = {k: [None] * 168 for k in weather.FIELDS}
                    return [{"hourly": empty | {"time": hourly["time"]}}]
                return [{"hourly": hourly, "hourly_units": weather.UNITS}]

            with patch.object(weather, "request", side_effect=request):
                state = sync_weather(root, "forecasts")
            self.assertEqual(len(requested), 3)
            runs = [
                datetime.fromisoformat(parse_qs(urlparse(url).query)["run"][0]).replace(
                    tzinfo=timezone.utc
                )
                for url in requested
            ]
            self.assertEqual(runs[1], runs[0] - timedelta(hours=6))
            self.assertEqual(runs[2], runs[0] - timedelta(hours=12))
            self.assertEqual(state["forecasts"], runs[2].isoformat())
            with gzip.open(db / "weather_forecasts.csv.gz", "rt") as stream:
                rows = list(csv.DictReader(stream))
            self.assertTrue(rows)
            self.assertEqual({row["issued_at"] for row in rows}, {runs[2].isoformat()})

    def test_forecast_waits_when_newer_runs_are_not_published(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "database"
            db.mkdir()
            with gzip.open(db / "weather_locations.csv.gz", "wt") as stream:
                stream.write("location_id,latitude,longitude\nA,20,110\n")
            fields = [
                "location_id",
                "model_name",
                "issued_at",
                "valid_time",
                "source_version",
                "available_at",
                "ingested_at",
                "variables_and_units",
            ]
            for product in ["forecasts", "observations"]:
                with gzip.open(db / f"weather_{product}.csv.gz", "wt") as stream:
                    csv.writer(stream).writerow(fields)
            now = datetime.now(timezone.utc)
            ready = now - timedelta(hours=6)
            run = ready.replace(
                hour=(ready.hour // 6) * 6, minute=0, second=0, microsecond=0
            )
            state = {
                "observations": "2026-12-01",
                "forecasts": (run - timedelta(hours=6)).isoformat(),
            }
            (root / "sync-state.json").write_text(json.dumps(state))
            with patch.object(
                weather, "request", side_effect=weather.ModelRunUnavailable("未发布")
            ) as request:
                identities = {path: file_identity(path) for path in db.glob("*.gz")}
                self.assertEqual(sync_weather(root, "forecasts"), state)
                self.assertEqual(request.call_count, 1)
                self.assertEqual({p: file_identity(p) for p in identities}, identities)


class WeatherRelay(unittest.TestCase):
    def test_out_of_order_batch_is_published_once_without_backdating_local_receipt(self):
        from src.markets.weather_archive import measurements, weather_batches

        dsn = self.enterContext(temporary_database("weather_late"))
        migrate(dsn)
        root = Path(self.enterContext(TemporaryDirectory())) / "sample" / "weather"
        db = root / "database"
        db.mkdir(parents=True)
        with gzip.open(db / "weather_locations.csv.gz", "wt") as stream:
            stream.write("location_id,latitude,longitude\ncity,20,110\n")
        cities = weather_sync.cities_from(db / "weather_locations.csv.gz")
        path = db / "weather_observations.csv.gz"
        fetched = datetime(2020, 1, 10, tzinfo=timezone.utc)
        for product in ("observations", "forecasts"):
            with gzip.open(db / f"weather_{product}.csv.gz", "wt") as stream:
                stream.write("source_version,valid_time,available_at,ingested_at,location_id,variables_and_units\n")

        def collect(number):
            stamp = fetched.replace(day=number)
            def batch(product, cities, state, *, origin):
                state.update(observations=str(stamp.date()), observation_request_fields=["temperature_2m"])
                data = dict(model="test", temperature_2m=20, units={"temperature_2m": "°C"},
                            availability_basis="服务器实际取回时间", fetched_at=fetched.isoformat())
                return fetched, [dict(source_version=str(number), valid_time=stamp.isoformat(),
                                      available_at=fetched.isoformat(), ingested_at=fetched.isoformat(),
                                      location_id="city", variables_and_units=json.dumps(data))]
            with patch.object(weather_sync, "acquire", batch):
                weather_sync.collect(dsn, "sample", "observations", cities, {})

        # The two transactions can commit in a different order from sequence allocation.
        with psycopg.connect(dsn) as conn:
            conn.execute("ALTER TABLE upstream_data.weather_batches ALTER COLUMN id RESTART WITH 2")
        collect(2)
        before = datetime.now(timezone.utc)
        sync_weather(root, "observations", relay=dsn)
        with psycopg.connect(dsn) as conn:
            conn.execute("ALTER TABLE upstream_data.weather_batches ALTER COLUMN id RESTART WITH 1")
        collect(1)
        state = sync_weather(root, "observations", relay=dsn)
        self.assertEqual(state["observations"], "2020-01-02")
        self.assertIsNone(weather_sync.receive(dsn, "sample", "observations", cities, state))
        with gzip.open(path, "rt") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual([row["source_version"] for row in rows], ["2", "1"])
        self.assertTrue(all(datetime.fromisoformat(r["ingested_at"]) >= before for r in rows))
        days = {fetched.replace(day=i).date() for i in (1, 2)}
        def strict(at):
            return list(weather_batches(path, days, at, {"city"}, forecast=False, measurements=measurements,
                                        day_cutoffs=dict.fromkeys(days, at)))
        self.assertEqual(strict(fetched), [])
        self.assertEqual(len(strict(datetime.now(timezone.utc))), 2)

    def test_offline_backlog_publishes_once_with_original_availability_after_retry(self):
        dsn = self.enterContext(temporary_database("weather_relay"))
        migrate(dsn)
        root = Path(self.enterContext(TemporaryDirectory())) / "sample" / "weather"
        db = root / "database"
        db.mkdir(parents=True)
        with gzip.open(db / "weather_locations.csv.gz", "wt") as stream:
            stream.write("location_id,latitude,longitude\ncity,20,110\n")
        cities = weather_sync.cities_from(db / "weather_locations.csv.gz")
        for name in ("observations", "forecasts"):
            with gzip.open(db / f"weather_{name}.csv.gz", "wt") as stream:
                stream.write("source_version,valid_time,available_at,location_id\n")
        acquired = datetime(2026, 12, 12, tzinfo=timezone.utc)
        for day in range(1, 7):
            def batch(product, cities, state, *, origin):
                self.assertEqual(origin, "服务器")
                state.update(observations=f"2026-12-{day:02d}", observation_request_fields=["hourly"])
                return acquired, [dict(source_version=str(day), valid_time=str(day),
                                       available_at=acquired.isoformat(), location_id="city")]

            with patch.object(weather_sync, "acquire", batch):
                self.assertEqual(weather_sync.collect(dsn, "sample", "observations", cities, {}), "created")
                self.assertEqual(weather_sync.collect(dsn, "sample", "observations", cities, {}), "unchanged")
        with self.assertRaisesRegex(ValueError, "站点"):
            weather_sync.receive(dsn, "sample", "observations", [], {})
        with patch.object(weather_publish, "publish", side_effect=OSError), self.assertRaises(OSError):
            sync_weather(root, "observations", relay=dsn)
        self.assertFalse((root / "sync-state.json").exists())
        for expected in ("04", "06", "06"):
            state = sync_weather(root, "observations", relay=dsn)
            self.assertEqual(state["observations"], "2026-12-" + expected)
        with gzip.open(db / "weather_observations.csv.gz", "rt") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual([r["source_version"] for r in rows], list("123456"))
        self.assertEqual({r["available_at"] for r in rows}, {acquired.isoformat()})
        receipts = [json.loads(p.read_text()) for p in sorted(root.glob("acquisitions/*/receipt.json"))]
        self.assertEqual([len(r["batches"]) for r in receipts], [4, 2])
        with psycopg.connect(dsn) as conn:
            batches = conn.execute("SELECT id, source_version FROM upstream_data.weather_batches ORDER BY id").fetchall()
        self.assertEqual([(b["id"], b["source_version"], b["acquired_at"]) for r in receipts for b in r["batches"]],
                         [(i, version, acquired.isoformat()) for i, version in batches])


class WeatherCrashRecovery(unittest.TestCase):
    def test_process_exit_between_replacements_and_recovery_retry(self):
        from src.markets.weather_publish import PENDING, weather_writer
        import subprocess
        import sys

        market = Path(self.enterContext(TemporaryDirectory())).resolve() / "guangdong"
        root = market / "weather"
        (root / "database").mkdir(parents=True)
        product = root / "database/weather_observations.csv.gz"
        index = market / "数据库导出清单.json"
        state = root / "sync-state.json"
        receipt = root / "acquisitions/weather-20261221T080000Z/receipt.json"
        for path in (product, index, state):
            path.write_bytes(b"old")
        # os._exit bypasses Python's exception handlers and TemporaryDirectory cleanup.
        script = """
import os, sys
from pathlib import Path
from src.markets.weather_publish import publish, weather_writer
product, index, state, receipt = map(Path, sys.argv[1:])
stage = state.parent / ".weather-stage-test"
stage.mkdir()
moves = [(p.name, p) for p in (product, index, receipt, state)]
for name, _ in moves:
    (stage / name).write_bytes(b"new")
original = Path.replace
def interrupt(source, target):
    if target == state:
        os._exit(77)
    return original(source, target)
Path.replace = interrupt
with weather_writer(state.parent):
    publish(stage, moves)
"""
        result = subprocess.run([sys.executable, "-c", script, product, index, state, receipt])
        self.assertEqual(result.returncode, 77)
        self.assertEqual((product.read_bytes(), state.read_bytes()), (b"new", b"old"))
        self.assertTrue(receipt.is_file())
        original = Path.replace

        def interrupt_again(source, target):
            if target == product:
                raise OSError("recovery interrupted")
            return original(source, target)

        with patch.object(Path, "replace", interrupt_again), self.assertRaisesRegex(OSError, "interrupted"):
            with weather_writer(root):
                self.fail("must not start a new acquisition")
        self.assertTrue((root / PENDING).exists())
        for _ in range(2):
            with weather_writer(root):
                self.assertEqual([p.read_bytes() for p in (product, index, state)], [b"old"] * 3)
                self.assertFalse(receipt.exists())
                self.assertFalse((root / PENDING).exists())


class ScheduledUpdateTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(update_data.primary, "CONFIG", None))
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.local = self.root / ".local"
        self.local.mkdir()
        (self.local / "automation-root").write_text(str(self.root.resolve()))
        self.enterContext(patch.object(update_data, "ROOT", self.root))
        self.enterContext(patch("builtins.print"))
        self.settlements = self.enterContext(patch.object(update_data, "sync_settlements"))
        self.weather = self.enterContext(patch.object(weather_publish, "sync_weather",
                                                     return_value={"observations": "ok", "forecasts": "ok"}))
        self.forecast = self.enterContext(patch.object(update_data.forecast_schedule, "run_configured",
            return_value={"status": "completed", "delivery_date": "2026-12-26", "results": []}))

    def sync(self, *args):
        with patch("sys.argv", ["update-data", "--scheduled", *args]):
            update_data.main()

    def events(self):
        return [json.loads(line) for file in sorted((self.local / "update-runs").glob("*.jsonl"))
                for line in file.read_text().splitlines()]

    def test_server_owns_downloads_and_legacy_publication_is_disabled(self):
        (self.local / "ses-auth.json").write_text("{}")
        with (patch.object(update_data.primary, "CONFIG", {"port": 45432}),
              patch.object(update_data, "local_connection", return_value="relay"),
              patch.object(update_data, "sync_upstream") as upstream):
            self.weather.return_value = {}
            self.sync()
            upstream.assert_not_called()
            self.assertEqual(self.weather.call_count, 4)
            self.assertTrue(all(call.kwargs == {"relay": "relay"} for call in self.weather.call_args_list))

    def test_full_sync_orders_upstream_then_forecast(self):
        (self.local / "ses-auth.json").write_text("{}")
        self.enable_forecast()
        with patch.object(update_data, "sync_upstream", return_value="ok") as upstream:
            self.sync()
        upstream.assert_called_once_with()
        self.forecast.assert_called_once_with(root=self.root, exclude_markets=())
        stages = [(e["stage"], e["status"]) for e in self.events()]
        self.assertLess(stages.index(("upstream", "completed")), stages.index(("scheduled-forecast", "started")))

    def test_scoped_sync_never_starts_full_run_jobs(self):
        (self.local / "ses-auth.json").write_text("{}")
        self.enable_forecast()
        with patch.object(update_data, "sync_upstream") as upstream:
            self.sync("--only", "weather")
            self.sync("--market", "hainan")
        upstream.assert_not_called()
        self.forecast.assert_not_called()

    def test_local_primary_receives_before_weather_and_forecast_without_starting_collector(self):
        self.enable_forecast()
        with (patch.object(update_data.primary, "CONFIG", {"business_database": "gridline_business"}),
              patch.object(update_data, "local_connection", return_value="local"),
              patch.object(update_data.primary, "run", side_effect=AssertionError),
              patch.object(cloud_sync, "pull", return_value={}) as pull):
            self.weather.return_value = {}
            self.sync("--only", "weather")
            pull.assert_not_called()
            self.sync()
        pull.assert_called_once_with()
        self.forecast.assert_called_once_with(root=self.root, exclude_markets=())
        events = self.events()
        stages = [(e["stage"], e["status"]) for e in events if e["run_id"] == events[-1]["run_id"]]
        for product in ("observations", "forecasts"):
            self.assertLess(stages.index(("cloud-sync", "completed")), stages.index((product, "started")))
        self.assertLess(stages.index(("forecasts", "completed")), stages.index(("scheduled-forecast", "started")))

    def test_relay_failure_blocks_generation_and_retry_needs_its_own_success(self):
        self.enable_forecast()
        with (patch.object(update_data.primary, "CONFIG", {"business_database": "gridline_business"}),
              patch.object(update_data, "local_connection", return_value="local"),
              patch.object(cloud_sync, "pull", side_effect=[RuntimeError("接收失败"), {}])):
            self.weather.return_value = {}
            with self.assertLogs(update_data.logger, level="ERROR"), self.assertRaises(SystemExit):
                self.sync()
            self.forecast.assert_not_called()
            self.assertEqual(self.events()[-1]["failures"], ["cloud-sync"])
            self.assertIn(("scheduled-forecast", "skipped"),
                          [(e["stage"], e["status"]) for e in self.events()])
            self.sync()
            self.forecast.assert_called_once_with(root=self.root, exclude_markets=())

    def test_weather_or_ledger_failure_excludes_only_dependent_market(self):
        self.enable_forecast()
        def weather(root, product):
            if root.parent.name == "guangdong" and product == "forecasts":
                raise RuntimeError("天气更新未完成")
            return {product: "ok"}
        self.weather.side_effect = weather
        with self.assertLogs(update_data.logger, level="ERROR"), self.assertRaises(SystemExit):
            self.sync()
        self.forecast.assert_called_once_with(root=self.root, exclude_markets=("guangdong",))
        self.forecast.reset_mock()
        self.weather.side_effect = None
        (self.local / "ses-auth.json").write_text("{}")
        with (patch.object(update_data, "sync_upstream", side_effect=RuntimeError("同步失败")),
              self.assertLogs(update_data.logger, level="ERROR"), self.assertRaises(SystemExit)):
            self.sync()
        self.forecast.assert_called_once_with(root=self.root, exclude_markets=("hainan",))

    def test_missing_auth_skips_upstream(self):
        with patch.object(update_data, "sync_upstream") as upstream:
            self.sync()
        upstream.assert_not_called()
        self.assertTrue(any(e["stage"] == "upstream" and e["status"] == "skipped" for e in self.events()))

    def test_upstream_failure_marks_run_partial(self):
        (self.local / "ses-auth.json").write_text("{}")
        with (patch.object(update_data, "sync_upstream", side_effect=RuntimeError("上游认证失败")),
              self.assertLogs(update_data.logger, level="ERROR"), self.assertRaises(SystemExit)):
            self.sync()
        self.settlements.assert_called()
        self.weather.assert_called()
        ending = self.events()[-1]
        self.assertEqual((ending["stage"], ending["status"], ending["failures"]), ("run", "partial", ["upstream"]))

    def test_upstream_helper_surfaces_dataset_failures_and_accepts_no_data(self):
        root = self.root
        (root / ".local/ses-auth.json").write_text("{}")

        def run(results):
            with (
                patch.object(update_data, "local_connection", return_value="dsn"),
                patch.object(update_data.upstream_sync, "sync_all", return_value=results) as sync,
            ):
                try:
                    return update_data.sync_upstream()
                finally:
                    sync.assert_called_once_with("dsn", auth_path=root / ".local/ses-auth.json")

        summary = run([
            {"dataset": "customer_hourly", "name": "客户分时汇总", "status": "unchanged"},
            {"dataset": "retail_contracts_2027", "name": "2027 零售合同", "status": "no_data"},
        ])
        self.assertEqual(summary, "customer_hourly=unchanged、retail_contracts_2027=no_data")
        with self.assertRaisesRegex(RuntimeError, "全市场电价电量：列结构变更"):
            run([{"dataset": "market_price_volume", "name": "全市场电价电量",
                  "status": "failed", "message": "列结构变更"}])

    def enable_forecast(self, *, only_hainan=False, **options):
        schedule = update_data.forecast_schedule
        groups = {"hainan": ["海南零售"]}
        if not only_hainan:
            groups["guangdong"] = ["广东零售"]
        settings = schedule.enable(self.root, groups)
        schedule._write_settings(self.root, {**settings, **options})

    def test_scheduled_inputs_follow_explicit_scope_and_keep_hainan_study(self):
        self.enable_forecast(only_hainan=True, sync_configured_only=True)
        for folder in ("hainan-forward", "forecast-validation"):
            (self.local / folder).mkdir()
            (self.local / folder / "settings.json").write_text("{}")
        with patch.object(update_data, "_command") as command:
            self.sync()
        self.settlements.assert_called_once_with("hainan")
        self.assertEqual([c.args[0].parent.name for c in self.weather.call_args_list], ["hainan"] * 2)
        self.assertEqual([c.args[0] for c in command.call_args_list], ["forward_validation", "hainan_forward"])
        self.assertIn("--exclude-market=guangdong", command.call_args_list[0].args)
        self.forecast.assert_called_once()
        self.forecast.reset_mock()
        self.settlements.side_effect = RuntimeError("未到")
        with self.assertRaises(SystemExit), self.assertLogs(update_data.logger, level="ERROR"):
            self.sync()
        self.forecast.assert_not_called()

    def test_single_forecast_keeps_existing_input_scope_by_default(self):
        self.enable_forecast(only_hainan=True)
        self.sync()
        self.assertEqual({c.args[0] for c in self.settlements.call_args_list}, {"hainan", "guangdong"})

    def test_failed_readiness_keeps_only_score_jobs_then_scopes_manual_retry_to_retail(self):
        from src import daily

        collect, start = self.archive_fixture()
        now = update_data.datetime.now(update_data.LOCAL)
        self.weather.return_value = {}
        for folder in ("hainan-forward", "forecast-validation"):
            (self.local / folder).mkdir()
            (self.local / folder / "settings.json").write_text("{}")
        with (patch.object(update_data.primary, "CONFIG", {"business_database": "gridline_business"}),
              patch.object(update_data, "local_connection", return_value="test"),
              patch.object(update_data, "require_synced", side_effect=[
                  update_data.SyncRequired("未发布"), {"ledger_days": 4}]) as check,
              patch.object(cloud_sync, "status", return_value={"failed": True, "received_at": now.isoformat()}),
              patch.object(daily, "recheck_hainan", return_value=collect.return_value) as recheck,
              patch.object(update_data, "_command") as command,
              patch.object(update_data.forecast_schedule, "run_due", return_value=self.forecast.return_value) as due):
            with self.assertLogs(update_data.logger, level="ERROR"), self.assertRaises(SystemExit):
                self.sync()
            self.forecast.assert_not_called()
            self.assertEqual(self.events()[-1]["failures"], ["hainan-readiness"])
            self.assertIn("--score-only-market=hainan", command.call_args_list[0].args)
            self.assertEqual(command.call_args_list[1].args[1:], ("--score-only",))
            command.reset_mock()
            check.reset_mock()
            cloud_sync.pull.side_effect = [RuntimeError("private_connection"), {}]
            with self.assertLogs(update_data.logger, level="ERROR") as logs:
                previous, blocked = update_data.run_hainan_daily(start, now)
            self.assertNotIn("private_connection", str((blocked, self.events(), logs.output)))
            self.assertEqual(blocked["status"], "blocked")
            self.assertEqual(blocked["last_received_at"], now.isoformat())
            recheck.assert_called_once_with(start)
            for writer in (collect, command, due, check):
                writer.assert_not_called()
            saved, proof = update_data.run_hainan_daily(start, now)
            self.assertEqual((saved, proof["status"]), (previous, "verified"))
            self.assertEqual(cloud_sync.pull.call_count, 3)
            check.assert_called_once_with("test", through=start + update_data.timedelta(days=6))
            self.assertEqual(due.call_args.args[1]["portfolios"], {"hainan": ["海南零售"]})
            self.assertIn("--exclude-market=guangdong", command.call_args_list[0].args)
            self.assertEqual(command.call_args_list[1].args, ("hainan_forward",))
            collect.assert_called_once()
            self.assertEqual({c.args[0] for c in self.settlements.call_args_list}, {"hainan"})

    def archive_fixture(self):
        from src import daily
        from src.markets import LOCAL
        schedule = update_data.forecast_schedule
        self.enable_forecast(only_hainan=True, sync_configured_only=True, archive_hainan_daily=True)
        self.enterContext(patch.object(update_data.primary, "local_business", return_value=True))
        self.enterContext(patch.object(cloud_sync, "pull"))
        self.enterContext(patch.object(daily, "hainan_connection", return_value="test"))
        clock = self.enterContext(patch.object(update_data, "datetime", wraps=datetime))
        now = datetime(2026, 12, 28, 11, 0, tzinfo=LOCAL)
        clock.now.side_effect = lambda tz: now.astimezone(tz)
        start, cutoff = schedule.due_slot(schedule.load_settings(self.root), now)
        cid = "FC_" + "a" * 64
        request = schedule.request_id("hainan", "海南零售", start, cutoff)
        item = dict(market="hainan", portfolio="海南零售", candidate_id=cid, request_id=request,
                    delivery_date=str(start), status="completed")
        self.forecast.return_value = dict(status="completed", delivery_date=str(start),
                                          cutoff=cutoff.isoformat(), results=[item])
        day = dict(delivery_date=str(start), candidate_id=cid, cutoff=cutoff.astimezone(LOCAL).isoformat(),
                   status="gaps", archive="saved", issues=["settlement_partial"],
                   products=[dict(product=k, verification="gaps") for k in daily.daily_receipt.PRODUCT_IDS])
        return self.enterContext(patch.object(daily, "collect_hainan", return_value=day)), start

    def test_latest_never_writes_when_receipt_fails_or_predates_this_run(self):
        from src import daily

        collect, start = self.archive_fixture()
        now = update_data.datetime.now(update_data.LOCAL)
        self.weather.return_value = {}
        for directory in ("forecast-validation", "hainan-forward"):
            (self.local / directory).mkdir()
            (self.local / directory / "settings.json").write_text("{}")
        with (patch.object(update_data.primary, "CONFIG", {"business_database": "gridline_business"}),
              patch.object(update_data, "local_connection", return_value="test"),
              patch.object(update_data, "require_synced", side_effect=[
                  update_data.SyncRequired("未同步"), {"checked_at": (now - update_data.timedelta(hours=1)).isoformat()},
                  {"checked_at": now.isoformat()}]),
              patch.object(daily, "recheck_hainan") as recheck,
              patch.object(update_data, "_command") as command,
              patch.object(update_data.forecast_schedule, "run_due") as scheduled):
            with self.assertLogs(update_data.logger, level="ERROR"):
                _, proof = update_data.run_hainan_daily(start, now, latest=True)
            self.assertEqual((proof["status"], proof["failed_steps"]), ("blocked", ["hainan-readiness"]))
            _, proof = update_data.run_hainan_daily(start, now, latest=True)
            self.assertEqual(proof["failed_steps"], ["hainan-daily"])
            collect.assert_not_called()
            command.assert_not_called()
            _, proof = update_data.run_hainan_daily(start, now, latest=True)
            self.assertEqual(proof["status"], "verified")
            collect.assert_called_once_with("test", start, latest_cutoff=now, period_end=start + update_data.timedelta(days=6))
            self.assertEqual(command.call_count, 2)
            self.assertIn("--score-only-market=hainan", command.call_args_list[0].args)
            self.assertIn("--score-only", command.call_args_list[1].args)
        recheck.assert_not_called()
        scheduled.assert_not_called()

    def test_only_full_scheduled_run_archives_the_exact_completed_slot(self):
        collect, start = self.archive_fixture()
        self.sync("--only", "weather")
        self.forecast.return_value["status"] = "idle"
        self.sync()
        collect.assert_not_called()
        self.forecast.return_value["status"] = "completed"
        self.sync()
        expected = self.forecast.return_value
        collect.assert_called_once_with("test", start, scheduled=(
            datetime.fromisoformat(expected["cutoff"]), expected["results"][0]["candidate_id"]))
        record = [e for e in self.events() if e["stage"] == "hainan-daily"][-1]
        self.assertEqual((record["status"], len(record["products"])), ("gaps", 6))
        self.assertEqual(record["issues"], ["settlement_partial"])
        collect.return_value["status"] = "incomplete"
        collect.return_value["products"][0]["verification"] = "incomplete"
        self.sync()
        self.assertEqual([e for e in self.events() if e["stage"] == "hainan-daily"][-1]["status"], "incomplete")
        self.assertEqual(collect.call_count, 2)

    def test_receive_failure_rechecks_only_a_matching_local_archive_and_remains_partial(self):
        from src import daily

        collect, start = self.archive_fixture()
        cloud_sync.pull.side_effect = RuntimeError("接收失败")
        saved = collect.return_value
        with patch.object(daily, "recheck_hainan", return_value=saved) as read:
            def failed_sync():
                with self.assertRaises(SystemExit), self.assertLogs(update_data.logger, level="ERROR"):
                    self.sync()
                events = self.events()
                self.assertEqual(events[-1]["status"], "partial")
                self.assertIn("cloud-sync", events[-1]["failures"])
                return [e for e in events if e["stage"] == "hainan-daily"][-1]

            event = failed_sync()
            read.assert_called_once_with(start)
            self.assertEqual((event["mode"], event["status"], event["archive"]), ("local_recheck", "gaps", "saved"))
            self.assertEqual(self.events()[-1]["failures"], ["cloud-sync"])
            for field in ("candidate_id", "archive"):
                read.return_value = dict(saved, **{field: None})
                self.assertEqual(failed_sync()["reason"], "local_archive_unavailable")
            read.return_value = dict(saved, cutoff="2026-12-28T08:00:00+08:00")
            self.assertEqual(failed_sync()["reason"], "archive_candidate_mismatch")
            read.side_effect = ValueError("private_source_row")
            self.assertEqual(failed_sync()["status"], "failed")
            self.assertNotIn("private_source_row", str(self.events()))
            read.reset_mock()
            with patch.object(update_data.forecast_schedule, "due_slot", return_value=None):
                self.assertEqual(failed_sync()["reason"], "before_cutoff")
            self.settlements.side_effect = ValueError("结算失败")
            self.assertEqual(failed_sync()["reason"], "inputs_unavailable")
            read.assert_not_called()
        self.forecast.assert_not_called()
        collect.assert_not_called()

    def test_no_generation_for_skipped_wrong_slot_or_duplicate_receipt(self):
        collect, _ = self.archive_fixture()
        results = self.forecast.return_value["results"]
        saved = results[0]
        for rows in ([], [saved, saved], [dict(saved, status="skipped")], [dict(saved, request_id="wrong")]):
            results[:] = rows
            with self.assertRaises(SystemExit):
                self.sync()
        collect.assert_not_called()

    def test_failed_or_wrong_archive_never_leaks_private_errors_and_is_retried(self):
        collect, _ = self.archive_fixture()
        good = collect.return_value
        collect.side_effect = [ValueError("private_source_row"), dict(good, candidate_id="wrong"), good]
        for _ in range(2):
            with self.assertRaises(SystemExit):
                self.sync()
            self.assertIn("hainan-daily", self.events()[-1]["failures"])
        self.sync()
        self.assertNotIn("private_source_row", str(self.events()))
        self.assertEqual(collect.call_count, 3)

    def test_forecast_failure_is_recorded_after_sync(self):
        self.enable_forecast()
        self.forecast.return_value = {
            "status": "partial", "delivery_date": "2026-12-26",
            "results": [{"market": "hainan", "portfolio": "海南零售", "status": "failed", "error": "缺少可用天气"}],
        }
        with self.assertLogs(update_data.logger, level="ERROR"), self.assertRaises(SystemExit):
            self.sync()
        events = self.events()
        stages = [(e["stage"], e["status"]) for e in events]
        failed = stages.index(("scheduled-forecast", "failed"))
        self.assertLess(stages.index(("scheduled-forecast", "started")), failed)
        self.assertIn("缺少可用天气", events[failed]["error"])

    def test_failed_settlement_market_is_excluded_from_scheduled_forecast(self):
        self.enable_forecast()

        def settlements(market):
            if market == "hainan":
                raise RuntimeError("结算到件失败")

        self.settlements.side_effect = settlements
        with self.assertLogs(update_data.logger, level="ERROR"), self.assertRaises(SystemExit):
            self.sync()
        self.forecast.assert_called_once_with(root=self.root, exclude_markets=("hainan",))
