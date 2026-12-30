"""Replay whole historical forecast errors through the frozen shared-day selection."""

from collections import Counter
from datetime import datetime
from math import fsum

from ..markets import LOCAL
from . import pattern_inputs, similar_stability
from .load_patterns import DAY, LOOKBACK, MIN_DAYS

VERSION = "shared_weather_errors_v1"


def _errors(market, day, cutoff, cities, current):
    # One vintage per historical delivery day. No forecast published after its own decision time.
    targets = {cutoff.astimezone(LOCAL).date()-n*DAY for n in range(1, LOOKBACK+1)}
    limits = {d: cutoff-(day-d) for d in targets}
    archive = pattern_inputs.weather_directory(market)
    limits[day] = cutoff
    _, forecasts = pattern_inputs._temperatures(archive/"weather_forecasts.csv.gz", set(limits), cutoff,
                                                cities, forecast=True, complete_batch=True, day_cutoffs=limits)
    keys = ("model", "issued_at", "source_version", "blocks")
    if any(day not in forecasts.get(c, {}) or any(forecasts[c][day][k] != current[c][day][k] for k in keys)
           for c in cities):
        return
    model = current[min(cities)][day]["model"]
    _, observed = pattern_inputs._temperatures(archive/"weather_observations.csv.gz", targets, cutoff,
                                               cities, day_cutoffs=dict.fromkeys(targets, cutoff))
    for d in sorted(targets):
        if any(d not in forecasts.get(c, {}) or d not in observed.get(c, {}) for c in cities):
            continue
        vintage = forecasts[min(cities)][d]
        if vintage["model"] != model:
            continue
        if not datetime.fromisoformat(vintage["issued_at"]) <= datetime.fromisoformat(vintage["available_at"]) <= limits[d]:
            raise ValueError("历史气温预报晚于当日决策时间")
        errors = {c: [a-b for a, b in zip(observed[c][d], forecasts[c][d]["blocks"], strict=True)] for c in cities}
        yield d, limits[d], vintage, errors, {c: forecasts[c][d]["blocks"] for c in cities}


def _band(t):
    return "below_18" if t < 18 else "above_24" if t > 24 else "18_to_24"


def _profile(samples, target):
    def summary(values):
        return {"days": len(values), "mae_c": fsum(map(abs, values))/len(values) if values else None,
                "bias_c": fsum(values)/len(values) if values else None}

    rows = []
    for i, t in enumerate(target):
        band = _band(t)
        same = [error[i] for temps, error in samples if _band(temps[i]) == band]
        rows.append({"start": 6*i, "target_c": t, "band": band, "same_band": summary(same),
                     **summary([error[i] for _, error in samples])})
    return rows


def _exposure(rows):
    """Separate a change in which users have predictions from movement on comparable curves."""
    def counts(key):
        return dict(sorted(Counter(u for row in rows for u in row[key]).items()))

    coverage = sum(bool(r["lost"] or r["gained"]) for r in rows)
    return {"samples": len(rows), "distinct_choices": len({frozenset(r["reference_dates"]) for r in rows}),
            "coverage_changed": coverage, "same_coverage_review": sum(
                r["status"] == "review" and not r["lost"] and not r["gained"] for r in rows),
            "lost_users": counts("lost"), "gained_users": counts("gained"),
            "scale_shift_users": counts("scale_shift_users")}


def evaluate(market, day, cutoff, base, dates, masses, issued, audit, rerank, forecast):
    weights = audit["weights"]
    report = {"version": VERSION, "action": "manual_review", "status": "insufficient", "scenarios": [],
              "lookback_days": LOOKBACK, "lead_days": (day-cutoff.astimezone(LOCAL).date()).days}
    sources = {(issued[c][day]["model"], issued[c][day]["issued_at"], issued[c][day]["available_at"],
                issued[c][day]["source_version"]) for c in weights}
    if not audit["weather_used"] or len(sources) != 1:
        return {**report, "message": "当前未使用统一批次的气象预报，无法核验历史预报误差"}
    model, issued_at, available, _ = sources.pop()
    issue = datetime.fromisoformat(issued_at)
    if not issue <= datetime.fromisoformat(available) <= cutoff:
        raise ValueError("当前预报超过资料截止")
    age = (cutoff-issue).total_seconds()/3600
    samples = {c: [] for c in weights}
    impacts = {}
    for d, limit, vintage, errors, temps in _errors(market, day, cutoff, set(weights), issued):
        weather = dict(issued)
        for c in weights:
            samples[c].append((temps[c], errors[c]))
            blocks = [x+e for x, e in zip(issued[c][day]["blocks"], errors[c], strict=True)]
            weather[c] = {**issued[c], day: {**issued[c][day], "blocks": blocks}}
        ranked = rerank(dates, weather)
        if not ranked["weather_used"] or ranked["weights"] != weights:
            raise ValueError("气象误差情景不能改变城市覆盖或退回无气象选日")
        picks = ranked["choices"]["similar"]
        key = tuple(picks)
        if key not in impacts:
            impacts[key] = similar_stability.impact(base, forecast(picks, dates), masses)
        lead_hours = (limit-datetime.fromisoformat(vintage["issued_at"])).total_seconds()/3600
        report["scenarios"].append({
            "day": str(d), "cutoff": limit.isoformat(), "issued_at": vintage["issued_at"],
            "available_at": vintage["available_at"], "source_version": vintage["source_version"],
            "issue_age_hours": lead_hours, "reference_dates": picks, "changed": set(picks) != set(base["reference_dates"]),
            "weighted_errors_c": [fsum(weights[c]*errors[c][i] for c in weights) for i in range(4)],
            **impacts[key]})
    rows = report["scenarios"]
    matched = [r for r in rows if r["issue_age_hours"] == age]
    report.update(model=model, issue_age_hours=age, samples=len(rows), same_age_samples=len(matched),
                  same_age_changed=sum(r["changed"] for r in matched), same_age_exposure=_exposure(matched),
                  changed=sum(r["changed"] for r in rows), flagged=sum(r["status"] != "ready" for r in rows),
                  cities={c: _profile(samples[c], issued[c][day]["blocks"]) for c in weights})
    if len(matched) < MIN_DAYS:
        return {**report, "message": "同提前量且距起报时长一致的记录不足，其他批次仅供压力测试"}
    return {**report, "status": "trial", "message": "固定前日天气及名单，按历史整日误差重排。换日次数不表示未来概率"}
