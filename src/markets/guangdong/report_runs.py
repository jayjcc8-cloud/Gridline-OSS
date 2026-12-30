"""Supplemental public GFS runs for historical Guangdong daily reports."""

import argparse
import csv
import gzip
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta, timezone
from decimal import Context, localcontext
from email.utils import parsedate_to_datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from . import weather_similarity
from .. import weather_archive
from .. import LOCAL


def _upstream_files(day, issued):
    start = (datetime.combine(day, time(), LOCAL) - issued) // timedelta(hours=1)
    prefix = f"https://noaa-gfs-bdp-pds.s3.amazonaws.com/gfs.{issued:%Y%m%d}/{issued:%H}/atmos/gfs.t{issued:%H}z.pgrb2.0p25.f"
    return [prefix + f"{lead:03d}" for lead in range(start - 1, start + 24)]


def _public_run_profile(run, day, cutoff, weights):
    """The release evidence covers the full delivery day, including the preceding accumulation boundary."""
    if run["delivery_date"] != day.isoformat() or run["model_id"] != "gfs_global":
        return None
    issued = weather_archive.timestamp(run["issued_at"]).astimezone(timezone.utc)
    retrieved = weather_archive.timestamp(run["retrieved_at"])
    releases = {entry["url"]: weather_archive.timestamp(entry["last_modified"]) for entry in run["upstream_files"]}
    stamps = [releases[url] for url in _upstream_files(day, issued)]
    available = max(stamps)
    if min(stamps) < issued or available > cutoff or available > retrieved:
        return None
    cells = {}
    for city in weights:
        point = run["cities"][city]
        if point["utc_offset_seconds"] != 28800:
            return None
        hourly = point["hourly"]
        indices = {t: i for i, t in enumerate(hourly["time"])}
        if len(indices) != len(hourly["time"]):
            return None
        for hour in range(24):
            index = indices[f"{day}T{hour:02}:00"]
            values = {name: hourly[name][index] for _, name, _ in weather_archive.FIELDS}
            cells[city, hour] = weather_archive.measurements({**values, "units": point["hourly_units"]})
    info = {"date": day.isoformat(), "model": "GFS", "source_version": f"open-meteo-single-runs-gfs_global-{issued:%Y%m%dT%H}",
            "issued_at": issued.isoformat(), "available_at": available.isoformat(), "retrieved_at": retrieved.isoformat(),
            "availability_basis": "NOAA GFS 原始逐时文件最晚发布时间", "historical_backfill": True,
            "source_url": run["source_url"]}
    with localcontext(Context(prec=34)):
        profile = weather_archive.weighted_profile(info, cells, weights)
    return profile if profile["status"] == "available" else None


def archived_report_forecast(day, cutoff, weights, directory=None, *, allow_late_weights=False):
    """Read a complete public run for report comparison only. Never change the candidate's frozen inputs."""
    root = directory if directory is not None else weather_similarity.ARCHIVE_DIR.parent / "report-runs"
    paths = sorted((root / day.isoformat()).glob("*.json.gz"), reverse=True)
    if not paths:
        return None
    try:
        active = weather_archive.active_cities(weights, cutoff, weather_similarity.CITY_IDS,
                                               weather_similarity.CITY_COVERAGE_ERROR, allow_late_weights=allow_late_weights)
    except ValueError:
        return None
    for path in paths:
        try:
            with gzip.open(path, "rt", encoding="utf-8") as stream:
                run = json.load(stream)
            profile = _public_run_profile(run, day, cutoff, active)
        except (OSError, EOFError, ValueError, KeyError, IndexError, TypeError, AttributeError):
            continue
        if profile is not None:
            return profile
    return None


def _release_record(url):
    with urlopen(Request(url, method="HEAD"), timeout=30) as response:
        stamp = parsedate_to_datetime(response.headers["Last-Modified"])
    return {"url": url, "last_modified": stamp.isoformat()}


def _check_saved(path, day, issued, cutoff, cities):
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        saved = json.load(stream)
    if saved["issued_at"] != issued.isoformat() or not _public_run_profile(saved, day, cutoff, cities):
        raise ValueError("原有归档未通过城市、批次或截止时间核验")
    return path


def archive_public_run(day, issued, cutoff, directory=None):
    """Retain one verified run. All network I/O belongs to the importer."""
    if issued.utcoffset() is None or cutoff.utcoffset() is None:
        raise ValueError("起报和预测截止时间都需要明确时区")
    issued = issued.astimezone(timezone.utc)
    first = (datetime.combine(day, time(), LOCAL) - issued) // timedelta(hours=1)
    if (issued > cutoff or issued.hour % 6 or issued.minute or issued.second or issued.microsecond
            or first < 1 or first + 23 > 120):
        raise ValueError("请选择截止前的 GFS 整次起报，交付日须在该模型逐时覆盖范围内")
    archive = weather_similarity.ARCHIVE_DIR
    root = directory if directory is not None else archive.parent / "report-runs"
    path = root / day.isoformat() / f"{issued:%Y%m%dT%H}Z.json.gz"
    all_cities = dict.fromkeys(sorted(weather_similarity.CITY_IDS), 1)
    if path.is_file():
        return _check_saved(path, day, issued, cutoff, all_cities)
    with gzip.open(archive / "weather_locations.csv.gz", "rt", encoding="utf-8") as stream:
        locations = {row["location_id"]: row for row in csv.DictReader(stream)}
    if locations.keys() != all_cities.keys():
        raise ValueError("补录需要省内 21 个地市的位置")
    params = {key: ",".join(locations[city][key] for city in all_cities) for key in ("latitude", "longitude")}
    params.update(hourly=",".join(name for _, name, _ in weather_archive.FIELDS), models="gfs_global",
                  timezone="Asia/Shanghai", run=issued.strftime("%Y-%m-%dT%H:%M"), forecast_hours=first + 24)
    source = "https://single-runs-api.open-meteo.com/v1/forecast?" + urlencode(params)
    with ThreadPoolExecutor(max_workers=4) as pool:
        releases = list(pool.map(_release_record, _upstream_files(day, issued)))
    with urlopen(source, timeout=45) as response:
        cities = dict(zip(all_cities, json.load(response), strict=True))
    for i, (city, point) in enumerate(cities.items()):
        if (point.get("location_id", 0) != i or
                any(abs(point[key] - float(locations[city][key])) > 0.5 for key in ("latitude", "longitude"))):
            raise ValueError(f"{city} 的响应地点与请求坐标不符")
    result = {"delivery_date": day.isoformat(), "model_id": "gfs_global", "issued_at": issued.isoformat(),
              "retrieved_at": datetime.now(timezone.utc).isoformat(), "source_url": source,
              "upstream_files": releases, "cities": cities}
    if not _public_run_profile(result, day, cutoff, all_cities):
        raise ValueError("该次预报未通过发布时间或 21 地市全天逐时数据核验")
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as staging:
        temp = Path(staging) / path.name
        with gzip.open(temp, "wt", encoding="utf-8") as stream:
            json.dump(result, stream, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        try:
            path.hardlink_to(temp)
        except FileExistsError:
            return _check_saved(path, day, issued, cutoff, all_cities)
    return path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="按起报时间补录广东日报的交付日预报")
    parser.add_argument("--date", required=True, type=date.fromisoformat)
    parser.add_argument("--run", required=True, type=datetime.fromisoformat)
    parser.add_argument("--cutoff", required=True, type=datetime.fromisoformat)
    args = parser.parse_args()
    print(archive_public_run(args.date, args.run, args.cutoff))
