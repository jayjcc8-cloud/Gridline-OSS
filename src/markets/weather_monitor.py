"""Browse the retained city products by valid date and by individual forecast vintage."""

from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, time, timezone
from decimal import Decimal
from functools import lru_cache, partial
from hashlib import sha256
import json

from . import LOCAL
from .weather_archive import (MONITOR_FIELDS, coverage_rank, file_identity, measurements, merge_measurements,
                              missing_day, timestamp, weather_batches, weighted_profile)


@dataclass
class _ForecastRun:
    available: datetime
    summary: dict
    profiles: dict = field(default_factory=dict)


@lru_cache(maxsize=8)
def _city_product(path, identity, city, forecast):
    """Index one archive generation. Date, metric and vintage navigation reuse its decoded hours."""
    by_date, runs = defaultdict(list), {}
    if identity is None:
        return by_date, runs
    weights = {city: Decimal(1)}
    batches = weather_batches(path, None, datetime.max.replace(tzinfo=timezone.utc), weights, forecast=forecast,
                              measurements=partial(measurements, fields=MONITOR_FIELDS), merge_conflicts=merge_measurements,
                              include_product_details=True)
    for day, info, cells in batches:
        profile = weighted_profile(info, cells, weights, MONITOR_FIELDS)
        if not profile["hours"]:
            continue
        available = timestamp(info["available_at"])
        by_date[day].append((available, profile))
        if forecast:
            key = tuple(info[field] for field in ("model", "source_version", "issued_at", "available_at"))
            if key not in runs:
                identifier = sha256(json.dumps(key).encode()).hexdigest()
                summary = {field: info[field] for field in ("model", "source_version", "issued_at", "available_at",
                                                           "interval_hours", "issue_basis", "availability_basis")}
                runs[key] = _ForecastRun(available, {"id": identifier, **summary})
            runs[key].profiles[day] = profile
    ordered = {}
    for run in sorted(runs.values(), key=lambda r: (
        timestamp(r.summary["issued_at"]), r.available, r.summary["model"], r.summary["source_version"]
    ), reverse=True):
        days = sorted(run.profiles)
        run.summary.update(start=days[0], end=days[-1], day_count=len(days))
        ordered[run.summary["id"]] = run
    return by_date, ordered


def _best_day(index, day, cutoff):
    # The archive orders vintages newest first. Prefer a full-day series when one exists.
    eligible = (profile for arrived, profile in index.get(day, ()) if arrived <= cutoff)
    return max(eligible, key=coverage_rank, default=None)


def _range(profile, field):
    if not profile["field_hours"][field]:
        return None
    values = [hour[field] for hour in profile["hours"] if hour[field] is not None]
    return min(values, key=Decimal), max(values, key=Decimal)


def _daily_range(profile):
    ranges = {field: _range(profile, field) for field, count in profile["field_hours"].items() if count}
    return {"date": profile["date"], "field_hours": profile["field_hours"], "ranges": ranges}


def _day_ahead(predictions, day, now):
    return _best_day(predictions, day, min(datetime.combine(day, time.min, LOCAL), now))


def _product(directory, city, forecast):
    path = directory / ("weather_forecasts.csv.gz" if forecast else "weather_observations.csv.gz")
    return _city_product(path, file_identity(path), city, forecast)


def _select_run(runs, run):
    if run is not None and run not in runs:
        raise ValueError("所选城市没有该可用预报批次")
    return run or next(iter(runs), None)


def browse(directory, city, mode, day, run, now, *, metric=None, calendar_source="observation"):
    history, _ = _product(directory, city, False)
    predictions, archive = _product(directory, city, True)
    runs = {key: r for key, r in archive.items() if r.available <= now}
    selected = None
    forecast_days = []
    calendar = {}
    today = now.astimezone(LOCAL).date()
    if mode == "forecast":
        selected = _select_run(runs, run)
        profiles = runs[selected].profiles if selected else {}
        dates = sorted(profiles)
        forecast_days = [_daily_range(profiles[d]) for d in dates]
        if day is None:
            day = next((d for d in dates if d >= today), dates[-1] if dates else today)
        prediction = profiles.get(day)
    else:
        observed_days = {d: profile for d in history if (profile := _best_day(history, d, now)) is not None}
        dates = sorted(observed_days)
        day = day or (dates[-1] if dates else today)
        prediction = _day_ahead(predictions, day, now)
        if metric:
            if calendar_source == "forecast":
                day_ahead = {d: profile for d in predictions if d <= today
                             if (profile := _day_ahead(predictions, d, now)) is not None}
                dates = sorted(observed_days.keys() | day_ahead.keys())
                calendar_profiles = day_ahead
            else:
                calendar_profiles = observed_days
            calendar["history_metric_days"] = {}
            for d in dates:
                profile = calendar_profiles.get(d)
                calendar["history_metric_days"][d] = {
                    "hours": profile["field_hours"][metric] if profile else 0,
                    "range": _range(profile, metric) if profile else None,
                }
    observed = _best_day(history, day, now)
    return deepcopy({
        "date": day, "dates": dates, "weather_mode": mode, "selected_run": selected, "forecast_days": forecast_days, **calendar,
        "runs": [r.summary for r in runs.values()],
        "observation": observed or missing_day(day, "当天暂无可核验的历史格点数据", MONITOR_FIELDS),
        "forecast": prediction or missing_day(day, "所选批次未覆盖该日" if selected else "暂无截止时可用的预报", MONITOR_FIELDS),
    })


# Operational grid-point screens. The reference documents describe thresholds, not warning issuance.
_HKO = "https://www.hko.gov.hk/sc/wxinfo/pastwx/2023/ywx2023.htm"
SCREENS = (
    ("heat", "高温", "temperature_c", "≥", "35", "°C", "香港天文台 · 极端酷热日", _HKO),
    ("cold", "低温", "temperature_c", "≤", "12", "°C", "香港天文台 · 寒冷日", _HKO),
    ("rain", "强降水", "precipitation_mm", "≥", "20", "mm", "中国天气网 · 一小时强降水",
     "https://m.weather.com.cn/news/2023/07/3640835.shtml"),
    ("wind", "强风", "wind_speed_10m_ms", "≥", "10.8", "m/s", "中国气象局 · 风力等级",
     "https://www.cma.gov.cn/zfxxgk/gknr/flfgbz/bz/202209/P020220921551843068981.pdf"),
)


def _screen_days(directory, city, mode, run, source, start, end, now):
    forecast = mode == "forecast" or source == "forecast"
    index, archive = _product(directory, city, forecast)
    if mode == "forecast":
        runs = {key: r for key, r in archive.items() if r.available <= now}
        selected = _select_run(runs, run)
        profiles = runs[selected].profiles if selected else {}
        return selected, [profiles[d] for d in sorted(profiles, reverse=True) if start <= d <= end]
    today = now.astimezone(LOCAL).date()
    profiles = []
    for d in sorted(index, reverse=True):
        if start <= d <= min(end, today):
            profile = _day_ahead(index, d, now) if forecast else _best_day(index, d, now)
            if profile:
                profiles.append(profile)
    return None, profiles


def extremes(directory, city, mode, run, source, start, end, now):
    """Screen native grid records. A missing hour never extends a hit or counts as a tested hour."""
    selected, profiles = _screen_days(directory, city, mode, run, source, start, end, now)
    hours = ((end - start).days + 1) * 24
    rules, events = [], []
    for code, label, metric, op, threshold, unit, ref, link in SCREENS:
        limit = Decimal(threshold)
        checked = hits = incompatible = 0
        extreme = extreme_value = None
        for profile in profiles:
            if code == "rain" and profile["interval_hours"] != 1:
                incompatible += profile["field_hours"][metric]
                continue
            event = None
            for point in profile["hours"]:
                hour, raw = point["hour"], point[metric]
                if raw is None:
                    continue
                checked += 1
                value = Decimal(raw)
                if extreme_value is None or (value < extreme_value if op == "≤" else value > extreme_value):
                    extreme_value = value
                    extreme = {"date": profile["date"], "hour": hour, "value": raw,
                               "source_version": profile["source_version"], "model": profile["model"]}
                if (value > limit if op == "≤" else value < limit):
                    continue
                hits += 1
                # Sparse products describe individual timestamps, never a continuous six-hour event.
                if event is None or hour != event["end_hour"] + 1:
                    event = {"kind": code, "date": profile["date"], "start_hour": hour, "end_hour": hour,
                             "peak_hour": hour, "peak": raw, "model": profile["model"],
                             "source_version": profile["source_version"], "available_at": profile["available_at"],
                             "availability_basis": profile["availability_basis"],
                             "issued_at": profile["issued_at"], "issue_basis": profile["issue_basis"],
                             "interval_hours": profile["interval_hours"]}
                    events.append(event)
                else:
                    event["end_hour"] = hour
                    peak = Decimal(event["peak"])
                    if (value < peak if op == "≤" else value > peak):
                        event.update(peak=raw, peak_hour=hour)
        rules.append({"kind": code, "label": label, "metric": metric, "operator": op, "threshold": threshold,
                      "unit": unit, "reference": ref, "url": link, "assessed": checked, "hits": hits,
                      "missing": hours - checked - incompatible, "incompatible": incompatible, "extreme": extreme})
    events.sort(key=lambda event: (event["date"], event["start_hour"]), reverse=True)
    return {"start": start, "end": end, "hours": hours, "selected_run": selected, "rules": rules, "events": events}
