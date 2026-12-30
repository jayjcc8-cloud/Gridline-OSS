"""Open-Meteo acquisition and hourly archive format shared across markets."""

import csv
import gzip
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from . import LOCAL
from .weather_archive import FIELDS as REFERENCE_FIELDS, MONITOR_FIELDS

USER_AGENT = "Gridline/0.1 (hourly weather archive)"
FIELDS = tuple(key for _, key, _ in REFERENCE_FIELDS)
UNITS = {key: unit for _, key, unit in MONITOR_FIELDS}
RUN_LATENCY = {"gfs_global": timedelta(hours=6), "ecmwf_ifs": timedelta(hours=8)}
FORECAST_DAYS = {"gfs_global": "16", "ecmwf_ifs": "15"}


def utc(value: str) -> datetime:
    local = datetime.fromisoformat(value)
    if local.utcoffset() is None:
        local = local.replace(tzinfo=LOCAL)
    return local.astimezone(timezone.utc)


class ModelRunUnavailable(RuntimeError):
    """The single-runs API has not published the requested model run yet."""


def request(url: str) -> object:
    req = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    last = None
    for attempt in range(3):
        try:
            with urlopen(req, timeout=60) as response:
                return json.load(response)
        except HTTPError as error:
            if error.code == 400:
                detail = error.read().decode("utf-8", "replace")
                if "model run is not available" in detail:
                    # Retrying cannot help: the run has simply not been published.
                    raise ModelRunUnavailable(f"Open-Meteo 尚未发布起报：{detail}") from error
                last = RuntimeError(f"HTTP 400：{detail}")
            else:
                last = error
        except (URLError, TimeoutError) as error:
            last = error
    raise RuntimeError(f"Open-Meteo 请求失败：{url}（{last}）") from last


def batch_url(endpoint: str, start: str | None, end: str | None, extra: dict[str, str], *, cities) -> str:
    params = {
        "latitude": ",".join(f"{city['latitude']:.4f}" for city in cities),
        "longitude": ",".join(f"{city['longitude']:.4f}" for city in cities),
        "hourly": ",".join(UNITS),
        "wind_speed_unit": "ms",
        "timezone": "Asia/Shanghai",
        **extra,
    }
    if start:
        params["start_date"] = start
    if end:
        params["end_date"] = end
    return endpoint + "?" + urlencode(params)


def _responses(payload: object) -> list[dict]:
    if isinstance(payload, dict):
        return [payload]
    if isinstance(payload, list) and all(isinstance(item, dict) for item in payload):
        return payload
    raise RuntimeError("Open-Meteo 响应不是预期的城市数组")


def rows(payload: object, *, source_version: str, model: str, source_url: str,
          issued: datetime | None, available_of, cities, origin=None) -> Iterable[dict]:
    responses = _responses(payload)
    if len(responses) != len(cities):
        raise RuntimeError(f"Open-Meteo 返回 {len(responses)} 个城市，预期 {len(cities)}")
    fetched_at = datetime.now(timezone.utc).isoformat()
    for city, data in zip(cities, responses, strict=True):
        hourly = data.get("hourly") or {}
        times = hourly.get("time") or []
        units = data.get("hourly_units") or {}
        series = {field: hourly.get(field) or [] for field in UNITS}
        for field, entries in series.items():
            if any(v is not None for v in entries) and units.get(field) != UNITS[field]:
                raise RuntimeError(f"Open-Meteo {field} 单位不符，预期 {UNITS[field]}，收到 {units.get(field)}")
        seen = set()
        for index, local_time in enumerate(times):
            valid = utc(local_time)
            if valid in seen or valid.minute or valid.second or valid.microsecond:
                raise ValueError(f"Open-Meteo 时段重复或不是整点：{city['location_id']} {local_time}")
            seen.add(valid)
            available = available_of(valid)
            values = {field: (points[index] if index < len(points) else None) for field, points in series.items()}
            if all(value is None for value in values.values()):
                continue
            variables = {
                "model": model,
                "units": units,
                "source_url": source_url,
                # Historical downloads may have an inferred availability earlier than receipt.
                "fetched_at": available.isoformat() if origin or issued is None else fetched_at,
                "availability_basis": (
                    f"{origin}实际取回时间" if origin else
                    "ERA5T 3日延迟推定（按日 10:00 可用）" if issued is None
                    else f"{model} 起报后{RUN_LATENCY[model].total_seconds()/3600:g}小时推定"
                ),
                **({"run": issued.isoformat()} if issued is not None else {}),
                **values,
            }
            yield {
                "location_id": city["location_id"],
                "valid_time": valid.isoformat(sep=" "),
                "source_version": source_version,
                "available_at": available.isoformat(),
                "ingested_at": fetched_at,
                "variables_and_units": json.dumps(variables, ensure_ascii=False, separators=(",", ":")),
                **({"model_name": model, "issued_at": issued.isoformat()} if issued is not None else {}),
            }


def write_gzip(path: Path, fields: tuple[str, ...], rows: Iterable[dict], *, retain=False) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    # A source version identifies an observation product or a single model run.
    def key(row):
        return row["source_version"], row["location_id"], row["valid_time"]

    if retain:
        pending = {key(row): row for row in rows}
        if not pending:
            raise RuntimeError(f"{path.name} 没有取得有效气象记录")
        rows = pending.values()
    with TemporaryDirectory(dir=path.parent) as directory:
        staged = Path(directory) / path.name
        count = 0
        with gzip.open(staged, "wt", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            if retain and path.exists():
                with gzip.open(path, "rt", encoding="utf-8", newline="") as previous:
                    reader = csv.DictReader(previous)
                    if reader.fieldnames != list(fields):
                        raise ValueError(f"{path.name} 原归档列与当前格式不一致")
                    for old in reader:
                        writer.writerow(old)
                        pending.pop(key(old), None)
                        count += 1
                if not pending:
                    return count
            for row in rows:
                writer.writerow(row)
                count += 1
        staged.replace(path)
        return count


def update_coverage(index, database, *, products=("observations", "forecasts")):
    """Scan both archives for verification, or only the changed products during publication."""
    for product in products:
        path = database / f"weather_{product}.csv.gz"
        dates, models = set(), set()
        rows = 0
        if path.is_file():
            with gzip.open(path, "rt", encoding="utf-8", newline="") as stream:
                for row in csv.DictReader(stream):
                    rows += 1
                    if product == "forecasts":
                        dates.add(row["issued_at"][:10])
                        models.add(row["model_name"])
                    else:
                        dates.add(datetime.fromisoformat(row["valid_time"]).astimezone(LOCAL).date().isoformat())
        elif index[product].get("rows"):
            raise FileNotFoundError(f"来源索引中登记的 {path.name} 不存在")
        prefix = "runs_" if product == "forecasts" else ""
        index[product].update({"rows": rows, prefix + "start": min(dates, default=None),
                              prefix + "end": max(dates, default=None)})
        if product == "forecasts":
            index["source"]["models"] = sorted(models)
