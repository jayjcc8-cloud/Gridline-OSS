"""Sensitivity of a paired portfolio comparison to missing signed hourly loads."""

from bisect import bisect_left
from decimal import Decimal, Inexact, localcontext


def _activation_cost(options, required):
    """Cheapest subset with enough capacity. Two lists of at most 2**12 entries."""
    def combinations(rows):
        pairs = [(Decimal(0), Decimal(0))]
        for capacity, cost in rows:
            pairs += [(x+capacity, y+cost) for x, y in pairs]
        return sorted(pairs)

    middle = len(options)//2
    right = combinations(options[middle:])
    cheapest = [v for _, v in right]
    for i in reversed(range(len(right)-1)):
        cheapest[i] = min(cheapest[i], cheapest[i+1])
    return min(cost+cheapest[i] for capacity, cost in combinations(options[:middle])
               if (i := bisect_left(right, (required-capacity,))) < len(right))


def _radius(hours, methods=("manual", "similar")):
    # Each missing account can move freely between its two forecasts. Outside them,
    # every additional MWh of hourly portfolio movement costs exactly one MWh.
    def gap(a, b, y):
        return abs(a-y)-abs(b-y)

    low = sum(min(gap(a, b, lo), gap(a, b, hi)) for a, b, lo, hi in hours)
    high = sum(max(gap(a, b, lo), gap(a, b, hi)) for a, b, lo, hi in hours)
    result = {"interval_saved_mwh": [low, high]}
    if low <= 0 <= high:
        same = all(a == b for a, b, _, _ in hours)
        return {**result, "direction": "identical" if same else "ambiguous", "tie_mwh": Decimal(0)}

    # Orient the losing forecast to the right. Beyond the best free endpoint,
    # the absolute-error gap falls at slope 2 only between the two forecasts.
    options = []
    for a, b, lo, hi in hours:
        if high < 0:
            a, b = b, a
        if a < b:
            a, b, hi = -a, -b, -lo
        capacity = a-max(b, hi)
        if capacity > 0:
            options.append((capacity, max(Decimal(0), b-hi)))
    required = (low if low > 0 else -high)/2
    return {**result, "direction": methods[1] if low > 0 else methods[0],
            "tie_mwh": required+_activation_cost(options, required)}


def sensitivity(predictions, actual, *, methods=("manual", "similar")):
    """Minimum total distance outside the per-account forecast intervals to permit a tie."""
    left, right = (predictions[k] for k in methods)
    if left.keys() != right.keys() or not actual or not actual.keys() < left.keys():
        raise ValueError("打平试验要求固定配对名单和部分已到实绩")
    first, second, measured = ({u: tuple(map(Decimal, v)) for u, v in group.items()}
                               for group in (left, right, actual))
    rows = [*first.values(), *second.values(), *measured.values()]
    if any(len(v) != 24 or not all(x.is_finite() for x in v) for v in rows):
        raise ValueError("打平试验要求完整的 24 段有限电量")
    with localcontext() as ctx:
        ctx.traps[Inexact] = True
        # Allow for different scales, portfolio summation, 24 hours and division by two.
        ctx.prec = max(x.adjusted() for v in rows for x in v) - min(
            x.as_tuple().exponent for v in rows for x in v) + len(str(len(rows))) + 7
        missing = first.keys()-actual.keys()
        hours = []
        for h in range(24):
            known = sum(v[h] for v in measured.values())
            lo, hi = (known+sum(fn(first[u][h], second[u][h]) for u in missing) for fn in (min, max))
            hours.append((sum(v[h] for v in first.values()), sum(v[h] for v in second.values()), lo, hi))
        return _radius(hours, methods)
