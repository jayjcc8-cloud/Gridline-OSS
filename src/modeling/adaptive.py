"""Read-only day selection. Selection and replay use exactly the same three stages."""

from math import exp, fsum

from .load_patterns import DAY, group

VERSION = "adaptive_days_v1"
STAGES = ("profile", "shift", "weather")


def _weights(dates, end, quality):
    raw = {d: 2 ** (-(end - d).days / 7) for d in dates}
    if quality:
        raw = {d: w * quality[d] for d, w in raw.items()}
    total = fsum(raw.values())
    return {d: v / total for d, v in raw.items()}


def _curve(curves, weights, factor=1):
    return [factor * fsum(curves[d][h] * w for d, w in weights.items()) for h in range(24)]


def _slope(pairs, at):
    """Local ridge regression of same-weekday differences near the requested temperature."""
    numerator, denominator = 0.0, 16.0
    for midpoint, dt, dy in pairs:
        weight = exp(-0.5 * ((midpoint - at) / 3.0) ** 2)
        numerator += weight * dt * dy
        denominator += weight * dt * dt
    return numerator / denominator


def weekly_dates(curves, calendar, observed):
    usable = curves.keys() & observed.keys()
    return [(d - 7 * DAY, d) for d in sorted(usable)
             if d - 7 * DAY in usable and calendar[d] == calendar[d - 7 * DAY]
             and calendar[d] in ("一", "工", "六", "日")]


def weekly_response(curves, observed, dates, i, *, gap=1):
    block = slice(i*6, i*6+6)
    pairs = []
    for a, b in dates:
        x, y = observed[a][i], observed[b][i]
        pairs.append(((x + y) / 2, y - x, sum(curves[b][block]) - sum(curves[a][block])))
    # Last ten weekly changes are checked chronologically against a zero-change baseline.
    errors = []
    for j in range(len(pairs) - 10, len(pairs)):
        t, dt, dy = pairs[j]
        # Validation must respect the settlement gap of the requested delivery day.
        stop = j
        while stop and dates[stop-1][1] > dates[j][1]-gap*DAY:
            stop -= 1
        if stop < 12:
            return pairs, None
        errors.append(abs(dy - _slope(pairs[:stop], t) * dt))
    base = fsum(abs(dy) for _, _, dy in pairs[-10:])
    gain = 1 - fsum(errors) / base if base else None
    return pairs, gain


def _thermal(curves, calendar, observed, forecast, weights, adjusted, recent):
    if not forecast:
        return "unavailable", [], adjusted
    if recent["status"] != "steady":
        return "state", [], adjusted
    if any(d not in observed for d in weights):
        return "incomplete", [], adjusted
    dates = weekly_dates(curves, calendar, observed)
    if len(dates) < 22:
        return "insufficient", [], adjusted
    result, details = adjusted.copy(), []
    for i, target in enumerate(forecast["blocks"]):
        start = i * 6
        block = slice(start, start + 6)
        pairs, gain = weekly_response(curves, observed, dates, i)
        ref = fsum(observed[d][i] * w for d, w in weights.items())
        history = [observed[d][i] for pair in dates for d in pair]
        lo, hi = min(history), max(history)
        # Never extrapolate temperature beyond historical support.
        effective = min(hi, max(lo, target))
        slope = _slope(pairs, (ref + effective) / 2)
        amount = fsum(adjusted[block])
        factor = 1.0
        if gain is not None and gain >= 0.05 and hi - lo >= 4 and amount > 0 and min(adjusted[block]) >= 0:
            factor = max(0.5, min(1.5, 1 + slope * (effective - ref) / amount))
            result[block] = [v * factor for v in adjusted[block]]
        details.append({"start": start, "pairs": len(pairs), "reference": ref, "target": target,
                        "effective": effective, "slope": slope, "factor": factor,
                        "gain_pct": 100 * gain if gain is not None else None})
    return ("applied" if result != adjusted else "weak"), details, result


def select(curves, calendar, end, day, target, pattern, temperatures, forecast, *, quality=None, state=None):
    """Return the evidence plus forecasts before and after each intervention."""
    kind = group(target)
    if not kind:
        return {"reason": "交付日日历待核"}
    if not curves:
        return {"reason": "没有完整可用曲线"}
    similar = kind in ("一", "六", "日") and pattern["day_types"][kind]["status"] == "similar"
    earliest = max(end - 13 * DAY, day - 21 * DAY)
    pool = sorted((d for d in curves if earliest <= d <= end and (
        calendar[d] == target or (similar and calendar[d] == "工" and 1 <= d.weekday() <= 4)
    )), reverse=True)[:4]
    # A single holiday cannot establish a repeatable pattern, even with several exact labels.
    if kind == "法" and (pattern["day_types"]["法"]["periods"] < 4 or not pool):
        return {"reason": "假期同标签或独立假期证据不足，需人工选日"}
    if not pool:
        return {"reason": "近期没有可比日，未向更早日期扩展"}
    if quality:
        quality = {d: quality[d] for d in pool}
        # A zero run is evidence, not a shutdown order. Keep some support for recovery.
        if state == "zero" and any(not any(curves[d]) for d in pool):
            for d in pool:
                if any(curves[d]):
                    quality[d] *= 0.25
    base = _weights(pool, end, quality)
    raw = _curve(curves, base)
    recent = pattern["recent"]
    shift = recent.get("change_start")
    factor = 1.0
    active = base
    adjusted = raw.copy()
    if shift:
        after = [d for d in pool if d >= shift]
        if after:
            active = _weights(after, end, quality)
        else:
            # No fresh comparable weekday. Retain the old shape and transfer only the recent level.
            factor = recent["factor"]
        start = 18 if recent["status"].startswith("evening_") else 0
        adjusted[start:] = _curve(curves, active, factor)[start:]
    if kind == "法":
        status, details, final = "day_type", [], adjusted
    else:
        status, details, final = _thermal(curves, calendar, temperatures, forecast, base, adjusted, recent)
    refs = [{"day": d, "label": calendar[d], "base": base[d], "changed": active.get(d, 0)} for d in pool]
    if quality:
        for ref in refs:
            ref["quality"] = quality[ref["day"]]
    return {
        "references": refs, "shift": shift, "factor": factor, "weather": status,
        "thermal": details, "borrowed": any(calendar[d] != target for d in pool),
        "stages": {key: [format(value, ".8f") for value in values]
                   for key, values in zip(STAGES, (raw, adjusted, final), strict=True)},
    }
