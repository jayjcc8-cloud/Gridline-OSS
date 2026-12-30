"""Opt-in cooling corrections beyond the same-kind reference temperature range."""

from decimal import ROUND_DOWN, Decimal, localcontext
from math import fsum

from . import adaptive, similar_marginal, similar_profile
from .load_patterns import DAY

VERSION = "reference_cooling_v1"
DROPS = ("fixed_drop", "fitted_drop", "validated_drop", "user_drop")
LOCAL = ("local_drop", "bounded_drop")
VARIANTS = ("cold_anchor", *DROPS, *LOCAL)
COOLING_C = 24


def _slope(pairs):
    spread = fsum(x*x for _, x, _ in pairs)
    if len(pairs) < 12 or spread < 16:
        return None
    return max(0., fsum(x*y for _, x, y in pairs)/(16+spread))


def response(pairs, gap):
    """Score the last ten weekly changes using only pairs settled at each origin."""
    beta = _slope(pairs)
    gain = None
    if beta and len(pairs) >= 22:
        errors = []
        for d, x, y in pairs[-10:]:
            slope = _slope([p for p in pairs if p[0] <= d-gap])
            if slope is None:
                break
            errors.append(abs(y-slope*x))
        base = fsum(abs(y) for _, _, y in pairs[-10:])
        if len(errors) == 10 and base:
            gain = 1-fsum(errors)/base
    return {"pairs": len(pairs), "slope": beta, "gain": gain, "passed": gain is not None and gain >= .05}


def _responses(raw, calendar, temperatures, start, gap, *, previous_end=None):
    # Pair on the intersection of valid users, including signed net energy in portfolio totals.
    totals = []
    individual = {u: [] for u in raw}
    energy = {u: {d: fsum(row[start:start+6]) for d, row in days.items()} for u, days in raw.items()}
    for a, b in adaptive.weekly_dates(temperatures, calendar, temperatures):
        x = temperatures[b]-temperatures[a]
        matched = [(u, e[a], e[b]) for u, e in energy.items() if a in e and b in e]
        for u, left, right in matched:
            if min(left, right) > 0:
                individual[u].append((b, x, 2*(right-left)/(right+left)))
        if len(matched) >= .95*len(raw):
            left = fsum(v for _, v, _ in matched)
            right = fsum(v for _, _, v in matched)
            if min(left, right) > 0:
                totals.append((b, x, 2*(right-left)/(right+left)))
    fit = response(totals, gap)
    if previous_end is not None:
        # Hold the forecast roster fixed and recheck with one fewer day of labels.
        older = [pair for pair in totals if pair[0] <= previous_end]
        fit["earlier"] = {"end": previous_end, **response(older, gap+DAY)}
    return fit, {u: response(pairs, gap) for u, pairs in individual.items()}


def _reduce(curves, start, rates):
    reduction = Decimal(0)
    for u, row in curves.items():
        rate = Decimal(str(rates[u]))
        if rate:
            for h in range(start, start+6):
                value = Decimal(row[h])
                if value > 0:
                    delta = value*rate
                    row[h] = format(value-delta, "f")
                    reduction += delta
    return str(reduction)


def _local(prior, fixed, local, bounded, start):
    """Limit the whole switch plus correction on the full forecast roster, before scoring."""
    span = slice(start, start+6)
    before, after = (sum(Decimal(x) for row in curves.values() for x in row[span]) for curves in (prior, fixed))
    weight = Decimal(0)
    if 0 < after < before:
        weight = min(Decimal(1), Decimal(".05")*before/(before-after)).quantize(Decimal("1e-12"), rounding=ROUND_DOWN)
    for u in prior:
        local[u][span] = fixed[u][span]
        if weight:
            bounded[u][span] = [format(Decimal(a)+weight*(Decimal(b)-Decimal(a)), "f")
                                for a, b in zip(prior[u][span], fixed[u][span], strict=True)]
    return {"prior_mwh": str(before), "proposal_mwh": str(after), "weight": str(weight)}


def extend(trial, day, end, audit, history, valid, calendar, observed, *, check_previous=False):
    """Compare corrections on a frozen cold-switch policy. Keep default forecasts untouched."""
    if end >= day:
        raise ValueError("修正试验须使用交付日前的历史负荷")
    variants, info = trial["variants"], trial["downside"]
    source = "low_day" if info["cold"] else "period_alert"
    prior = variants["period_alert"]["predictions"]
    base = variants[source]["predictions"]
    if not prior or prior.keys() != base.keys():
        raise ValueError("降温修正要求分时方案和低量日的预测名单完全相同")
    blocks = []
    trial["extrapolation"] = {"version": VERSION, "source": source, "blocks": blocks}
    proposals = dict.fromkeys(VARIANTS, base)
    with localcontext() as ctx:
        ctx.prec = 90
        if info["cold"]:
            weights = audit["weights"]
            raw = {u: similar_profile.raw_history(history, valid, u, end) if u in valid else {} for u in base}
            for k in LOCAL:
                proposals[k] = {u: list(row) for u, row in prior.items()}
            for k in DROPS:
                proposals[k] = {u: list(row) for u, row in base.items()}
            for i, block in enumerate(info["blocks"]):
                if not block["below"]:
                    continue
                start = block["start"]
                distance = min(3., max(0., block["minimum_c"]-max(COOLING_C, block["target_c"])))
                temperatures = {d: max(COOLING_C, fsum(w*observed[c][d][i] for c, w in weights.items()))
                                for d in calendar if d <= end and all(d in observed.get(c, {}) for c in weights)}
                fit, users = _responses(raw, calendar, temperatures, start, day-end,
                                        previous_end=end-DAY if check_previous else None)
                rate = min(.05, (fit["slope"] or 0)*distance)
                rates = {"fixed_drop": dict.fromkeys(base, .03), "fitted_drop": dict.fromkeys(base, rate),
                         "validated_drop": dict.fromkeys(base, rate if fit["passed"] else 0),
                         "user_drop": {u: min(.10, f["slope"]*distance) if f["passed"] else 0
                                       for u, f in users.items()}}
                amounts = {k: _reduce(proposals[k], start, values) for k, values in rates.items()}
                limit = _local(prior, proposals["fixed_drop"], proposals["local_drop"], proposals["bounded_drop"], start)
                blocks.append({"start": start, "limit": limit, "distance_c": distance, **fit, "fitted_rate": rate,
                               "passed_users": sum(f["passed"] for f in users.values()), "reduction_mwh": amounts})
        for k, curves in proposals.items():
            compare_prior = k == "cold_anchor" or k in LOCAL
            target = prior if compare_prior else base
            n = len(similar_marginal._changes(target, curves)) if target is not curves else 0
            comparison = "users_vs_period_alert" if compare_prior else "users_vs_cold_anchor"
            variants[k] = {"status": "changed" if n else "unchanged", "anchor": variants[source]["anchor"],
                           "changes": {comparison: n}, "predictions": curves}
