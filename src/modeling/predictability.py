"""Weekly stability measured on matched, observable weekdays."""

from decimal import Decimal

from .load_patterns import DAY, MIN_DAYS, WINDOW, group

LIMITS = (10, 25)


def profile(pairs):
    """The second member is the observed curve. Keep zero days in both sums."""
    errors = volume = bias = daily = Decimal(0)
    for predicted, observed in pairs.values():
        if len(predicted) != 24 or len(observed) != 24:
            raise ValueError("分级需要完整24小时曲线")
        net = Decimal(0)
        for p, y in zip(predicted, observed, strict=True):
            a, b = Decimal(str(p)), Decimal(str(y))
            if not a.is_finite() or not b.is_finite():
                raise ValueError("分级样本数值异常")
            errors += abs(a-b)
            volume += abs(b)
            net += a-b
        daily += abs(net)
        bias += net
    n = len(pairs)
    rate = 100*errors/volume if volume else None
    if n < MIN_DAYS:
        band = "insufficient"
    elif not volume:
        band = "zero"
    elif rate <= LIMITS[0]:
        band = "low"
    elif rate <= LIMITS[1]:
        band = "medium"
    else:
        band = "high"
    return {"band": band, "dates": sorted(map(str, pairs)), "n": n, "pct": rate,
            "mean_error": errors/n if n else None, "mean_bias": bias/n if n else None,
            "mean_daily_error": daily/n if n else None, "mean_volume": volume/n if n else None}


def weekly_pairs(curves, calendar, day, end, target):
    if group(target) in (None, "法"):
        return {}
    pairs = {}
    for d, curve in curves.items():
        prior = d-7*DAY
        if (d.weekday() == day.weekday() and end-WINDOW*DAY < prior < d <= end
                and prior in curves and calendar[d] == calendar[prior] == target):
            pairs[d] = curves[prior], curve
    return pairs


def weekly(curves, calendar, day, end, target):
    return profile(weekly_pairs(curves, calendar, day, end, target))
