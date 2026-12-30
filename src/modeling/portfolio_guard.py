"""Require sufficient common users and volume before comparing portfolio shifts."""

from decimal import Decimal

from .load_patterns import MIN_DAYS

GRID = Decimal("0.00000001")


def coverage(previous, base):
    dates = sorted(d for d, pairs in previous.items() if len(pairs) >= .95*len(base))
    core = sorted(u for u in base if dates and all(u in previous[d] for d in dates))
    weight = {u: sum(abs(Decimal(v)) for v in values) for u, values in base.items()}
    share = sum(weight[u] for u in core)/sum(weight.values()) if sum(weight.values()) else Decimal(0)
    audit = {"dates": dates, "core": core, "forecast_share": str(share), "fallback": None}
    if len(dates) < MIN_DAYS:
        audit["fallback"] = "insufficient_days"
    elif len(core) < .95*len(base) or share < Decimal(".95"):
        audit["fallback"] = "insufficient_coverage"
    return audit
