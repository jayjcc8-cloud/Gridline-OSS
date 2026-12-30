"""Resolve as-of data once per portfolio for the read-only load pattern screen."""

from collections import defaultdict
from copy import deepcopy
from datetime import datetime
from decimal import getcontext

from ..amounts import exact_sum
from .settlement_clock import received_source
from ..markets import LOCAL, frozen_source_id, market_store, weather_archive
from ..markets.day_types import known_day_type
from ..markets.registry import market_profiles, weather_directory
from ..markets.history import observed_bounds, window_history
from ..portfolio import rosters
from ..portfolio.scope import sample_scope_issues
from . import adaptive, direct_load, preprocessing
from .preprocessing import usable as _usable
from .load_patterns import DAY, VERSION, WINDOW, calendar_plan, describe, group


def weather_window(market, members, day, cutoff, calendar, lags, *, require_receipts=False):
    archive = weather_directory(market)
    cities = set(members.values())-{None}

    start = min(calendar)
    requested = {day-i*DAY for i in range(lags+1)}
    weather_days = calendar.keys() | {start-(i+1)*DAY for i in range(lags)}
    _, issued = _temperatures(archive/"weather_forecasts.csv.gz",
                               requested, cutoff, cities, forecast=True,
                               day_cutoffs=dict.fromkeys(requested, cutoff) if require_receipts else None)
    _, observations = _temperatures(archive/"weather_observations.csv.gz",
                                     weather_days, cutoff, cities,
                                     day_cutoffs=dict.fromkeys(weather_days, cutoff) if require_receipts else None)
    for records in issued.values():
        for d, f in records.items():
            if (d not in requested or f["date"] != str(d)
                    or any(datetime.fromisoformat(f[k]) > cutoff for k in ("issued_at", "available_at"))):
                raise ValueError("温度预报越界")
    return observations, issued


def _directory(conn, market, source, cutoff, roster):
    return market_profiles(market).model_directory(conn, source, cutoff, roster)


def _temperatures(path, days, cutoff, cities, *, forecast=False, complete_batch=False, day_cutoffs=None,
                  with_source=False):
    afternoon, profiles = defaultdict(dict), defaultdict(dict)
    if not cities or not days or not path.is_file():
        return afternoon, profiles
    context = getcontext()
    key = ("temperature", frozenset(cities), forecast, complete_batch, with_source, context.prec, context.rounding)

    def calculate(missing, arrivals):
        return _daily_temperatures(path, missing, cutoff, cities, forecast, complete_batch, day_cutoffs,
                                   with_source, arrivals)

    results = weather_archive.daily_profiles(path, days, cutoff, key, calculate, day_cutoffs=day_cutoffs)
    for day, result in sorted(results.items()):
        if result:
            for city, value in result[0].items():
                afternoon[city][day] = value
            for city, value in result[1].items():
                profiles[city][day] = deepcopy(value)
    return afternoon, profiles


def _daily_temperatures(path, days, cutoff, cities, forecast, complete_batch, day_cutoffs, with_source, arrivals):
    results = {}
    # Preserve the original afternoon diagnostic even if another hour is missing.
    batches = weather_archive.weather_batches(
        path, days, cutoff, cities, forecast=forecast,
        measurements=weather_archive.temperature_measurements,
        merge_conflicts=weather_archive.merge_measurements, day_cutoffs=day_cutoffs, arrivals=arrivals,
    )
    for day, source, cells in batches:
        if complete_batch and any(cells.get((city, h), (None,))[0] is None
                                  for city in cities for h in range(24)):
            continue
        afternoon, profiles = results.setdefault(day, ({}, {}))
        for city in cities:
            if city in profiles:
                continue
            hours = [cells.get((city, h), (None,))[0] for h in range(24)]
            if city not in afternoon and None not in hours[12:18]:
                afternoon[city] = float(sum(hours[12:18]) / 6)
            if None not in hours:
                blocks = [float(sum(hours[h:h + 6]) / 6) for h in range(0, 24, 6)]
                profiles[city] = {"blocks": blocks, **source} if forecast or with_source else blocks
    return results


def _inputs(conn, market, portfolio, day, cutoff, frozen):
    if frozen is None:
        return received_source(market, conn, cutoff), rosters.resolve(conn, market, portfolio, day, cutoff, persist=False)
    source = frozen.get("input") or {}
    version = frozen.get("roster_version")
    if (not version or not source.get("snapshot_id") or not source.get("revision")
            or frozen.get("settlement_revision") != source["revision"]
            or frozen_source_id(conn, frozen, cutoff) != source["snapshot_id"]):
        raise ValueError("无法核对人工候选的冻结名单与结算版本")
    source = market_store(market).replay_source(conn, cutoff, source["revision"], original=source)
    roster = rosters.delivery_roster(conn, market, portfolio, day, cutoff, version)
    if not roster.get("sources") or any(datetime.fromisoformat(s["known_at"]) > cutoff for s in roster["sources"]):
        raise ValueError("名单在原候选的资料截止之后才可用")
    return source, roster


def _summary(rows):
    covered = [r["selection"]["hours"] for r in rows if "hours" in r["selection"]]
    hours = [exact_sum(col) for col in zip(*covered, strict=True)]
    return {"covered": len(covered), "hours": hours, "subtotal_mwh": exact_sum(hours)}


def build(conn, market, portfolio, day, cutoff, *, frozen=None, replay=False, example=False, processed=False, features=False):
    if cutoff.utcoffset() is None or cutoff > datetime.now(LOCAL) or cutoff.astimezone(LOCAL).date() >= day:
        raise ValueError("资料截止须带时区，且已到达并早于交付日开始")
    source, roster = _inputs(conn, market, portfolio, day, cutoff, frozen)
    if source["unit"] != "MWh" or source.get("interval_semantics", "HOUR_STARTING") != "HOUR_STARTING":
        raise ValueError("暂仅支持小时起始时段的 MWh 结算资料")
    if not roster["members"]:
        raise ValueError("截止时没有在交付日生效的代理用户")
    revision = source["revision"]
    end = observed_bounds(conn, market, cutoff.astimezone(LOCAL).date(), revision)["last"]
    if not end or end.toordinal() <= WINDOW:
        raise ValueError("资料截止前没有可用的已结束结算日")
    start = end - DAY * (WINDOW - 1)
    issues = sample_scope_issues(roster, source["meter_scope"])
    users = roster["members"]
    history = window_history(conn, start, end, revision, cutoff, users, market=market)
    release, directory = _directory(conn, market, source, cutoff, roster)
    dates = (start + i * DAY for i in range(WINDOW))
    calendar = {d: known_day_type(d, cutoff) for d in dates}
    plan = calendar_plan(calendar, previous_label=known_day_type(start - DAY, cutoff),
                         next_label=known_day_type(end + DAY, cutoff))
    cities = {directory[u][2] for u in users if u in directory and directory[u][2]}
    archive = weather_directory(market)
    afternoon, temps = _temperatures(archive / "weather_observations.csv.gz", calendar, cutoff, cities,
                                     day_cutoffs=dict.fromkeys(calendar, cutoff))
    target = known_day_type(day, cutoff)
    _, forecasts = _temperatures(archive / "weather_forecasts.csv.gz", {day},
                                 cutoff, cities, forecast=True, day_cutoffs={day: cutoff})
    rows, designs = [], defaultdict(dict)
    for u in users:
        name, city, city_id = directory.get(u, (None,) * 3)
        source_rows = history.get(u, {}) if u not in issues else {}
        curves, quarantined, edits = _usable(market, source_rows)
        temperatures = temps.get(city_id, {})
        forecast = forecasts.get(city_id, {}).get(day)

        def compute(samples, *, observed=None, **options):
            pattern = describe(samples, calendar, plan, end, afternoon.get(city_id, {}), observed=observed)
            return pattern, adaptive.select(samples, calendar, end, day, target, pattern, temperatures,
                                            forecast, **options)

        if processed:
            prepared, quality, audit = preprocessing.prepare(market, source_rows, calendar, curves, end)
            new_pattern, new_selection = compute(prepared, quality=quality, state=audit["state"], observed=curves)
            if u in issues:
                audit.update(counts={"scope": len(calendar)}, events=[])
        if not processed or replay:
            pattern, selection = compute(curves)
        else:
            pattern, selection = new_pattern, new_selection
        if replay:
            trace = {"recent": pattern["recent"]["status"], "forecast": forecast, "city_id": city_id,
                     "sample_changes": edits, "quarantined": quarantined,
                     "day_type": pattern["day_types"].get(group(target), {}).get("status"),
                     "curves": {r["day"].isoformat(): curves[r["day"]] for r in selection.get("references", [])}}
            row = {"user_code": u, "scope_issue": issues.get(u), "selection": selection, "trace": trace}
            if processed:
                row["processed"] = {"audit": audit, "selection": new_selection,
                                    "recent": new_pattern["recent"]["status"],
                                    "curves": {r["day"].isoformat(): prepared[r["day"]]
                                               for r in new_selection.get("references", [])}}
                if features or example:
                    inputs = preprocessing.features(prepared, calendar, quality, audit)
                    if features:
                        row["processed"]["features"] = inputs
            if example:
                row["example"] = direct_load.predict(curves, calendar, end, target, temperatures,
                                                     forecast, designs[city_id])
                if processed:
                    normalized = {x["day"]: x["values"] for x in inputs}
                    weighted = direct_load.predict(normalized, calendar, end, target, temperatures, forecast,
                                                   designs[city_id], quality=quality, scale=audit["scale_mwh"] or 1)
                    row["processed"]["ridge"] = {"raw": row["example"], "prepared": weighted}
            rows.append(row)
            continue
        if "stages" in selection:
            stages = selection.pop("stages")
            selection.update(hours=stages["shift"], weather_hours=stages["weather"])
        rows.append({
            "user_code": u, "name": name, "city": city, "scope_issue": issues.get(u), "forecast": forecast,
            "quarantined": quarantined, "sample_changes": edits, "selection": selection, **pattern,
            **({"audit": audit} if processed else {}),
        })
    return {
        "version": VERSION, "market": market, "portfolio": portfolio, "day": day, "cutoff": cutoff,
        "start": start, "end": end, "revision": revision, "snapshot_id": source["snapshot_id"],
        "availability_basis": source["availability_basis"], "unit_status": source.get("unit_status"),
        "roster_version": roster["roster_version"], "profile_release": release,
        "target_kind": target, "rows": rows, "selection_version": adaptive.VERSION,
        "meter_scope": source["meter_scope"],
        **({"preprocessing": preprocessing.VERSION} if processed else {}),
        **({} if replay else {"preview": _summary(rows)}),
    }
