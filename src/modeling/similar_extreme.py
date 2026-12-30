"""Weather support and downside trials on the unchanged v3 reference universe."""

from decimal import Decimal, localcontext
from math import fsum, isfinite

from ..markets import weather_archive
from . import pattern_inputs, similar_decision, similar_marginal
from .load_patterns import MIN_DAYS
from .similar_factor_weather import window_cities

VERSION = "reference_downside_v1"
VARIANTS = ("low_day", "low_blend", "cold_blend", "period_downside")
RAIN_MM = 50


def precipitation(cells, weights):
    """Require a complete same-vintage day for every weighted city."""
    amounts = []
    for city, weight in weights.items():
        values = [cells.get((city, h), (None,))[0] for h in range(24)]
        if any(v is None or not isfinite(v) or v < 0 for v in values):
            return None
        amounts.append(weight*fsum(values))
    return fsum(amounts) if amounts else None


def archived_rain(market, window, weights):
    """Match the exact per-city temperature vintage, including the original receipt constraint."""
    day, cutoff = window.day, window.cutoff
    archive = pattern_inputs.weather_directory(market)
    field = next(v for v in weather_archive.FIELDS if v[0] == "precipitation_mm")
    batches = weather_archive.weather_batches(
        archive/"weather_forecasts.csv.gz", {day}, cutoff, window_cities(window), forecast=True,
        measurements=lambda data: weather_archive.measurements(data, (field,)),
        merge_conflicts=weather_archive.merge_measurements, day_cutoffs={day: cutoff})
    matched = {}
    for _, source, cells in batches:
        for city in weights:
            if all(window.issued[city][day][k] == v for k, v in source.items()):
                for h in range(24):
                    matched[city, h] = cells.get((city, h), (None,))
    return precipitation(matched, weights)


def assess(day, end, audit, observed, issued, rain):
    dates = [r["day"] for r in similar_decision.ordered(audit["candidates"])]
    weights = audit["weights"]
    if not dates or not weights or not max(dates) <= end < day:
        raise ValueError("天气范围检查需使用截止前的原始候选和城市权重")
    if rain is not None and (not isfinite(rain) or rain < 0):
        raise ValueError("日降水量应为非负有限值或缺测")
    blocks = []
    for i in range(4):
        target = fsum(w*issued[c][day]["blocks"][i] for c, w in weights.items())
        low = min(fsum(w*observed[c][d][i] for c, w in weights.items()) for d in dates)
        blocks.append({"start": i*6, "target_c": target, "minimum_c": low,
                       "below": len(dates) >= MIN_DAYS and low >= 24 and low-target >= 1})
    cold = sum(b["below"] for b in blocks) >= 2
    wet = None if rain is None else rain >= RAIN_MM
    return {"version": VERSION, "action": "diagnostic_only", "weather_days": len(dates), "blocks": blocks,
            "cold": cold, "rain_mm": rain, "wet": wet, "alert": cold or wet is True}


def extend(trial, base, info, options, forecast):
    """Freeze alternatives before any outcome or evaluation subset becomes available."""
    current = trial["variants"]["guarded"]["predictions"]
    prior = trial["variants"]["period_alert"]["predictions"]
    refs = base["reference_dates"]
    if not options or tuple(sorted(refs, reverse=True)) not in options:
        raise ValueError("同名单负荷范围未覆盖原参考日")
    with localcontext() as ctx:
        ctx.prec = 90
        refs_low = min(options, key=lambda ds: (sum(options[ds]), len(ds), tuple(-d.toordinal() for d in ds)))
        trial["downside"] = {**info, "options": len(options), "low_dates": refs_low,
                             "low_mwh": str(sum(options[refs_low]))}
        low = blend = current
        if info["alert"]:
            low = forecast(list(refs_low))["predictions"]
            if low.keys() != current.keys() or tuple(sum(map(Decimal, col)) for col in
                                                     zip(*low.values(), strict=True)) != tuple(options[refs_low]):
                raise ValueError("低量参考日与同名单枚举曲线不符")
            blend = {u: [format((Decimal(a)+Decimal(b))/2, "f")
                         for a, b in zip(current[u], low[u], strict=True)] for u in current}
        proposals = (low, blend, blend if info["cold"] else current, blend if info["alert"] else prior)
        for key, curves in zip(VARIANTS, proposals, strict=True):
            changed = len(similar_marginal._changes(current, curves)) if curves is not current else 0
            trial["variants"][key] = {"status": "changed" if changed else "unchanged", "anchor": refs,
                                      "changes": {"users_vs_guarded": changed}, "predictions": curves}
