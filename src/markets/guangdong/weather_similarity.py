"""Cutoff-safe Guangdong provincial hourly weather profiles and shared reference days."""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Context, Decimal, localcontext
from pathlib import Path

from ...local_db import ROOT
from ...versions import fingerprint
from .. import LOCAL
from ..weather_archive import active_cities, number, weather_batches
from .weather_weights import CITY_NAMES


ARCHIVE_DIR = ROOT / "private-data/guangdong/weather/database"
CITY_IDS = frozenset(CITY_NAMES)
CITY_COVERAGE_ERROR = "省级天气权重须逐一登记广东 21 个地市"

_DISTANCE_METHOD = {
    "version": "gd_hourly_temperature_trend_rain_v1",
    "temperature_scale_c": "1", "temperature_change_scale_c": "1", "rain_share_scale": "1",
    "description": "同小时气温平均绝对差/1°C + 同时段升降温平均绝对差/1°C + 同小时降水城市加权占比平均绝对差。"
                   "权重占比按 0 到 1 计。最低距离的日期共同入选。",
}


def _measurements(data):
    units = data.get("units") or {}
    if units.get("temperature_2m") != "°C" or units.get("precipitation") != "mm":
        return None
    degrees = number(data.get("temperature_2m"))
    rain = number(data.get("precipitation"))
    if degrees is None or rain is None or rain < 0:
        return None
    return degrees, rain


def _profiles(path, days, cutoff, city_weights, *, forecast, require_receipts):
    if not days:
        return {}, {}
    if not path.is_file():
        return {}, {d: {"reason": f"留存天气档案缺少 {path.name}"} for d in days}
    profiles = {}
    gaps = {}
    for day, source_info, cells in weather_batches(
        path, days, cutoff, city_weights, forecast=forecast, measurements=_measurements,
        day_cutoffs=dict.fromkeys(days, cutoff) if require_receipts else None,
    ):
        if day in profiles:
            continue
        if len(cells) != len(city_weights) * 24 or None in cells.values():
            if day not in gaps:
                missing = {city: [hour for hour in range(24) if cells.get((city, hour)) is None]
                           for city in sorted(city_weights)}
                gaps[day] = {
                    **source_info, "reason": "最新可见批次存在缺失、冲突或单位不符的气温/降水",
                    "expected_city_hours": len(city_weights) * 24,
                    "valid_city_hours": sum(pair is not None for pair in cells.values()),
                    "missing_city_hours": {city: hours for city, hours in missing.items() if hours},
                }
            continue
        profiles[day] = {**source_info, "hours": _weighted_hours(cells, city_weights)}

    for day in days - profiles.keys() - gaps.keys():
        gaps[day] = {"reason": "截止时没有可核验的天气批次"}
    return profiles, gaps


def _weighted_hours(cells, weights):
    denominator = sum(weights.values())
    hours = []
    for hour in range(24):
        t_sum = rain_sum = wet_sum = Decimal(0)
        for city, weight in sorted(weights.items()):
            degree, rain = cells[city, hour]
            t_sum += degree * weight
            rain_sum += rain * weight
            if rain > 0:
                wet_sum += weight
        hours.append({
            "hour": hour, "temperature_c": format(t_sum / denominator, "f"),
            "precipitation_mm": format(rain_sum / denominator, "f"),
            "wet_weight_share": format(wet_sum / denominator, "f"),
        })
    return hours


def _distance(target, history):
    # All inputs are from the same clock hour; no shift may realign an afternoon rain event to morning.
    differences = []
    previous = Decimal(0)
    for hour, (a, b) in enumerate(zip(target, history, strict=True)):
        level_diff = Decimal(a["temperature_c"]) - Decimal(b["temperature_c"])
        rain_diff = abs(Decimal(a["wet_weight_share"]) - Decimal(b["wet_weight_share"]))
        trend_diff = abs(level_diff - previous) if hour else Decimal(0)
        contribution = abs(level_diff) / 24 + trend_diff / 23 + rain_diff / 24
        differences.append((hour, abs(level_diff), trend_diff, rain_diff, contribution))
        previous = level_diff
    temperature = sum(d[1] for d in differences) / 24
    trend = sum(d[2] for d in differences) / 23
    rain = sum(d[3] for d in differences) / 24
    largest = sorted(differences, key=lambda d: -d[4])[:3]
    return {"distance": format(temperature + trend + rain, "f"),
            "temperature_level_distance": format(temperature, "f"),
            "temperature_change_distance": format(trend, "f"), "rain_distance": format(rain, "f"),
            "largest_hour_differences": [
                {"hour": h, "temperature_diff_c": format(t, "f"), "temperature_change_diff_c": format(dt, "f"),
                 "wet_weight_share_diff": format(w, "f")} for h, t, dt, w, contribution in largest if contribution
            ]}


def select_reference_days(*, delivery_date: date, cutoff: datetime, candidate_dates: list[date],
                          weights: dict, archive_dir: Path | None = None) -> dict:
    """Choose one provincial list from the supplied calendar- and settlement-eligible days."""
    if cutoff.utcoffset() is None or cutoff > datetime.combine(delivery_date, time.min, LOCAL):
        raise ValueError("日前天气截止须带时区且不晚于交付日开始")
    days = set(candidate_dates)
    if any(day >= delivery_date or datetime.combine(day + timedelta(days=1), time.min, LOCAL) > cutoff for day in days):
        raise ValueError("气象参考日须在预测截止时已完整结束")
    city_weights = active_cities(weights, cutoff, CITY_IDS, CITY_COVERAGE_ERROR)
    archive = archive_dir if archive_dir is not None else ARCHIVE_DIR
    # Adoptable selections require local receipt. Public-weight trials retain their historical clock.
    require_receipts = weights.get("basis") == "portfolio_actuals"
    with localcontext(Context(prec=34)):
        targets, target_gaps = _profiles(archive / "weather_forecasts.csv.gz", {delivery_date}, cutoff,
                                         city_weights, forecast=True, require_receipts=require_receipts)
        target = targets.get(delivery_date)
        references, reference_gaps = _profiles(archive / "weather_observations.csv.gz", days, cutoff, city_weights,
                                               forecast=False, require_receipts=require_receipts) if target else ({}, {})
        ranked = []
        excluded = []
        for day in sorted(days):
            if not target:
                excluded.append({"date": day.isoformat(), "reason": "目标日缺少天气预报，未作比较"})
            elif day not in references:
                excluded.append({"date": day.isoformat(), **reference_gaps[day]})
            else:
                profile = references[day]
                ranked.append({**{k: v for k, v in profile.items() if k != "hours"},
                               **_distance(target["hours"], profile["hours"])})
        ranked.sort(key=lambda r: (Decimal(r["distance"]), -date.fromisoformat(r["date"]).toordinal()))
        selected = []
        for row in ranked:
            row["selected"] = Decimal(row["distance"]) == Decimal(ranked[0]["distance"])
            if row["selected"]:
                selected.append(row["date"])
                row["hours"] = references[date.fromisoformat(row["date"])]["hours"]
    if target is None:
        status, reason = "missing_target_weather", "截止时没有覆盖各加权城市 24 段气温和降水的完整目标日预报批次"
    elif not days:
        status, reason = "missing_reference_weather", "结算可用范围内没有能参与气象比较的同类历史日"
    elif not selected:
        status, reason = "missing_reference_weather", "无同类合格参考日具备截止时可用的完整历史天气"
    else:
        status, reason = "ready", None
    result = {
        "status": status, "reason": reason, "selected_dates": selected, "target": target, "ranked_days": ranked,
        "target_gap": target_gaps.get(delivery_date) if target is None else None,
        "excluded_days": excluded, "weights": weights, "distance_method": dict(_DISTANCE_METHOD),
        "delivery_date": delivery_date.isoformat(), "cutoff": cutoff.astimezone(timezone.utc).isoformat(),
    }
    result["weather_version"] = "GW_" + fingerprint(result)
    return result
