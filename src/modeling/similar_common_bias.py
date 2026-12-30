"""Screen the full same-roster candidate range with two calendar/temperature fits."""

from decimal import ROUND_DOWN, Decimal, localcontext
from math import fsum, isfinite

from . import direct_load, similar_marginal, similar_profile
from .load_patterns import DAY, group
from .similar_decision import MIN_SHARE
from .similar_period import WIDTH

VERSION = "reference_common_bias_v1"
SHIFTS = ("outside_range", "dual_shift", "slow_shift")
VARIANTS = (*SHIFTS, "kind_shift", "kind_protected")
CAP = Decimal(".03")
ZERO = Decimal(0)


def _by_kind(curves, calendar, end, target, weather, blocks):
    """Fit one unpenalized intercept per observed day type and share only the thermal slopes."""
    dates = sorted(curves)
    kinds = sorted({calendar[d] for d in dates})
    decay = [2**(-(end-d).days/21) for d in dates]

    def features(kind, temp):
        return tuple(float(kind == k) for k in kinds) + direct_load._temperature(temp)

    fitted = []
    for i, b in enumerate(blocks):
        rows = [features(calendar[d], weather[d][i]) for d in dates]
        weights = direct_load._projection(rows, decay, features(target, b["effective"]), unpenalized=len(kinds))
        for h in range(b["start"], b["start"]+WIDTH):
            values = [curves[d][h] for d in dates]
            y = fsum(w*v for w, v in zip(weights, values, strict=True))
            fitted.append(Decimal(format(max(y, 0.) if min(values) >= 0 else y, ".8f")))
    return fitted


def _fit(end, target, calendar, history, valid, observed, weights, forecast, anchor):
    """Keep the same roster each day. A missing account contributes no evidence of a change."""
    raw = {u: similar_profile.raw_history(history, valid, u, end) for u in anchor}
    mass = {u: sum(map(abs, row)) for u, row in anchor.items()}
    total = sum(mass.values())
    curves, weather = {}, {}
    for d, kind in calendar.items():
        if d > end or group(kind) in (None, "法") or any(d not in observed.get(c, {}) for c in weights):
            continue
        present = [u for u in anchor if d in raw[u]]
        if (not total or len(present) < MIN_SHARE*len(anchor)
                or sum(mass[u] for u in present) < Decimal(str(MIN_SHARE))*total):
            continue
        temps = [fsum(w*observed[c][d][i] for c, w in weights.items()) for i in range(4)]
        if not all(map(isfinite, temps)):
            continue
        weather[d] = temps
        curves[d] = [fsum(col) for col in zip(*(raw[u].get(d, anchor[u]) for u in anchor), strict=True)]
    recent = sum(d > end-7*DAY for d in curves)
    same = sum(calendar[d] == target for d in curves)
    evidence = {"dates": sorted(curves), "recent": recent, "same_kind": same}
    if len(curves) < 28 or same < 3 or recent < 3:
        return evidence, None
    # direct_load already applies a 21-day half-life. Multiply by the extra decay for 7 days.
    quality = {d: 2**(-(end-d).days*(1/7-1/21)) for d in curves}
    cache = {}
    slow, fast = [direct_load.predict(curves, calendar, end, target, weather, forecast, cache, quality=q)
                  for q in (None, quality)]
    evidence["weather"] = slow["blocks"]
    fits = [list(map(Decimal, fit["stages"]["direct"])) for fit in (slow, fast)]
    fits.append(_by_kind(curves, calendar, end, target, weather, slow["blocks"]))
    return evidence, fits


def _rate(gap, positive):
    if not positive:
        return ZERO
    return max(-CAP, min(CAP, gap/(2*positive))).quantize(Decimal("1e-12"), rounding=ROUND_DOWN)


def _signal(low, high, base, positive, slow, fast, supported):
    """A direction describes candidate bias, so the proposed correction has the opposite sign."""
    lo, hi = sorted((slow, fast))
    bias = "high" if hi < low else "low" if lo > high else "none"
    gap = min(hi-base, ZERO) + max(lo-base, ZERO)
    if not supported:
        bias, gap = "unsupported", ZERO
    outside = gap if (bias == "high" and gap < 0) or (bias == "low" and gap > 0) else ZERO
    rates = dict(zip(SHIFTS, (_rate(outside, positive), _rate(gap, positive),
                               _rate(slow-base, positive) if supported else ZERO), strict=True))
    return {"lower_mwh": str(low), "upper_mwh": str(high), "anchor_mwh": str(base),
            "positive_mwh": str(positive), "slow_mwh": str(slow), "fast_mwh": str(fast), "bias": bias}, rates


def extend(trial, day, end, target, calendar, history, valid, observed, audit, options):
    """Freeze decisions and bounded per-user curves without access to the settlement scoring subset."""
    report = {"version": VERSION, "action": "diagnostic_only", "load_through": str(end),
              "status": "unavailable", "blocks": []}
    trial["common_bias"] = report
    if trial["status"] != "trial":
        return
    if not options or not end < day or any(d > end for ds in options for d in ds):
        raise ValueError("共同偏差试验需要交付前可用的同名单参考组合")
    variants = trial["variants"]
    source = variants["keep_alert"]
    base = source["predictions"]
    if not base or any(len(row) != 24 for row in (*base.values(), *options.values())):
        raise ValueError("共同偏差试验需要完整的 24 小时组合曲线")
    forecast = {"blocks": [b["target_c"] for b in trial["downside"]["blocks"]]}
    if len(forecast["blocks"]) != 4 or not all(map(isfinite, forecast["blocks"])):
        raise ValueError("共同偏差试验需要四段有效预报")
    with localcontext() as ctx:
        ctx.prec = 90
        anchor = {u: list(map(Decimal, row)) for u, row in base.items()}
        evidence, fits = _fit(end, target, calendar, history, valid, observed, audit["weights"], forecast, anchor)
        report.update(evidence, status="assessed" if fits else "insufficient_history", options=len(options))
        proposals = dict.fromkeys(VARIANTS, base)
        if fits:
            for h in (*range(0, 24, WIDTH), None):
                span = slice(h, h+WIDTH) if h is not None else slice(None)
                amounts = [sum(row[span]) for row in options.values()]
                net = sum(sum(row[span]) for row in anchor.values())
                positive = sum(x for row in anchor.values() for x in row[span] if x > 0)
                weather = evidence["weather"]
                supported = all(b["used"] for b in weather) if h is None else weather[h//WIDTH]["used"]
                row, rates = _signal(min(amounts), max(amounts), net, positive,
                                     sum(fits[0][span]), sum(fits[1][span]), supported)
                level = sum(fits[2][span])
                row["kind_mwh"] = str(level)
                row["kind_bias"] = ("unsupported" if not supported else "high" if level < min(amounts)
                                    else "low" if level > max(amounts) else "none")
                if h is None:
                    report["day"] = row
                    continue
                rates["kind_shift"] = _rate(level-net, positive) if supported else ZERO
                rates["kind_protected"] = ZERO if trial["downside"]["cold"] else rates["kind_shift"]
                report["blocks"].append({**row, "start": h, "rates": {k: str(v) for k, v in rates.items()}})
                for key, rate in rates.items():
                    if not rate:
                        continue
                    if proposals[key] is base:
                        proposals[key] = {u: list(v) for u, v in base.items()}
                    for u, values in anchor.items():
                        for i in range(h, h+WIDTH):
                            if values[i] > 0:
                                proposals[key][u][i] = format(values[i]*(1+rate), "f")
        for k, curves in proposals.items():
            n = len(similar_marginal._changes(base, curves)) if curves is not base else 0
            variants[k] = {"status": "changed" if n else "unchanged", "anchor": source["anchor"],
                           "changes": {"users_vs_keep_alert": n}, "predictions": curves}
