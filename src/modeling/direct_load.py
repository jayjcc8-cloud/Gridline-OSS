"""Per-hour direct forecasts from an additive calendar and piecewise temperature model."""

from math import fsum
from operator import mul

from .load_patterns import DAY, group

VERSION = "hourly_ridge_v1"
STAGES = ("calendar", "direct")


def _calendar(label):
    kind = group(label)
    return (1., *(float(kind == k) for k in ("一", "六", "日", "法")))


def _temperature(t, upper=24):
    # Continuous slopes with a fixed lower knot and a configurable upper knot.
    return (min(0, t - 18) / 4, min(upper - 18, max(0, t - 18)) / 4, max(0, t - upper) / 4)


def _solve(matrix, rhs):
    """Solve the small positive definite penalized normal system by elimination."""
    n = len(rhs)
    for i in range(n):
        pivot = matrix[i][i]
        if pivot <= 0:
            raise ArithmeticError("逐时回归的正则化矩阵异常")
        for j in range(i + 1, n):
            ratio = matrix[j][i] / pivot
            for k in range(i + 1, n):
                matrix[j][k] -= ratio * matrix[i][k]
            rhs[j] -= ratio * rhs[i]
    for i in reversed(range(n)):
        rhs[i] = (rhs[i] - fsum(matrix[i][j] * rhs[j] for j in range(i + 1, n))) / matrix[i][i]
    return rhs


def _projection(features, decay, target, *, unpenalized=1):
    # Solve once for the requested point, then reuse its projection for each hourly response.
    # x* (X'WX + P)^-1 X'W y. By default only the intercept is unpenalized.
    cols = list(zip(*features, strict=True))
    weighted = [[w * x for w, x in zip(decay, col, strict=True)] for col in cols]
    normal = [[sum(map(mul, col, row)) for col in cols] for row in weighted]
    for i in range(unpenalized, len(cols)):
        normal[i][i] += 1.0
    solution = _solve(normal, list(target))
    return [fsum(a * b for a, b in zip(solution, row, strict=True)) for row in zip(*weighted, strict=True)]


def interaction_features(days, calendar, target, values, t, points, upper=24):
    # A centered workday/weekend contrast shares the temperature slopes across groups.
    def contrast(label):
        return .5 if label in ("一", "工") else -.5 if label in ("六", "日") else 0.

    side = contrast(target)
    if not side:
        return None
    groups = [contrast(calendar[d]) for d in days]
    for flag in (-.5, .5):
        sample = [v for v, g in zip(values, groups, strict=True) if g == flag]
        if len(sample) < 8 or max(sample)-min(sample) < 4:
            return None
        if flag == side and not min(sample) <= t <= max(sample):
            return None
    features = [row + tuple(g*x for x in row[-3:]) for row, g in zip(points, groups, strict=True)]
    temp = _temperature(t, upper)
    target_row = _calendar(target) + temp + tuple(side*x for x in temp)
    return features, target_row


def _design(days, calendar, end, target, observed, forecast, weights, interaction):
    decay = [2 ** (-(end - d).days / 21) for d in days]
    if weights:
        decay = [w * q for w, q in zip(decay, weights, strict=True)]
    features = [_calendar(calendar[d]) for d in days]
    base = _projection(features, decay, _calendar(target))
    blocks = []
    if forecast:
        for i, t in enumerate(forecast["blocks"]):
            values = [observed[d][i] for d in days]
            lo, hi = min(values), max(values)
            effective = max(lo, min(hi, t))
            points = [x + _temperature(v) for x, v in zip(features, values, strict=True)]
            coeff = _projection(points, decay, _calendar(target) + _temperature(effective)) if hi - lo >= 4 else base
            design = interaction_features(days, calendar, target, values, t, points) if interaction else None
            extra = _projection(design[0], decay, design[1]) if design else None
            info = {"start": i * 6, "min": lo, "max": hi, "target": t, "effective": effective,
                    "used": coeff is not base}
            if interaction:
                info["interaction"] = extra is not None
            blocks.append((coeff, info, extra))
    return base, blocks


def predict(curves, calendar, end, target, observed, forecast, cache, *, quality=None, scale=1.0, interaction=False):
    """Share projections only within one city, delivery day, cutoff and weight vector."""
    if not group(target):
        return {"reason": "交付日日历待核"}
    days = tuple(sorted(d for d in curves if d <= end and group(calendar[d])))
    if len(days) < 14 or days[-1] < end - 13 * DAY:
        return {"reason": "完整历史不足 14 天或近两周无记录"}
    matched = tuple(d for d in days if d in observed)
    if forecast and len(matched) >= 28 and matched[-1] >= end - 13 * DAY:
        days = matched  # Both variants must see the same sample.
    else:
        forecast = None
    weights = tuple(quality[d] for d in days) if quality is not None else ()
    if any(not 0 < w <= 1 for w in weights):
        raise ValueError("历史样本权重须大于 0 且不超过 1")
    key = (days, bool(forecast), weights, interaction)
    if key not in cache:
        cache[key] = _design(days, calendar, end, target, observed, forecast, weights, interaction)
    base, blocks = cache[key]
    stages = (*STAGES, "thermal") if interaction else STAGES
    results = {key: [] for key in stages}
    for hour in range(24):
        y = [curves[d][hour] for d in days]
        lower = 0 if min(y) >= 0 else -float("inf")
        direct, _, extra = blocks[hour // 6] if blocks else (base, None, None)
        coeffs = (base, direct, extra or direct) if interaction else (base, direct)
        for stage, coeff in zip(stages, coeffs, strict=True):
            value = max(lower, fsum(a * b for a, b in zip(coeff, y, strict=True)))
            results[stage].append(format(value * scale, ".8f"))
    return {
        "stages": results, "days": len(days), "first": days[0], "last": days[-1],
        "same_kind": sum(group(calendar[d]) == group(target) for d in days),
        "blocks": [info for _, info, _ in blocks],
        "weather": any(info["used"] for _, info, _ in blocks),
    }
