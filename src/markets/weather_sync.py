"""Acquire only complete weather batches, independently of local archive publication."""

import csv
from datetime import UTC, datetime, time, timedelta
import gzip
from hashlib import sha256
import json

import psycopg
from psycopg.types.json import Jsonb

from . import LOCAL, open_meteo as weather
from .weather_archive import measurements


def _missing_days(rows, expected_days, cities):
    """Require complete reference variables for the daily workflow, preserving partial extended horizons."""
    covered = {}
    for row in rows:
        values = json.loads(row["variables_and_units"])
        if None in measurements(values):
            continue
        valid = datetime.fromisoformat(row["valid_time"]).astimezone(LOCAL)
        covered.setdefault(valid.date(), set()).add((row["location_id"], valid.hour))
    return sorted(day for day in expected_days if len(covered.get(day, ())) != 24 * len(cities))


def _fetch(url, model, cities, origin, issued=None):
    payload = weather.request(url)
    acquired = datetime.now(UTC)
    version = issued.isoformat() if issued else acquired.strftime("%Y%m%dT%H%M%S%fZ")
    rows = weather.rows(payload, source_version=f"open-meteo-{model}-{version}", model=model,
                        source_url=url, issued=issued, available_of=lambda _: acquired, cities=cities, origin=origin)
    return acquired, list(rows)


def cities_from(path):
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        return [{**r, "latitude": float(r["latitude"]), "longitude": float(r["longitude"])}
                for r in csv.DictReader(stream)]


def _forecast(now, yesterday, cities, state, origin):
    """Try the newest plausible run first, keeping the previous complete one on publication delays."""
    model = "gfs_global"
    previous = datetime.fromisoformat(state["forecasts"]) if state.get("forecasts") else None
    earliest = datetime.combine(yesterday, time.min, LOCAL)
    ready = now - weather.RUN_LATENCY[model]
    run = ready.replace(hour=ready.hour // 6 * 6, minute=0, second=0, microsecond=0)
    expected = [yesterday + timedelta(days=i) for i in range(2, 7)]
    failures = []
    while run >= earliest and (previous is None or run > previous):
        params = {"models": model, "run": run.strftime("%Y-%m-%dT%H:%M"), "forecast_days": weather.FORECAST_DAYS[model]}
        url = weather.batch_url("https://single-runs-api.open-meteo.com/v1/forecast", None, None, params, cities=cities)
        try:
            acquired, rows = _fetch(url, model, cities, origin, run)
        except weather.ModelRunUnavailable:
            failures.append(f"{run.isoformat()} 未发布")
        else:
            missing = _missing_days(rows, expected, cities)
            if not missing:
                state["forecasts"] = run.isoformat()
                return acquired, rows
            failures.append(f"{run.isoformat()} 缺少 {missing}")
        run -= timedelta(hours=6)
    if failures and (previous is None or previous < earliest):
        raise ValueError(f"forecasts 没有可用的完整起报：{'；'.join(failures)}")
    return None


def acquire(product, cities, state, *, origin="本地"):
    now = datetime.now(UTC)
    yesterday = now.astimezone(LOCAL).date() - timedelta(days=1)
    if product == "forecasts":
        return _forecast(now, yesterday, cities, state, origin)
    if product != "observations":
        raise ValueError("未知气象产品")
    fields = sorted(weather.UNITS)
    if state.get(product) == yesterday.isoformat() and state.get("observation_request_fields") == fields:
        return None
    first = yesterday - timedelta(days=6)
    if state.get(product):
        first = min(first, datetime.fromisoformat(state[product]).date() + timedelta(days=1))
    url = weather.batch_url("https://archive-api.open-meteo.com/v1/archive", str(first), str(yesterday),
                            {"models": "ecmwf_ifs"}, cities=cities)
    acquired, rows = _fetch(url, "ECMWF IFS", cities, origin)
    expected = (first + timedelta(days=i) for i in range((yesterday - first).days + 1))
    missing = _missing_days(rows, expected, cities)
    if missing:
        raise ValueError(f"observations 缺少完整城市小时：{missing}")
    state.update(observations=yesterday.isoformat(), observation_request_fields=fields)
    return acquired, rows


def _locations(cities):
    locations = [(c["location_id"], c["latitude"], c["longitude"]) for c in cities]
    return sha256(json.dumps(locations, sort_keys=True).encode()).hexdigest()


def collect(dsn, market, product, cities, initial):
    """Called by the single server timer. Never hold a database transaction during HTTP."""
    digest = _locations(cities)
    with psycopg.connect(dsn) as conn:
        latest = conn.execute("""
            SELECT location_sha256, state FROM upstream_data.weather_batches
            WHERE market=%s AND product=%s ORDER BY id DESC LIMIT 1
        """, (market, product)).fetchone()
    if latest and latest[0] != digest:
        raise ValueError("气象站点已变化，请核对采集范围")
    state = dict(latest[1] if latest else initial)
    batch = acquire(product, cities, state, origin="服务器")
    if batch is None:
        return "unchanged"
    acquired, rows = batch
    payload = gzip.compress(json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode(), compresslevel=3)
    with psycopg.connect(dsn) as conn:
        created = conn.execute("""
            INSERT INTO upstream_data.weather_batches
              (market, product, source_version, acquired_at, location_sha256, state, row_count, rows_gzip)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (market, product, source_version) DO NOTHING RETURNING id
        """, (market, product, rows[0]["source_version"], acquired, digest, Jsonb(state), len(rows), payload)).fetchone()
    return "created" if created else "unchanged"


def receive(dsn, market, product, cities, state, *, receipts=None):
    """Publish at most four batches. IDs need not commit in allocation order."""
    cursor = product + "_batch_id"
    # Older high-water marks cannot prove there are no gaps. Replay once on upgrade.
    # The archive writer keeps the first receipt for already published rows.
    published = product + "_published_ids"
    seen = state.get(published, [])
    with psycopg.connect(dsn) as conn:
        batches = conn.execute("""
            SELECT id, location_sha256, state, acquired_at, row_count, rows_gzip, source_version
            FROM upstream_data.weather_batches WHERE market=%s AND product=%s AND id <> ALL(%s::bigint[])
            ORDER BY id LIMIT 4
        """, (market, product, seen)).fetchall()
    if not batches:
        return None
    rows = []
    for batch_id, digest, saved, acquired, count, payload, version in batches:
        if digest != _locations(cities):
            raise ValueError("服务器与本机气象站点不一致")
        chunk = json.loads(gzip.decompress(payload))
        if len(chunk) != count or not chunk or any(r["source_version"] != version for r in chunk):
            raise ValueError("气象批次行数或版本异常")
        if receipts is not None:
            receipts.append(dict(id=batch_id, source_version=version, acquired_at=acquired.isoformat()))
        rows.extend(chunk)
        if product not in state or saved[product] >= state[product]:
            state[product] = saved[product]
            if product == "observations":
                state["observation_request_fields"] = saved["observation_request_fields"]
    # A cloud fetch is not evidence of local availability after an outage.
    received = datetime.now(UTC).isoformat()
    for row in rows:
        if "ingested_at" in row:
            row["ingested_at"] = received
    state[published] = sorted([*seen, *(b[0] for b in batches)])
    state[cursor] = max(state.get(cursor, 0), state[published][-1])
    return acquired, rows
