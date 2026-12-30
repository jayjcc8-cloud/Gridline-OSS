"""Retrain the hourly and thermal fits on a local portfolio without enabling a scheduled model."""

from datetime import datetime
import hashlib
import json
import pickle
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from threadpoolctl import threadpool_limits

from .. import local_db, sample_processing
from ..markets import LOCAL, NoReceipt, SettlementRevisionNotFound, market_store, read_snapshot
from ..markets.history import curve_issue
from ..markets.registry import require_enabled, weather_directory
from ..portfolio import rosters
from ..runtime import ROOT, check_write_paths
from ..versions import fingerprint
from . import gd_thermal as kernel, preprocessing, similar_factor_weather as weather
from .guangdong_outlook import LAGS, MARKET
from .settlement_clock import received_source

CITIES = ("GD_440100", "GD_441900", "GD_440300")


class TrainingError(ValueError):
    pass


def _weather(days, cutoff):
    path = weather_directory(MARKET) / "weather_observations.csv.gz"
    if not path.is_file():
        raise TrainingError("请先放入三市气象观测档案 weather/database/weather_observations.csv.gz。")
    data, sources = {}, {}
    for day, receipt, cells in weather.batches(path, set(days), cutoff, set(CITIES), forecast=False):
        if day in data or datetime.fromisoformat(receipt["available_at"]) > cutoff:
            continue
        cities = {city: weather.city_rows(cells, city) for city in CITIES}
        if not all(cities.values()):
            continue
        fields = weather.aggregate(cities, {city: 1 / len(CITIES) for city in CITIES})
        keys = ("temperature", "humidity", "solar", "rain")
        if not all(key in fields for key in keys):
            continue
        data[day] = np.column_stack([fields[key] for key in keys])
        sources[str(day)] = receipt
    missing = [day for day in days if day not in data or not np.isfinite(data[day]).all()]
    if missing:
        raise TrainingError(f"三市逐时气象有 {len(missing)} 天不完整，首日为 {missing[0]}。")
    return np.stack([data[day] for day in days]), fingerprint(sources)


def _bank(conn, portfolio, start, end, cutoff):
    source = received_source(MARKET, conn, cutoff)
    if source["unit"] != "MWh" or str(source["date_to"]) < str(end):
        raise TrainingError("结算实绩未覆盖截止日或单位未确认为 MWh。")
    revision = source["revision"]
    days = kernel.dates(start, end)
    membership = {d: set(r["members"]) if r else set()
                  for d, r in rosters.roster_days(conn, MARKET, portfolio, start, end, cutoff)}
    ids = sorted(set().union(*membership.values()))
    if not all(membership.values()) or len(ids) < kernel.MIN_COHORT:
        raise TrainingError("请确认历史名单覆盖整个区间，且业务盘至少有 100 户。")
    pos = {code: i for i, code in enumerate(ids)}
    loads = np.full((len(days), len(ids), 24), np.nan)
    for first in days[::21]:
        last = min(first + 20 * kernel.DAY, end)
        rows = market_store(MARKET)._user_days(conn, last, revision, start_date=first, user_codes=ids)
        edits = sample_processing.changes(conn, MARKET, revision, first, last, cutoff, ids)
        for row in sample_processing.overlay(rows, edits):
            day, code = row["reading_date"], row["user_code"]
            if code not in membership[day] or curve_issue(row, 24):
                continue
            if preprocessing.export_error(MARKET, day, row["amounts"]):
                continue
            loads[(day - start).days, pos[code]] = row["amounts"]
    if not np.isfinite(loads).all(2).any(1).all():
        raise TrainingError("区间内存在整日缺失的逐户实绩，请补齐资料或缩小区间。")
    met, evidence = _weather(days, cutoff)
    bank = dict(ids=np.array(ids), loads=loads, weather=met)
    return bank, dict(revision=revision, weather=evidence, inputs=kernel.digest(**bank))


def fit(bank, end):
    # Same paired-hour and population estimators as the sealed training recipe.
    # No fixed settlement revision or user-specific metering plan is portable.
    fits = {}
    with threadpool_limits(limits=1):
        for lag in LAGS:
            rows = []

            def collect(stop, gap, z, y):
                rows.append((z.day, z.design, y, kernel.exposure(z)))

            try:
                inputs = kernel.fit_rows(bank, end, lag, collect)
                model = kernel.Estimate(*inputs, end, lag)
                fits[lag] = kernel.Fit(model, rows)
            except ValueError as exc:
                raise TrainingError(f"间隔 {lag} 天的可调户或有效训练日不足，请增加历史样本。") from exc
        try:
            paired = kernel.Difference(bank["loads"], bank["weather"], end)
        except ValueError as exc:
            raise TrainingError("缺少有效同户配对，请检查实绩和名单重叠情况。") from exc
    return paired, fits


def save(folder, trained, evidence):
    paired, fits = trained
    raw = pickle.dumps(trained, protocol=5)
    meta = dict(evidence, method="gd_hour_blend_local_v1", pairs=paired.record["pairs"],
                hourly=paired.record, thermal={str(k): v.proof for k, v in fits.items()},
                sha256=hashlib.sha256(raw).hexdigest())
    identifier = fingerprint(meta)
    if folder.resolve() != folder:
        raise TrainingError("模型目录不能指向其他位置。")
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / identifier
    with TemporaryDirectory(dir=folder) as tmp:
        stage = Path(tmp) / "fit"
        stage.mkdir()
        (stage / "trained.bin").write_bytes(raw)
        (stage / "training.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        stage.rename(target)
    return dict(id=identifier, pairs=meta["pairs"])


def train_local(portfolio, start, end):
    require_enabled(MARKET)
    check_write_paths(ROOT)
    cutoff = datetime.now(LOCAL)
    if not portfolio or end >= cutoff.date() or not 90 <= (end - start).days + 1 <= 730:
        raise TrainingError("请选择业务盘和 90 至 730 天历史区间，最晚到昨天。")
    try:
        with read_snapshot(local_db.local_connection(), MARKET) as conn:
            bank, evidence = _bank(conn, portfolio, start, end, cutoff)
    except (NoReceipt, SettlementRevisionNotFound) as exc:
        raise TrainingError("请先从看板导入本机结算档案。") from exc
    evidence.update(market=MARKET, portfolio=portfolio, start=str(start), end=str(end), cutoff=cutoff.isoformat())
    return save(ROOT / ".local/models", fit(bank, end), evidence)
