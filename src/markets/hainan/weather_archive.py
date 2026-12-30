"""Build a local Hainan hourly weather archive from Open-Meteo public data.

The Guangdong workbench keeps observations and issued forecast runs as gzipped
CSV so every comparison can be replayed at a cutoff. Hainan has no retained
weather files, so this module fetches the same public Open-Meteo products and
records the inferred availability time for each row:

* ERA5 reanalysis is treated as available three days after the valid hour
  (``ERA5T 3-day latency``). This is conservative and marked in every row.
* Forecast runs are treated as available six hours after initialization for
  GFS and eight hours for ECMWF IFS. The run time is the publication evidence.

The generated files are local reference data, not settlement evidence. Keep the
receipt with the source URL and fetch time when moving the archive between
machines.
"""

from __future__ import annotations

import argparse
import json
from calendar import monthrange
from copy import deepcopy
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from ...local_db import ROOT
from .. import LOCAL, open_meteo
from ..weather_publish import publish, weather_writer
from .weather_locations import CITIES


ARCHIVE = ROOT / "private-data/hainan/weather"
DATABASE = ARCHIVE / "database"
OBSERVATION_MODEL = "ERA5"
OBSERVATION_LATENCY = timedelta(days=3)
OBSERVATION_SOURCE = "open-meteo-archive-era5-hainan-20261203"


def _months(start: date, end: date):
    current = date(start.year, start.month, 1)
    while current <= end:
        last = date(current.year, current.month, monthrange(current.year, current.month)[1])
        yield max(current, start), min(last, end)
        current = last + timedelta(days=1)


def _observation_available(valid: datetime) -> datetime:
    """One availability instant per local day, so a day is one comparison batch."""
    local_day = valid.astimezone(LOCAL).date() + OBSERVATION_LATENCY
    return datetime.combine(local_day, time(10), LOCAL).astimezone(timezone.utc)


def fetch_observations(start: date, end: date, progress=print, *, database=None, skipped_months=None) -> int:
    rows = []
    for first, last in _months(start, end):
        url = open_meteo.batch_url("https://archive-api.open-meteo.com/v1/archive",
                                   first.isoformat(), last.isoformat(), {"models": "era5"}, cities=CITIES)
        progress(f"实况 {first}..{last}")
        try:
            batch = list(open_meteo.rows(
                open_meteo.request(url), source_version=OBSERVATION_SOURCE, model=OBSERVATION_MODEL,
                source_url=url, issued=None, available_of=_observation_available, cities=CITIES))
            if not batch:
                raise RuntimeError("该时段没有有效小时")
        except RuntimeError as error:
            if skipped_months is None:
                raise
            skipped_months.append({"start": first.isoformat(), "end": last.isoformat(), "reason": str(error)})
            progress(f"跳过实况 {first}..{last}：{error}")
            continue
        rows.extend(batch)
    fields = ("location_id", "valid_time", "source_version", "available_at", "ingested_at", "variables_and_units")
    return open_meteo.write_gzip((database or DATABASE) / "weather_observations.csv.gz", fields, rows, retain=True)


def fetch_forecasts(runs_start: date, runs_end: date, models: tuple[str, ...], progress=print,
                    *, database=None, skipped_runs=None) -> int:
    rows = []
    day = runs_start
    while day <= runs_end:
        for model in models:
            for hour in ((0, 18) if model == "gfs_global" else (0,)):
                run = datetime(day.year, day.month, day.day, hour, tzinfo=timezone.utc)
                url = open_meteo.batch_url("https://single-runs-api.open-meteo.com/v1/forecast", None, None, {
                    "models": model, "run": run.strftime("%Y-%m-%dT%H:%M"), "forecast_days": open_meteo.FORECAST_DAYS[model],
                }, cities=CITIES)
                try:
                    payload = open_meteo.request(url)
                    version = f"open-meteo-single-runs-{model}-{run:%Y%m%dT%H}"
                    batch = list(open_meteo.rows(
                        payload, source_version=version, model=model, source_url=url, issued=run,
                        cities=CITIES, available_of=lambda _, release=run + open_meteo.RUN_LATENCY[model]: release))
                    if not batch:
                        raise RuntimeError("预报批次没有有效小时")
                except RuntimeError as error:
                    if skipped_runs is not None:
                        skipped_runs.append({"model": model, "issued_at": run.isoformat(), "reason": str(error)})
                    progress(f"跳过 {model} {run.isoformat()}：{error}")
                    continue
                progress(f"预报 {model} {run.isoformat()}")
                rows.extend(batch)
        day += timedelta(days=1)
    fields = ("location_id", "model_name", "issued_at", "valid_time", "source_version",
              "available_at", "ingested_at", "variables_and_units")
    return open_meteo.write_gzip((database or DATABASE) / "weather_forecasts.csv.gz", fields, rows, retain=True)


def write_locations(*, database=None) -> int:
    fields = ("location_id", "provider", "latitude", "longitude", "coordinate_system", "details")
    rows = [{
        "location_id": city["location_id"], "provider": "open-meteo",
        "latitude": f"{city['latitude']:.5f}", "longitude": f"{city['longitude']:.5f}",
        "coordinate_system": "WGS84",
        "details": json.dumps({"adcode": city["adcode"], "name": city["city_name"], "provider": "open-meteo",
                               "note": "海南地市或县驻地近似坐标，用于省级等权试算"}, ensure_ascii=False),
    } for city in CITIES]
    return open_meteo.write_gzip((database or DATABASE) / "weather_locations.csv.gz", fields, rows)


def verify_coverage(root):
    """Old receipt paths may be absolute. Resolve only within the restored archive."""
    index = json.loads((root / "气象来源.json").read_text(encoding="utf-8"))
    for receipt in index["acquisitions"]:
        path = root / "acquisitions" / Path(receipt).parent.name / "receipt.json"
        if not path.is_file():
            raise ValueError(f"海南气象回执缺失 {path.parent.name}")
    updated = deepcopy(index)
    open_meteo.update_coverage(updated, root / "database")
    if updated != index:
        raise ValueError("海南气象归档与来源清单覆盖范围不符")


def write_receipt(observations: int, forecasts: int, models: tuple[str, ...],
                  obs_start: date, obs_end: date, runs_start: date, runs_end: date, *,
                  staging=None, skipped_runs=(), skipped_months=()) -> Path:
    when = datetime.now(timezone.utc)
    relative = Path("acquisitions") / f"weather-{when:%Y%m%dT%H%M%S%fZ}"
    directory = (staging or ARCHIVE) / relative
    directory.mkdir(parents=True)
    index_path = ARCHIVE / "气象来源.json"
    previous = json.loads(index_path.read_text(encoding="utf-8")) if index_path.is_file() else {}
    receipt = {
        "status": "PARTIAL" if skipped_runs or skipped_months else "IMPORTED",
        "skipped_runs": list(skipped_runs),
        "skipped_observations": list(skipped_months),
        "request": {
            "observations": {"start": obs_start.isoformat(), "end": obs_end.isoformat()} if observations else None,
            "forecasts": {"runs_start": runs_start.isoformat(), "runs_end": runs_end.isoformat(),
                          "models": list(models)} if forecasts else None,
        },
        "source": {
            "archive_api": "https://archive-api.open-meteo.com/v1/archive",
            "forecast_api": "https://single-runs-api.open-meteo.com/v1/forecast",
            "models": list(models), "observation_model": OBSERVATION_MODEL,
            "license": "CC BY 4.0 (Open-Meteo API data)",
            "attribution": "Weather data by Open-Meteo.com. ERA5 generated using Copernicus Climate Change Service information.",
            "user_agent": open_meteo.USER_AGENT,
        },
        "observations": previous.get("observations", {"availability_basis": "ERA5T 3日延迟推定（按日 10:00 可用）"}),
        "forecasts": previous.get("forecasts", {"availability_basis": "GFS 起报后6小时 / ECMWF IFS 起报后8小时推定"}),
        "cities": [city["location_id"] for city in CITIES],
        "fetched_at": when.isoformat(),
        "output": str(DATABASE),
        "acquisitions": [*previous.get("acquisitions", []), str(ARCHIVE / relative / "receipt.json")],
    }
    # Both the archived receipt and the current index describe coverage after this request.
    for product, count in (("observations", observations), ("forecasts", forecasts)):
        if count:
            receipt[product]["acquisition"] = str(ARCHIVE / relative / "receipt.json")
    open_meteo.update_coverage(receipt, staging / "database" if staging else DATABASE)
    content = json.dumps(receipt, ensure_ascii=False, indent=2)
    (directory / "receipt.json").write_text(content, encoding="utf-8")
    ((staging or ARCHIVE) / index_path.name).write_text(content, encoding="utf-8")
    return directory


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="获取海南小时气象归档")
    parser.add_argument("--observations-start", type=date.fromisoformat, default=date(2026, 7, 1))
    parser.add_argument("--observations-end", type=date.fromisoformat, default=date(2026, 12, 2))
    parser.add_argument("--runs-start", type=date.fromisoformat, default=date(2026, 11, 15))
    parser.add_argument("--runs-end", type=date.fromisoformat, default=date(2026, 12, 3))
    parser.add_argument("--models", default="gfs_global,ecmwf_ifs")
    parser.add_argument("--skip-observations", action="store_true")
    parser.add_argument("--skip-forecasts", action="store_true")
    parser.add_argument("--refresh-index", action="store_true", help="只用现有归档校正来源索引的覆盖范围和行数")
    args = parser.parse_args(argv)
    models = tuple(model.strip() for model in args.models.split(",") if model.strip())
    if args.skip_observations and args.skip_forecasts:
        parser.error("请至少选择一个气象产品")
    if not args.skip_forecasts and (not models or set(models) - open_meteo.RUN_LATENCY.keys()):
        parser.error("请选择已支持的预报模型")
    DATABASE.mkdir(parents=True, exist_ok=True)
    with weather_writer(ARCHIVE), TemporaryDirectory(dir=ARCHIVE, prefix=".weather-stage-") as temp:
        staging = Path(temp)
        if args.refresh_index:
            index_path = ARCHIVE / "气象来源.json"
            original = index_path.read_text(encoding="utf-8")
            index = json.loads(original)
            open_meteo.update_coverage(index, DATABASE)
            if index != json.loads(original):
                updated = staging / index_path.name
                updated.write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
                updated.replace(index_path)
            print(f"已核对归档覆盖范围：{index_path}")
            return
        database = staging / "database"
        database.mkdir()
        products = ["locations"]
        if not args.skip_observations:
            products.append("observations")
        if not args.skip_forecasts:
            products.append("forecasts")
        files = []
        for product in ("locations", "observations", "forecasts"):
            name = f"weather_{product}.csv.gz"
            old = DATABASE / name
            if old.exists():
                (database / name).hardlink_to(old)
            if product in products:
                files.append((Path("database") / name, old))
        skipped, skipped_months = [], []
        locations = write_locations(database=database)
        observations = 0 if args.skip_observations else fetch_observations(
            args.observations_start, args.observations_end, database=database, skipped_months=skipped_months)
        forecasts = 0 if args.skip_forecasts else fetch_forecasts(
            args.runs_start, args.runs_end, models, database=database, skipped_runs=skipped)
        directory = write_receipt(observations, forecasts, models, args.observations_start, args.observations_end,
                                  args.runs_start, args.runs_end, staging=staging, skipped_runs=skipped,
                                  skipped_months=skipped_months)
        relative = directory.relative_to(staging) / "receipt.json"
        receipt = ARCHIVE / relative
        publish(staging, [*files, (relative, receipt), ("气象来源.json", ARCHIVE / "气象来源.json")])
    print(f"海南天气：{locations} 个地点、{observations} 行实况、{forecasts} 行预报；凭据 {receipt}")


if __name__ == "__main__":
    main()
