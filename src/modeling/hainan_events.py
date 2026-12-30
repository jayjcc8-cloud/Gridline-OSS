"""Pre-delivery review of the Hainan primary forecast. No labels, edits or alternative curves."""

from collections import Counter
from datetime import datetime, time
import logging
from math import fsum, isfinite
from statistics import mean

from ..forecast.recent_load import recent_zero_dates
from ..markets import LOCAL, weather_archive, weather_monitor
from ..markets.day_types import known_day_type
from ..markets.hainan.weather_locations import CITY_NAMES
from ..markets.registry import weather_directory
from . import hainan_layered as layered, hainan_run_hours, hainan_watch, pattern_inputs, similar_profile
from . import similar_factor_weather as weather
from .hainan_diagnostics import LARGE_DAILY_MWH
from .load_patterns import DAY

logger = logging.getLogger(__name__)
VERSION = "hn_event_review_v1"
DAYS = layered.PARAMETERS["daily_days"]
RECENT = layered.PARAMETERS["industrial_days"]
EXPOSURE = .25
DELTA_C = 3
RAIN_MM = 25
FIELD = {k: i for i, (k, _, _) in enumerate(weather_archive.MONITOR_FIELDS)}
RAIN_FIELD = FIELD["precipitation_mm"]
LABELS = {
    "cold": f"日均温低于近 {DAYS} 天下限", "hot": f"日均温高于近 {DAYS} 天上限",
    "drop": f"降温 ≥{DELTA_C}℃", "rise": f"升温 ≥{DELTA_C}℃", "wet": f"日雨量 ≥{RAIN_MM} mm",
}


def calendar(day, cutoff, through=None):
    """A working weekend can also be the first day back. Retain both facts."""
    def holiday(d):
        return (known_day_type(d, cutoff) or "").startswith("法")

    label = known_day_type(day, cutoff)
    tags = []
    if not label:
        tags.append("日历待核")
    elif holiday(day):
        tags.append("假期")
    else:
        if label == "工" and day.weekday() >= 5:
            tags.append("调休上班")
        if holiday(day - DAY):
            tags.append("节后首日")
        if holiday(day + DAY):
            tags.append("节前一日")
    recent = [through - i * DAY for i in reversed(range(RECENT))] if through else []
    return dict(tags=tags, recent_holidays=[str(d) for d in recent if holiday(d)])


def gap_tags(day, cutoff):
    """Keep existing New Year labels when reporting a missing delivery."""
    tags = hainan_watch.occasions(day, cutoff)
    for label in calendar(day, cutoff)["tags"]:
        if not any(tag.endswith(label) for tag in tags):
            tags.append(label)
    return tags


def _mean(blocks):
    if not blocks or len(blocks) != 4 or not all(v is not None and isfinite(v) for v in blocks):
        return None
    return mean(blocks)


def _forecast(record, day, cutoff):
    if not record:
        return None
    issued, available = (weather_archive.timestamp(record[k]) for k in ("issued_at", "available_at"))
    if (record["date"] != str(day) or not issued or not available or not issued <= available <= cutoff):
        raise ValueError("天气批次与复核日期或资料截止不符")
    return _mean(record["blocks"])


def _measurements(data):
    # A multi-hour accumulation cannot establish an hourly hit or be summed over 24 hourly slots.
    cells = weather_archive.measurements(data, fields=weather_archive.MONITOR_FIELDS)
    if data.get("interval_hours", 1) != 1:
        cells = (*cells[:RAIN_FIELD], None, *cells[RAIN_FIELD + 1:])
    return cells


def _hourly(window, path, cities):
    result = {}
    for day, source, cells in weather.batches(path, {window.day}, window.cutoff, cities,
                                             forecast=True, measurements=_measurements):
        for city in cities - result.keys():
            if day != window.day or day not in window.issued.get(city, {}):
                continue
            rows = weather.matched_rows(window, day, source, cells, city, forecast=True)
            if rows:
                result[city] = rows
    return result


def _extremes(hourly, weights, total):
    """Flag local peaks separately. A single valid hit counts, a clear day needs all 24 hours."""
    result = {}
    for code, label, field, op, threshold, unit, *_ in weather_monitor.SCREENS:
        index = FIELD[field]
        limit = weather_archive.number(threshold)
        hits, places = {}, []
        for city, amount in weights.most_common():
            valid = [(h, row[index]) for h, row in enumerate(hourly.get(city, ()))
                     if len(row) > index and row[index] is not None]
            if not valid:
                continue
            hour, value = (min if op == "≤" else max)(valid, key=lambda pair: pair[1])
            value = weather_archive.number(value)
            if (value <= limit if op == "≤" else value >= limit):
                hits[city] = True
                places.append(dict(city=city, hour=hour, value=float(value), hours=len(valid), mwh=amount))
            elif len(valid) == 24:
                hits[city] = False
        check = _exposure(weights, total, hits)
        result[code] = dict(label=label, limit=op + threshold + " " + unit, unit=unit, places=places,
                            share=check["share"], coverage=check["coverage"])
    return result


def _exposure(weights, total, hits):
    """Use the entire predicted load as denominator. Missing exposure gives an upper bound."""
    if not total:
        return dict(share=None, coverage=0., trigger=None)
    positive = fsum(w for c, w in weights.items() if hits.get(c) is True)
    negative = fsum(w for c, w in weights.items() if hits.get(c) is False)
    trigger = True if positive >= EXPOSURE * total else False if negative > (1 - EXPOSURE) * total else None
    return dict(share=positive / total if positive + negative else None,
                coverage=min(1., (positive + negative) / total), trigger=trigger)


def _cold_gap(window, path, cities, weights, total, floors):
    """Review earlier noon forecasts on today's scope. Never extend a cold alert automatically."""
    # Include only past or current dates with an elapsed day-ahead cutoff, no subsequent revisions.
    today = window.cutoff.astimezone(LOCAL).date()
    dates = [window.end + i * DAY for i in range(1, (today - window.end).days + 1)]
    limits = {d: datetime.combine(d - DAY, time(12), LOCAL) for d in dates}
    try:
        _, issued = pattern_inputs._temperatures(path, set(dates), window.cutoff, cities, forecast=True,
                                                  day_cutoffs=limits)
    except (OSError, EOFError):
        logger.warning("无法读取此前的日前气温预报，低温恢复情况待核")
        issued = {}
    cold, unknown = [], []
    for d in dates:
        hits = {}
        for c, floor in floors.items():
            value = _forecast(issued.get(c, {}).get(d), d, limits[d])
            if value is not None:
                hits[c] = value < floor
        signal = _exposure(weights, total, hits)["trigger"]
        if signal is True:
            cold.append(str(d))
        elif signal is None:
            unknown.append(str(d))
    return dict(cold_days=cold, unassessed_days=unknown)


def _daily_scope(local, checks, assigned, amounts, profiles, references, total):
    """One affected customer contributes once, even when their city crosses several daily lines."""
    flagged = {k for k, rule in checks.items() if rule["trigger"]}
    if not flagged:
        return None
    cities = {row["city"] for row in local if any(row["hits"][k] for k in flagged)}
    users = {u: amounts[u] for u, city in assigned.items() if city in cities}
    industries = Counter()
    for u, amount in users.items():
        industries[profiles.get(u, {}).get("industry") or "行业未标明"] += amount
    energy = fsum(users.values())
    protected = [amount for u, amount in users.items() if u in references]
    return dict(users=len(users), mwh=energy, share=energy / total, industries=dict(industries),
                reference_users=len(protected), reference_mwh=fsum(protected))


def _weather(window, profiles, amounts, dates, references):
    weights = Counter()
    assigned = {}
    for u, amount in amounts.items():
        city = window.cities.get(u)
        mapping = set((profiles.get(u, {}).get("account_cities") or {}).values())
        if amount and city and (not mapping or mapping == {city}):
            weights[city] += amount
            assigned[u] = city
    total = fsum(amounts.values())
    day, cutoff = window.day, window.cutoff
    path = weather_directory("hainan") / "weather_forecasts.csv.gz"
    cities = weather.window_cities(window)
    try:
        hourly = _hourly(window, path, cities) if weights and path.is_file() else {}
    except (OSError, EOFError):
        logger.warning("无法读取同批逐时预报，日雨量和逐时极值待核")
        hourly = {}
    local, floors = [], {}
    for city, amount in weights.most_common():
        series = window.issued.get(city, {})
        target = _forecast(series.get(day), day, cutoff)
        previous = _forecast(series.get(day - DAY), day - DAY, cutoff)
        observed = window.observed.get(city, {})
        history = [_mean(observed.get(d)) for d in dates]
        floor = ceiling = None
        if None not in history:
            floor, ceiling = min(history), max(history)
            floors[city] = floor
        delta = target - previous if target is not None and previous is not None else None
        rain = [row[RAIN_FIELD] for row in hourly.get(city, ())]
        wet = float(sum(rain)) if target is not None and len(rain) == 24 and None not in rain else None
        hits = dict(cold=target < floor if floor is not None and target is not None else None,
                    hot=target > ceiling if ceiling is not None and target is not None else None,
                    drop=delta <= -DELTA_C if delta is not None else None,
                    rise=delta >= DELTA_C if delta is not None else None,
                    wet=wet >= RAIN_MM if wet is not None else None)
        local.append(dict(city=city, name=CITY_NAMES.get(city, city), mwh=amount, temp_c=target, change_c=delta,
                          min_c=floor, max_c=ceiling, rain_mm=wet, hits=hits,
                          available_at=series.get(day, {}).get("available_at")))
    checks = {k: _exposure(weights, total, {r["city"]: r["hits"][k] for r in local}) for k in LABELS}
    statuses = [v["trigger"] for v in checks.values()]
    status = "提醒" if True in statuses else "资料不足" if None in statuses else "未触发"
    gap = _cold_gap(window, path, cities, weights, total, floors)
    return dict(status=status, checks=checks, cities=local, extremes=_extremes(hourly, weights, total),
                daily_scope=_daily_scope(local, checks, assigned, amounts, profiles, references, total), **gap)


def _valid_hours(values):
    return (values is not None and len(values) == 24
            and all(x is not None and isfinite(float(x)) and float(x) >= 0 for x in values))


def _operating(window, profiles, amounts, dates, references):
    """Separate a recorded zero from a gap and a measured rebound from confirmed production."""
    complete = large = zeros = 0
    alerts = []
    for u, amount in amounts.items():
        profile = profiles.get(u, {})
        if u in window.issues or u not in window.valid or profile.get("history_review"):
            continue
        raw = similar_profile.raw_history(window.history, window.valid, u, window.end)
        if not all(_valid_hours(raw.get(d)) for d in dates[-RECENT:]):
            continue
        last = float(sum(raw[window.end]))
        zero = bool(recent_zero_dates(raw, window.end))
        zeros += int(zero)
        rebound = last > 0 and bool(recent_zero_dates(raw, window.end - DAY))
        daily = [float(sum(raw[d])) for d in dates[-RECENT:]]
        kinds = []
        level = typical = None
        if all(_valid_hours(raw.get(d)) for d in dates[:-RECENT]):
            import numpy as np

            complete += 1
            e = np.array([float(sum(raw[d])) for d in dates])
            if e.mean() >= LARGE_DAILY_MWH:
                typical, level, age = layered.industrial_level(e)
                if typical > 0:
                    large += 1
                    if age >= RECENT:
                        kinds.append("连续低位")
                    if (e[-2 * RECENT:-RECENT] < level).all() and last >= hainan_run_hours.EXIT * typical:
                        kinds.append("低位后回升")
                    if last == 0 and e[-2] > 0:
                        kinds.append("最新日归零")
        if rebound:
            kinds.append("连续全零后转正")
        if not kinds:
            continue
        name = hainan_watch.FOCUS.get(u) or (profile.get("source_names") or ["未标名客户"])[0]
        alerts.append(dict(name=name, industry=profile.get("industry"), kinds=kinds, forecast_mwh=amount,
                           recent_mwh=daily, typical_mwh=typical, low_line_mwh=level, three_zero_days=zero,
                           reference=references.get(u, {}).get("mode")))
    alerts.sort(key=lambda r: -abs(r["forecast_mwh"] - mean(r["recent_mwh"])))
    return dict(complete=complete, large=large, three_zero_days=zeros, alerts=alerts)


def screen(window, profiles, curves, references):
    """Only the forecast, the dated roster and its own selection window may enter."""
    if (window.cutoff.utcoffset() is None
            or not window.end <= window.received < window.cutoff.astimezone(LOCAL).date() < window.day
            or max(window.calendar, default=None) != window.received
            or any(max(days, default=window.end) > window.received
                   for store in (window.history, window.observed) for days in store.values())
            or any(max(days, default=window.end) > window.end for days in window.valid.values())):
        raise ValueError("事件复核存在越界日期")
    if any(not _valid_hours(v) for v in curves.values()) or references.keys() - curves.keys():
        raise ValueError("事件复核逐时预测或月度参考无效")
    dates = [window.end - i * DAY for i in reversed(range(DAYS))]
    amounts = {u: fsum(map(float, values)) for u, values in sorted(curves.items())}
    return dict(version=VERSION, calendar=calendar(window.day, window.cutoff, window.end),
                through=str(window.end), received=str(window.received),
                references=dict(Counter(item["mode"] for item in references.values())),
                operating=_operating(window, profiles, amounts, dates, references),
                weather=_weather(window, profiles, amounts, dates, references))


def review(window, profiles, curves, references):
    """A diagnostic failure cannot veto an already valid forecast or silently clear an alert."""
    try:
        return screen(window, profiles, curves, references)
    except Exception as exc:
        logger.warning("海南事件复核不可用，保留原预测，请核对资料与批次（%s）", type(exc).__name__)
        return dict(version=VERSION, unavailable=True)


def summary(data):
    """The only projection allowed into published reports. Never include customer or city detail."""
    if data.get("unavailable") or data["version"] != VERSION:
        return dict(title="事件复核不可用", lines=["请核对原始资料和批次，预测未调整。"])
    wx, op, cal = data["weather"], data["operating"], data["calendar"]
    flags = [k for k in LABELS if wx["checks"][k]["trigger"]]
    unsure = [k for k in LABELS if wx["checks"][k]["trigger"] is None]
    coverage = min(q["coverage"] for q in wx["checks"].values())
    tags = cal["tags"] or ["常规日"]
    count = len(op["alerts"])
    peaks = [rule for rule in wx["extremes"].values() if rule["places"]]
    weather_title = "、".join(LABELS[k] for k in flags) or ("天气范围待核" if unsure else "天气未达组合提醒线")
    title = " · ".join([*tags, weather_title, f"工况待核 {count} 户"])
    lines = []
    if flags:
        lines.append("，".join(f"{LABELS[k]} 的市县至少占预测电量 {wx['checks'][k]['share']:.1%}" for k in flags)
                     + "。请核对当地逐时预报及停工通知。")
        if len(flags) > 1:
            lines.append(f"按户合并上述日指标，已知涉及预测电量 {wx['daily_scope']['share']:.1%}，各项占比不能相加。")
    if unsure:
        pending = [f"{LABELS[k]} 已知涉及 {wx['checks'][k]['share']:.1%}" for k in unsure if wx["checks"][k]["share"]]
        if len(pending) < len(unsure):
            pending.append(f"{len(unsure) - len(pending)} 项天气指标资料不足")
        lines.append("，".join(pending) + f"，尚无法判断是否达到 {EXPOSURE:.0%} 的组合提醒线。")
    if peaks:
        lines.append("逐时预报触及筛查线，" + "，".join(
            f"{q['label']}涉及 {len(q['places'])} 个市县，至少占日预测电量 {q['share']:.1%}" for q in peaks
        ) + "。各项可能重叠，请核对预警和当地停工安排。")
    hourly = min(q["coverage"] for q in wx["extremes"].values())
    lines.append(f"按整批预测电量计算，各项日指标至少覆盖 {coverage:.1%}，逐时极值至少覆盖 {hourly:.1%}。"
                 + ("未覆盖部分保留未知。" if min(coverage, hourly) < 1 - 1e-9 else ""))
    if data["through"] != data["received"]:
        lines.append(f"资料到件至 {data['received']}，最新可用负荷只到 {data['through']}。")
    if wx["cold_days"]:
        lines.append("、".join(wx["cold_days"]) + " 的日前预报偏冷，尚无可用负荷。分行业核对恢复进度。")
    kinds = Counter(k for a in op["alerts"] for k in a["kinds"])
    operating = f"近 {DAYS} 日资料完整 {op['complete']} 户，筛查大户 {op['large']} 户。"
    if kinds:
        operating += "，".join(f"{k} {kinds[k]} 户" for k in ("连续低位", "低位后回升", "最新日归零", "连续全零后转正")
                              if kinds[k]) + "。"
        if sum(kinds.values()) > count:
            operating += f"同户多项信号合并后共 {count} 户。"
        operating += "核对计量范围、停复产通知和保留负荷。"
    lines.append(operating)
    if cal["tags"]:
        lines.append("分行业核对放假、调休和开工班次，住宿餐饮与工业分开判断。")
    if cal["recent_holidays"]:
        lines.append("近三天实绩含假期 " + "、".join(cal["recent_holidays"]) + "。核对复工时间，避免延用假期低值。")
    refs = data["references"]
    if refs:
        lines.append("已应用" + "、".join(f"{name}参考 {refs[key]} 户" for key, name in (
            ("holiday", "假期"), ("separate", "单列"), ("monthly", "月度")) if refs.get(key)) + "，避免重复调整。")
    return dict(title=title, lines=lines)


def details(data):
    """Local text for the operator. The forecast stays unchanged even on overlapping signals."""
    brief = summary(data)
    lines = [brief["title"], *brief["lines"]]
    if data.get("unavailable") or data["version"] != VERSION:
        return lines
    wx = data["weather"]
    if scope := wx["daily_scope"]:
        top = "、".join(f"{k} {v:.1f}" for k, v in Counter(scope["industries"]).most_common(3))
        lines.append(f"按户合并达到提醒线的日指标，已知涉及 {scope['users']} 户、{scope['mwh']:.3f} MWh。"
                     f"按预测电量优先核对（MWh）　{top}。")
        if scope["reference_users"]:
            lines.append(f"其中 {scope['reference_users']} 户、{scope['reference_mwh']:.3f} MWh 已用核定参考，"
                         "请先核对重叠范围，避免重复调整。")
    for k, check in wx["checks"].items():
        if check["trigger"] is False:
            continue
        hit = [v for v in wx["cities"] if v["hits"][k]]
        share = f"{check['share']:.2%}" if check["share"] is not None else "未知"
        state = "提醒" if check["trigger"] else "待核"
        field = {"wet": "rain_mm", "drop": "change_c", "rise": "change_c"}.get(k, "temp_c")
        unit = " mm" if k == "wet" else "℃"
        places = "、".join(f"{r['name']} {r[field]:.1f}{unit}（{r['mwh']:.1f} MWh）" for r in hit)
        lines.append(f"{state} · {LABELS[k]}　已知涉及 {share}，可判断 {check['coverage']:.2%}"
                     + ("　" + places if places else ""))
    for rule in wx["extremes"].values():
        cities = []
        for p in rule["places"]:
            name = CITY_NAMES.get(p["city"], p["city"])
            missing = f"，仅有 {p['hours']} 段" if p["hours"] < 24 else ""
            cities.append(f"{name} {p['hour']:02d} 时 {p['value']:g} {rule['unit']}（日量 {p['mwh']:.1f} MWh{missing}）")
        if cities:
            lines.append(f"局地{rule['label']} {rule['limit']}　可判断 {rule['coverage']:.2%}　" + "、".join(cities))
        elif rule["coverage"] == 0:
            lines.append(f"逐时{rule['label']}缺少可判断的预报或对应电量。")
    if wx["unassessed_days"]:
        lines.append("尚缺负荷且低温预报覆盖不足的日期 " + "、".join(wx["unassessed_days"]))
    for item in data["operating"]["alerts"]:
        recent = " / ".join(f"{q:.3f}" for q in item["recent_mwh"])
        line = item["low_line_mwh"]
        label = "、".join(item["kinds"])
        if item["three_zero_days"]:
            label += "、连续三天全零"
        if item["reference"]:
            label += "、已用核定参考"
        lines.append(f"{item['name']}　{label}　近三日 {recent}，预测 {item['forecast_mwh']:.3f}"
                     + (f"，低位线 {line:.3f}" if line is not None else "") + " MWh")
    if data["operating"]["alerts"]:
        lines.append("核实通知来源、起止时刻和保留负荷。仅确认全天无负荷时才在工作台标停产，"
                     "部分停产只调整已确认的时段。复工后撤销临时处理。")
    return lines
