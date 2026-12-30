"""Read versioned hourly weather and build weighted profiles for either market."""

from collections import OrderedDict, defaultdict, deque
from copy import deepcopy
import csv
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Context, Decimal, InvalidOperation, localcontext
from functools import lru_cache
import gzip
import json
import logging
from io import BufferedReader, BytesIO
from itertools import batched, zip_longest
from threading import Lock
from types import MappingProxyType
import zlib

from . import LOCAL


@lru_cache(maxsize=16384)
def timestamp(value):
    if not value:
        return None
    moment = datetime.fromisoformat(value)
    if moment.utcoffset() is None:
        raise ValueError("天气档案时间缺少时区")
    return moment


def number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = value if type(value) is Decimal else Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def active_cities(weights, cutoff, city_ids, coverage_error, *, allow_late_weights=False):
    if not isinstance(weights, dict) or not weights.get("version") or not weights.get("source"):
        raise ValueError("省级天气权重缺少版本或来源")
    available = timestamp(weights.get("available_at"))
    if available is None or (available > cutoff and not allow_late_weights):
        raise ValueError("预测截止时没有可用的省级天气权重版本")
    cities = weights.get("cities", {})
    if set(cities) != city_ids:
        raise ValueError(coverage_error)
    active = {}
    for city, value in cities.items():
        weight = number(value)
        if weight is None or weight < 0:
            raise ValueError("天气权重须为有限非负数")
        if weight > 0:
            active[city] = weight
    if not active:
        raise ValueError("天气权重合计须大于零")
    return active


def _source(row, data, forecast):
    available = timestamp(row["available_at"])
    if forecast:
        issued = timestamp(row["issued_at"])
        if not issued or not available or issued > available:
            return None
        return (row["model_name"], row["source_version"], issued, available), available, "预报批次本地可用时间"
    fetched = timestamp(data.get("fetched_at"))
    ingested = timestamp(row["ingested_at"])
    # Historical exports may repeat a provider's source version over several acquisitions.
    # Keep the acquisition time in the key so cities from different pulls never mix.
    if available is not None:
        acquired = fetched or available
        available = max(available, acquired)
        basis = "历史天气本地可用时间"
    elif fetched is not None and ingested is not None:
        acquired, available = fetched, max(fetched, ingested)
        basis = "历史天气取回时间与旧库入库时间的较晚值"
    else:
        return None
    return (data.get("model") or data.get("observation_type"), row["source_version"], None, acquired), available, basis


_INDEX_MIN_BYTES = 256 * 1024


@lru_cache(maxsize=4)
def _archive_index(path, identity):
    """Keep compressed day slices of each province's observations and forecasts."""
    @lru_cache(maxsize=8192)
    def local_day(raw):
        valid = timestamp(raw.decode())
        return valid.astimezone(LOCAL).date() if valid else None

    by_day = defaultdict(list)
    with BufferedReader(gzip.open(path, "rb"), buffer_size=1024 * 1024) as stream:
        header = stream.readline().decode("utf-8-sig")
        fields = next(csv.reader([header]), [])
        if fields[:1] != ["location_id"] or fields.count("valid_time") != 1 or header.count('"') % 2:
            return None
        index = fields.index("valid_time")
        # The publisher uses unquoted ISO timestamps before the JSON column.
        # Quoted keys, multiline CSV and unfamiliar layouts use the full CSV reader.
        for block in batched(stream, 4096):
            slices = defaultdict(bytearray)
            for line in block:
                parts = line.split(b",", index + 1)
                if len(parts) <= index or b'"' in b','.join(parts[:index + 1]) or line.count(b'"') % 2:
                    return None
                try:
                    day = local_day(parts[index])
                    if day is None:
                        return None
                except (ValueError, OverflowError):
                    return None
                slices[day].extend(line)
            for day, rows in slices.items():
                by_day[day].append(zlib.compress(rows, 1))
    return fields, by_day


def _day_index(path, identity):
    # Small extracts cost less to read directly. Avoid indexing a missing file.
    if identity and identity[-1] >= _INDEX_MIN_BYTES:
        return _archive_index(path, identity)


def _weather_rows(path, days, cities, *, identity=None):
    indexed = _day_index(path, identity or file_identity(path))
    if indexed is None:
        with gzip.open(path, "rt", encoding="utf-8-sig", newline="") as stream:
            yield from csv.DictReader(stream)
        return
    fields, by_day = indexed
    prefixes = tuple(city.encode() + b"," for city in cities)
    for day, chunks in by_day.items():
        if days is None or day in days:
            for chunk in chunks:
                lines = BytesIO(zlib.decompress(chunk))
                selected = (line.decode() for line in lines if line.startswith(prefixes))
                for values in csv.reader(selected):
                    if values:
                        row = dict(zip_longest(fields, values))
                        if len(values) > len(fields):
                            row[None] = values[len(fields):]
                        yield row


@dataclass(frozen=True, slots=True, eq=False)
class _ReceiptSnapshot:
    """A reload can gain or lose readable receipts even when directory metadata is unchanged."""
    cloud: MappingProxyType
    imports: tuple


@lru_cache(maxsize=8)
def _receipts(folder, identity):
    """Earliest provable local receipt. An old high-water mark cannot identify intermediate runs."""
    cloud, imports = {}, []
    for path in sorted(folder.glob("weather-*/receipt.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logging.getLogger(__name__).warning("气象回执无法读取，未用作本机到件凭证 %s", path.parent.name)
            continue
        if not isinstance(record, dict):
            continue  # Older downloads also left lists of HTTP request summaries.
        if record.get("acquired_at") and record.get("products"):
            received = timestamp(record.get("received_at"))
            if not received:
                # Legacy relay receipts use UTC in the directory name, not in acquired_at.
                stamp = path.parent.name.removeprefix("weather-")
                fmt = "%Y%m%dT%H%M%S%fZ" if len(stamp) > 16 else "%Y%m%dT%H%M%SZ"
                received = datetime.strptime(stamp, fmt).replace(tzinfo=UTC)
            for name in record["products"]:
                for batch in record.get("batches", [record]):
                    key = name, batch.get("source_version"), timestamp(batch["acquired_at"])
                    cloud[key] = min(received, cloud.get(key, received))
        elif (record.get("status") == "IMPORTED" and isinstance(record.get("observations"), dict)
              and record["observations"].get("rows") and record.get("source", {}).get("observation_model")):
            # Early ERA5 exports used the inferred release time for all three CSV clocks.
            period = record.get("request", {}).get("observations", record["observations"])
            if period:
                imports.append((record["source"]["observation_model"], period["start"], period["end"],
                                timestamp(record["fetched_at"])))
    return _ReceiptSnapshot(MappingProxyType(cloud), tuple(imports))


def _local_availability(row, data, available, day, name, receipts):
    """A server fetch or inferred release alone does not prove local availability."""
    ingested = timestamp(row.get("ingested_at"))
    if ingested is None:
        return None
    fetched = timestamp(data.get("fetched_at"))
    origin = data.get("availability_basis") or ""
    if origin == "服务器实际取回时间":
        receipt = (receipts.cloud.get((name, row["source_version"], fetched))
                   or receipts.cloud.get((name, None, fetched)))
    elif origin.startswith("ERA5T") and ingested == fetched:
        date = day.isoformat()
        receipt = min((at for model, first, last, at in receipts.imports
                       if model == data.get("model") and first <= date <= last), default=None)
    else:
        receipt = ingested
    return max(available, ingested, fetched or ingested, receipt) if receipt else None


def _weather_points(path, days, cities, forecast, receipts, *, identity=None):
    """Parse source and local arrival once, before cutoff and duplicate checks."""
    @lru_cache(maxsize=2048)
    def local_hour(raw):
        valid = timestamp(raw)
        if valid is not None:
            local = valid.astimezone(LOCAL)
            if not (local.minute or local.second or local.microsecond):
                return valid, local.date(), local.hour

    decode = json.JSONDecoder(parse_float=Decimal).decode
    for row in _weather_rows(path, days, cities, identity=identity):
        city = row["location_id"]
        if city not in cities:
            continue
        point = local_hour(row["valid_time"])
        if point is None:
            continue
        valid, day, hour = point
        if days is not None and day not in days:
            continue
        data = decode(row["variables_and_units"])
        source = _source(row, data, forecast)
        if source is None:
            continue
        batch_key, available, basis = source
        if receipts is not None:
            available = _local_availability(row, data, available, day, path.name, receipts)
            if available is None:
                continue
            basis = "可用、取回和本地入库时间的较晚值"
        if (not forecast and valid > available) or not batch_key[0] or not batch_key[1]:
            continue
        yield day, batch_key, available, basis, city, hour, data, None


_FORECAST_DAY_MAX_ROWS = 24_000


@lru_cache(maxsize=8)
def _forecast_temperature_day(path, identity, receipts, day, cities):
    """Bound reuse to a rolling week plus its lag. Never collapse rows across arrivals."""
    names = {city: city for city in cities}
    sources, values, rows = {}, {}, []
    for _, key, available, basis, city, hour, data, _ in _weather_points(
            path, {day}, cities, True, receipts, identity=identity):
        # Defer unusual units or values to normal validation *after* the cutoff check.
        if (len(rows) >= _FORECAST_DAY_MAX_ROWS or not isinstance(data.get("units"), dict)
                or type(data.get(_TEMPERATURE_FIELD[1])) not in (Decimal, int)):
            return None
        # Share immutable values within this day. Equality alone loses offsets and decimal scale.
        key = sources.setdefault((key, key[2].tzinfo, key[3].tzinfo), key)
        pair = temperature_measurements(data)
        pair = values.setdefault(str(pair[0]), pair)
        rows.append((day, key, available, basis, names[city], hour, None, pair))
    return tuple(rows)


def _forecast_temperature_points(path, days, cities, receipts):
    identity = file_identity(path)
    index = _day_index(path, identity)
    if index is None:
        yield from _weather_points(path, days, cities, True, receipts)
        return
    cities = frozenset(cities)
    for day in index[1]:  # Preserve archive order, including which invalid row is seen first.
        if day in days:
            rows = _forecast_temperature_day(path, identity, receipts, day, cities)
            if rows is None:
                rows = _weather_points(path, {day}, cities, True, receipts, identity=identity)
            yield from rows


def weather_batches(path, days, cutoff, city_weights, *, forecast, measurements, merge_conflicts=None,
                    include_product_details=False, arrivals=None, day_cutoffs=None):
    """Yield day, batch provenance, and city-hour values in cutoff-safe vintage order."""
    receipts = None
    if day_cutoffs is not None:
        root = path.parent.parent
        receipts = _receipts(root / "acquisitions", receipt_identity(root))
    if (forecast and days is not None and receipts is not None and measurements is temperature_measurements
            and not include_product_details):
        points = _forecast_temperature_points(path, days, city_weights, receipts)
    else:
        points = _weather_points(path, days, city_weights, forecast, receipts)

    # Each day, source and issue/acquisition identifies one independent profile.
    batches = defaultdict(dict)
    for day, batch_key, available, basis, city, hour, data, pair in points:
        if arrivals is not None:
            arrivals[day].add(available)
        if available > cutoff or (day_cutoffs is not None and available > day_cutoffs[day]):
            continue
        batches_for_day = batches[day]
        if batch_key not in batches_for_day:
            details = {}
            if include_product_details:
                basis = data.get("availability_basis") or basis
                proxy = (data.get("issued_at_semantics") or "").startswith("retrieval_time_proxy")
                details = {"interval_hours": data.get("interval_hours", 1),
                           "issue_basis": ("retrieval" if proxy else "initialization") if forecast else None}
            batches_for_day[batch_key] = {"available": available, "basis": basis, "cells": {}, "details": details}
        batch = batches_for_day[batch_key]
        batch["available"] = max(available, batch["available"])
        key = (city, hour)
        if pair is None:
            pair = measurements(data)
        if key in batch["cells"] and batch["cells"][key] != pair:
            pair = merge_conflicts(batch["cells"][key], pair) if merge_conflicts else None
        batch["cells"][key] = pair

    for day, alternatives in batches.items():
        # Forecasts prefer the most recent issue, then the latest completed arrival.
        # Historical products prefer the latest complete acquisition known at cutoff.
        ordered = sorted(alternatives.items(), key=lambda pair: (
            pair[0][2] or pair[1]["available"], pair[1]["available"], pair[0][0], pair[0][1], pair[0][3],
        ), reverse=True)
        for (model, version, issue, acquired), batch in ordered:
            cells = batch["cells"]
            source_info = {
                "date": day.isoformat(), "model": model, "source_version": version,
                "issued_at": issue.isoformat() if issue else None,
                "acquired_at": acquired.isoformat() if not forecast else None,
                "available_at": batch["available"].isoformat(), "availability_basis": batch["basis"], **batch["details"],
            }
            yield day, source_info, cells


# Workbench key, archive variable, declared source unit.
FIELDS = (
    ("temperature_c", "temperature_2m", "°C"),
    ("apparent_temperature_c", "apparent_temperature", "°C"),
    ("relative_humidity_pct", "relative_humidity_2m", "%"),
    ("shortwave_radiation_w_m2", "shortwave_radiation", "W/m²"),
    ("precipitation_mm", "precipitation", "mm"),
)
UNITS = {field: unit for field, _, unit in FIELDS}
MONITOR_FIELDS = (*FIELDS, ("wind_speed_10m_ms", "wind_speed_10m", "m/s"), ("cloud_cover_pct", "cloud_cover", "%"))


def measurements(data, fields=FIELDS):
    units = data.get("units") or {}
    values = []
    for field, key, unit in fields:
        value = number(data.get(key)) if units.get(key) == unit else None
        if value is not None:
            if field in {"relative_humidity_pct", "cloud_cover_pct"} and not 0 <= value <= 100 or field in {"shortwave_radiation_w_m2", "precipitation_mm", "wind_speed_10m_ms"} and value < 0:
                value = None
        values.append(value)
    return tuple(values)


_TEMPERATURE_FIELD = next(field for field in FIELDS if field[0] == "temperature_c")


def temperature_measurements(data):
    return measurements(data, (_TEMPERATURE_FIELD,))


def merge_measurements(first, second):
    # Conflicting duplicates invalidate just the affected measurement.
    return tuple(a if a == b else None for a, b in zip(first, second, strict=True))


def missing_day(day, reason, fields=FIELDS):
    return {"date": day.isoformat(), "status": "missing", "reason": reason,
            "field_hours": {field: 0 for field, _, _ in fields}, "hours": []}


def weighted_profile(info, cells, weights, fields=FIELDS):
    hours = []
    field_hours = {field: 0 for field, _, _ in fields}
    denominator = sum(weights.values())
    absent = (None,) * len(fields)
    for hour in range(24):
        values = [cells.get((city, hour), absent) for city in weights]
        row = {"hour": hour}
        for field, readings in zip(field_hours, zip(*values, strict=True), strict=True):
            if None in readings:
                row[field] = None
            else:
                total = sum(v * w for v, w in zip(readings, weights.values(), strict=True))
                row[field] = format(total / denominator, "f")
                field_hours[field] += 1
        hours.append(row)
    if min(field_hours.values()) == 24:
        status, reason = "available", None
    elif max(field_hours.values()) > 0:
        status, reason = "partial", "部分小时或指标缺少同一批次、单位一致的全部加权城市读数"
    else:
        status, reason = "missing", "批次内各指标均缺少完整的加权城市读数"
    return {**info, "status": status, "reason": reason, "field_hours": field_hours,
            "hours": hours if status != "missing" else []}


def coverage_rank(profile):
    """Prefer at least one complete daily metric, then any usable readings, then an empty profile."""
    return 2 if 24 in profile["field_hours"].values() else int(bool(profile["hours"]))


@lru_cache(maxsize=16)
def _profile_windows(path, identity, key, receipt_identity):
    return Lock(), OrderedDict()


def daily_profiles(path, days, cutoff, key, calculate, *, day_cutoffs=None):
    """Reuse only days with the same visible rows. Treat the cached values as read-only."""
    receipts = receipt_identity(path.parent.parent) if day_cutoffs is not None else False
    lock, cache = _profile_windows(path, file_identity(path), key, receipts)
    result, missing = {}, {}
    with lock:
        for day in days:
            limit = min(cutoff, day_cutoffs[day]) if day_cutoffs is not None else cutoff
            for start, end, value in cache.get(day, ()):
                if (start is None or start <= limit) and (end is None or limit < end):
                    cache.move_to_end(day)
                    result[day] = value
                    break
            else:
                missing[day] = limit
        if missing:
            # Include partial batches and conflicting duplicates in the boundaries.
            # A single new cell can change which vintage is complete.
            arrivals = defaultdict(set)
            computed = calculate(set(missing), arrivals)
            for day, limit in missing.items():
                times = arrivals[day]
                start = max((t for t in times if t <= limit), default=None)
                end = min((t for t in times if t > limit), default=None)
                result[day] = computed.get(day)
                cache.setdefault(day, deque(maxlen=3)).append((start, end, result[day]))
                cache.move_to_end(day)
                if len(cache) > 128:
                    cache.popitem(last=False)
    return result


def _profiles(path, days, cutoff, city_weights, forecast, arrivals):
    weights = dict(city_weights)
    profiles = {}
    with localcontext(Context(prec=34)):
        for day, info, cells in weather_batches(path, days, cutoff, weights, forecast=forecast,
                                               measurements=measurements, merge_conflicts=merge_measurements,
                                               arrivals=arrivals):
            previous = profiles.get(day)
            if previous and coverage_rank(previous) == 2:
                continue
            profile = weighted_profile(info, cells, weights)
            if previous is None or coverage_rank(profile) > coverage_rank(previous):
                profiles[day] = profile
    return profiles


def file_identity(path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size


def receipt_identity(root):
    """A batch directory can appear before its receipt. Invalidate again on commit or rollback."""
    from .weather_publish import PENDING  # The publisher imports archive fields via open_meteo.

    return file_identity(root / "acquisitions"), file_identity(root / PENDING)


def _read_profiles(archive_dir, days, cutoff, active, *, forecast):
    days = tuple(days)
    if not days:
        return []
    path = archive_dir / ("weather_forecasts.csv.gz" if forecast else "weather_observations.csv.gz")
    if file_identity(path) is None:
        return [missing_day(day, f"留存天气档案缺少 {path.name}") for day in days]
    profiles = daily_profiles(path, days, cutoff, ("weighted", active, forecast),
                              lambda missing, arrivals: _profiles(path, missing, cutoff, active, forecast, arrivals))
    return [deepcopy(profiles[day]) if profiles[day] else missing_day(day, "资料截止时没有可核验的天气批次")
            for day in days]


def read_profile(archive_dir, day, cutoff, active, *, forecast):
    return _read_profiles(archive_dir, [day], cutoff, active, forecast=forecast)[0]


def compare_days(delivery_date, reference_dates, cutoff, weights, archive_dir, city_ids, coverage_error,
                 *, allow_late_weights=False):
    active = tuple(sorted(active_cities(weights, cutoff, city_ids, coverage_error,
                                        allow_late_weights=allow_late_weights).items()))

    target = read_profile(archive_dir, delivery_date, cutoff, active, forecast=True) if delivery_date is not None else None
    return target, _read_profiles(archive_dir, reference_dates, cutoff, active, forecast=False)
