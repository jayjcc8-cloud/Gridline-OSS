"""Compare concentrated and pooled reference days without changing the V3 forecast."""

from collections import Counter
from decimal import Decimal
from functools import cache
from math import fsum
from statistics import median

from . import (
    adaptive,
    load_patterns,
    similar_decision,
    similar_factors,
    similar_profile,
)
from .load_patterns import DAY
from .similar_factors import SEGMENTS
from .similar_temperature import temperature_index

VERSION = "reference_pool_v1"
METHODS = ("soft_v3", "pool", "response", "screen", "full", "low_day")
PRIMARY = "pool"
MAX_DAYS = 4
LIMIT = similar_decision.MAX_GAP_DAYS


def _means(weather, fields):
    return [
        {f: fsum(weather[f][a:b]) / (b - a) for f in fields if f != "solar" or 6 <= a < 18}
        for a, b in SEGMENTS
    ]


def response(pairs, totals, i, gap):
    """Fit on old weekly changes only. All ten validation dates are after the fitting cutoff."""
    if len(pairs) < 22:
        return None
    stop = pairs[-10][1] - gap * DAY

    def changes(rows):
        return [(totals[b][i] - totals[a][i], x[i]) for a, b, x in rows]

    train = changes(pair for pair in pairs[:-10] if pair[1] <= stop)
    if len(train) < 12:
        return None
    test = changes(pairs[-10:])
    base = fsum(abs(dy) for dy, _ in test)
    if not base:
        return None
    best, best_cost = None, 0.9 * base
    for field in test[0][1]:
        xy = fsum(x[field] * dy for dy, x in train)
        slope = xy / (4 + fsum(x[field] ** 2 for _, x in train))
        errors, wins = [], 0
        for dy, x in test:
            error = abs(dy - slope * x[field])
            errors.append(error)
            wins += error < abs(dy)
        loss = fsum(errors)
        if wins > len(test) / 2 and (loss < best_cost or (best is None and loss == best_cost)):
            best, best_cost = field, loss
    return best


def _abnormal(totals, curves, dates):
    """Compare to other same-type days. Never remove an observation from history."""
    excluded = [set() for _ in SEGMENTS]
    low_days = set()
    if len(dates) < 5:
        return excluded, low_days

    @cache
    def limits(peers):
        values = [totals[d] for d in peers]
        scale = median(fsum(map(abs, t)) for t in values)
        return (
            [load_patterns.change_band(col, scale) for col in zip(*values, strict=True)],
            load_patterns.change_band([fsum(t) for t in values], scale),
        )

    for d in dates:
        peers = tuple(t for t in dates[:8] if t != d)[:7]
        bands, (level, limit) = limits(peers)
        low = 0
        for i, (center, width) in enumerate(bands):
            if abs(totals[d][i] - center) > width:
                excluded[i].add(d)
            low += totals[d][i] < center - width
        if low >= 3 and level > 0 and fsum(totals[d]) < level - limit and min(curves[d]) >= 0:
            low_days.add(d)
    return excluded, low_days


def weights(scores, dates, excluded=()):
    """Scores are in V3 distance units. Ties prefer more recent dates."""
    top = sorted(
        (d for d in dates if d not in excluded),
        key=lambda d: (scores[d], -d.toordinal()),
    )[:MAX_DAYS]
    if len(top) < 2:
        return {}
    raw = {d: 2.0 ** (scores[top[0]] - scores[d]) for d in top}
    total = fsum(raw.values())
    return {d: v / total for d, v in raw.items()}


def hour_plans(plans, i, hour):
    """Share the exact transition rule between prediction and per-hour evidence."""
    current = plans[i]
    if not current:
        return ()
    a, b = SEGMENTS[i]
    other = None
    if hour == a and i:
        other = plans[i - 1]
    elif hour == b - 1 and i + 1 < len(plans):
        other = plans[i + 1]
    return (current, other) if other and other != current else (current,)


def blend(curves, original, plans):
    """Average two forecasts for the same hour at a changeover. Do not cross a fallback."""
    result = list(original)
    for i, (a, b) in enumerate(SEGMENTS):
        for h in range(a, b):
            sources = hour_plans(plans, i, h)
            if sources:
                values = [fsum(w * curves[d][h] for d, w in plan.items()) for plan in sources]
                result[h] = format(sum(values) / len(values), ".12f")
    return result


def pool_score(row, segment):
    """Distance used for both the primary ranking and its frozen explanation."""
    return row["v3"] + row["profile"] + fsum(
        row["segments"][segment].get(k, 0) for k in similar_factors.WEATHER
    )


def _scores(rows, target, observed, day):
    v3 = {r["day"]: r["v3"] for r in rows}
    scores = []
    for i in range(len(SEGMENTS)):
        common = {r["day"]: pool_score(r, i) for r in rows}
        options = {"common": common, "v3": v3}
        for field, value in target[i].items():
            if field == "temperature":
                penalty = {
                    d: abs(temperature_index(value) - temperature_index(observed[d][i][field]))
                    for d in common
                }
            else:
                penalty = {r["day"]: r["segments"][i][field] for r in rows}
            options[field] = {d: common[d] + penalty[d] for d in common}
        options["periodic"] = {d: common[d] + int(day.weekday() != d.weekday()) for d in common}
        scores.append(options)
    return scores


def _evidence(day, end, calendar, curves, totals, dates, pairs):
    if len(dates) < 2:
        return "sparse"
    recent = load_patterns._recent(curves, calendar, end, [])["status"]
    if recent != "steady":
        return recent
    history = [p for p in pairs if p[0] in totals and p[1] in totals]
    periodic = calendar[dates[0]] == "工" and similar_profile.periodic(curves, calendar, day)
    labels = []
    for i in range(len(SEGMENTS)):
        label = response(history, totals, i, (day - end).days)
        if not label:
            error = fsum(abs(totals[a][i] - totals[b][i]) for a, b, _ in history)
            scale = fsum(abs(totals[b][i]) for _, b, _ in history)
            if len(history) < 4 or not scale:
                label = "unknown"
            elif error <= 0.1 * scale:
                label = "stable"
            else:
                label = "periodic" if periodic else "other"
        labels.append(label)
    return labels


def from_v3(day, end, audit, history, valid, masses, calendar, target, past, base, *,
            forecast=None, methods=(PRIMARY,), explain=True, max_gap_days=LIMIT):
    """Use the same V3 selection and weather vintage for every weighted curve and its controls."""
    factors = similar_factors.evaluate(
        day, end, audit, history, valid, masses, calendar, target, past, base, forecast
    )
    if not methods:
        return factors, None  # Historical factor-only replay.
    pooled = evaluate(
        factors, day, end, history, valid, calendar, target, past, base,
        methods=methods, explain=explain, max_gap_days=max_gap_days,
    )
    return factors, pooled


def evaluate(
    trial,
    day,
    end,
    history,
    valid,
    calendar,
    target,
    past,
    base,
    *,
    methods=METHODS,
    explain=False,
    max_gap_days=LIMIT,
):
    """No target actual, fixed scoring cohort or future observations are passed to the selector."""
    if not methods or len(set(methods)) != len(methods) or not set(methods) <= set(METHODS):
        raise ValueError("未知的分时参考日方案")
    users = base["predictions"]
    result = {
        "version": VERSION,
        "action": "diagnostic_only",
        "predictions": {},
        "details": {},
    }
    if trial["status"] != "trial":
        return {
            **result,
            "status": "unavailable",
            "predictions": dict.fromkeys(methods, users),
        }
    rows = trial["candidates"]
    pool = sorted((r["day"] for r in rows), reverse=True)
    if (
        len(pool) < 2
        or len(set(pool)) != len(pool)
        or not max(pool) <= end < day
        or any(d > end for d in past)
    ):
        raise ValueError("候选日或历史天气超过可见截止")
    if len({calendar[d] for d in pool}) != 1:
        raise ValueError("参考日类型不一致")
    fields = [
        "temperature",
        *(f for f in similar_factors.WEATHER if f in trial["fields"]),
    ]
    observed = {
        d: _means(row, fields)
        for d, row in past.items()
        if all(similar_factors.available(row, k) for k in fields)
    }
    if any(d not in observed for d in pool) or not all(similar_factors.available(target, k) for k in fields):
        raise ValueError("缺少可比较的参考日天气")
    scores = _scores(rows, _means(target, fields), observed, day)
    scales = {"temperature": 2.0, **similar_factors.SCALES}
    pairs = []
    for a, b in adaptive.weekly_dates(observed, calendar, observed):
        changes = [
            {k: (new[k] - old[k]) / scales[k] for k in new}
            for old, new in zip(observed[a], observed[b], strict=True)
        ]
        pairs.append((a, b, changes))

    @cache
    def plan(i, label, dates, rejected):
        return weights(scores[i].get(label, scores[i]["common"]), dates, rejected)

    result["status"] = "trial"
    counts = [Counter() for _ in SEGMENTS]
    summary = {
        k: [{"start": a, "end": b, "fallback": 0, "filtered": 0, "days": Counter()} for a, b in SEGMENTS]
        for k in methods
    }
    forecasts = {k: {} for k in methods}
    stale = (day - end).days > max_gap_days
    for u in sorted(users):
        raw = similar_profile.raw_history(history, valid, u, end)
        curves = {d: list(map(float, c)) for d, c in raw.items()}
        dates = tuple(d for d in pool if d in curves)
        totals = {d: [fsum(c[a:b]) for a, b in SEGMENTS] for d, c in curves.items()}
        labels = "stale" if stale else _evidence(day, end, calendar, curves, totals, dates, pairs)
        fallback = isinstance(labels, str)
        if fallback:
            labels = [labels] * len(SEGMENTS)
        for counter, label in zip(counts, labels, strict=True):
            counter[label] += 1
        excluded, low_days = None, set()
        if not fallback and (explain or {"screen", "full", "low_day"}.intersection(methods)):
            excluded, low_days = _abnormal(totals, curves, dates)
        if explain:
            result["details"][u] = {"labels": labels, "low_dates": sorted(map(str, low_days))}
        for k in methods:
            plans = []
            for i, label in enumerate(labels):
                use = label if k in ("response", "full") else ("v3" if k == "soft_v3" else "common")
                reject = tuple(sorted(excluded[i])) if excluded and k in ("screen", "full") else ()
                if k == "low_day":
                    reject = tuple(sorted(low_days))
                current = {} if fallback else plan(i, use, dates, reject)
                row = summary[k][i]
                row["fallback"] += int(not current)
                row["filtered"] += int(bool(reject) and current != plan(i, use, dates, ()))
                row["days"].update(current)
                plans.append(current)
            forecasts[k][u] = blend(curves, users[u], plans)
            if explain:
                result["details"][u][k] = [{str(d): w for d, w in weights.items()} for weights in plans]
    for pieces in summary.values():
        for row in pieces:
            row["days"] = {str(d): v for d, v in sorted(row["days"].items(), reverse=True)}
    return {**result, "counts": counts, "segments": summary, "predictions": forecasts}


def preview(trial):
    """Only the chosen strategy and aggregate evidence leave the research calculation."""
    public = {k: trial[k] for k in ("status", "version", "action")}
    if trial["status"] != "trial":
        return public
    curves = trial["predictions"][PRIMARY]
    segments = []
    for i, row in enumerate(trial["segments"][PRIMARY]):
        applied = len(curves) - row["fallback"]
        warnings = Counter(
            d for detail in trial["details"].values() for d in detail["low_dates"] if d in detail[PRIMARY][i]
        )
        segments.append(
            {
                "start": row["start"],
                "end": row["end"],
                "fallback": row["fallback"],
                "classes": trial["counts"][i],
                "mean_weights": {d: v / applied for d, v in row["days"].items()} if applied else {},
                "low_day_users_by_date": dict(sorted(warnings.items())),
            }
        )
    return {
        **public,
        "method": PRIMARY,
        "segments": segments,
        "subtotal_hours": [str(sum(map(Decimal, col))) for col in zip(*curves.values(), strict=True)],
    }
