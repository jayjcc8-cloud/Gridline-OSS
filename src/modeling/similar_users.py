"""Optional within-pair reweighting. No new reference days, imputations or target labels."""

from collections import Counter, defaultdict
from decimal import Decimal, localcontext

from ..amounts import exact_sum
from . import adaptive, predictability, similar_consistency, similar_decision, synchrony
from .load_patterns import DAY

VERSION = "shared_day_user_weights_v1"
STEP = 10
BLOCKS = range(4)


def scale_evidence(curves, calendar, refs, day, end):
    """Check each state against recent independent days. A matching level does not prove production."""
    dates = sorted((d for d in curves if end-14*DAY < d <= end and d not in refs
                    and calendar[d] == calendar[refs[0]]), reverse=True)[:3]
    info = {"checks": [{"day": str(d), "mwh": str(sum(curves[d]))} for d in dates]}
    if (day-end).days > similar_decision.MAX_GAP_DAYS:
        return "stale", 0, info
    if len(dates) < 3 or (end-dates[0]).days > 2:
        return "sparse", 0, info
    if any(min(curves[d]) < 0 for d in dates):
        return "signed", 0, info
    for sign, d in zip((1, -1), refs, strict=True):
        value = sum(curves[d])
        if value > 0 and all(5*abs(sum(curves[t])-value) <= value for t in dates):
            return "level_support", sign, info
    return "mixed", 0, info


def weather_evidence(curves, calendar, refs, observed, forecast):
    if not forecast or any(d not in observed for d in refs):
        return "missing_weather", [0]*4, {}
    # Neither reference contributes to the weekly response test.
    samples = {d: list(map(float, y)) for d, y in curves.items() if d not in refs and min(y) >= 0}
    weeks = adaptive.weekly_dates(samples, calendar, observed)
    evidence = {"weekly_count": len(weeks), "blocks": []}
    if len(weeks) < 22:
        return "short_history", [0]*4, evidence
    directions = []
    for i in BLOCKS:
        t = forecast["blocks"][i]
        a, b = (observed[d][i] for d in refs)
        sl = slice(6*i, 6*i+6)
        diff = sum(curves[refs[0]][sl])-sum(curves[refs[1]][sl])
        support = [observed[d][i] for w in weeks for d in w]
        lo, hi = min(support), max(support)
        pairs, gain = adaptive.weekly_response(samples, observed, weeks, i)
        slope = adaptive._slope(pairs, t)
        if gain is None or gain < .05 or slope <= 0:
            why = "weak_response"
        elif hi-lo < 4 or not lo <= t <= hi:
            why = "outside_support"
        elif abs(abs(a-t)-abs(b-t)) < 1:
            why = "similar_weather"
        elif (a-b)*float(diff) <= 0:
            why = "direction_conflict"
        else:
            why = "closer_first" if abs(a-t) < abs(b-t) else "closer_second"
        directions.append({"closer_first": 1, "closer_second": -1}.get(why, 0))
        evidence["blocks"].append({"start": i*6, "reason": why, "gain": gain, "slope": slope, "target": t,
                                   "first": a, "second": b, "low": lo, "high": hi})
    return ("thermal" if any(directions) else "weak_weather"), directions, evidence


def classify(curves, calendar, refs, day, end, city, observed, issued):
    weekly = predictability.weekly(curves, calendar, day, end, calendar[refs[0]])
    a, b = (curves[d] for d in refs)
    small, large = sorted((sum(map(abs, a)), sum(map(abs, b))))
    info = {"city": city, "band": weekly["band"], "weeks": weekly["n"],
            "weekly_pct": str(weekly["pct"]) if weekly["pct"] is not None else None,
            "reference_mwh": [str(sum(y)) for y in (a, b)]}
    shifts = [0]*4
    if min(a) < 0 or min(b) < 0:
        reason = "signed"
    elif large and large >= similar_consistency.SCALE_FACTOR*small:
        reason, sign, evidence = scale_evidence(curves, calendar, refs, day, end)
        info.update(evidence)
        shifts = [sign]*4
    elif weekly["band"] != "medium":
        reason = weekly["band"]
    else:
        reason, shifts, evidence = weather_evidence(curves, calendar, refs, observed.get(city, {}),
                                                     issued.get(city, {}).get(day))
        info.update(evidence)
    return {**info, "reason": reason, "first_pct": [50+STEP*v for v in shifts]}


def damp(rows, samples):
    """Halve proposed moves when the same group moves predominantly in one direction."""
    groups = defaultdict(list)
    for u, row in rows.items():
        for i, w in enumerate(row.get("first_pct", ())):
            if w != 50:
                groups[row["reason"], row["city"], i].append(u)
    audit = []
    for (reason, city, i), users in groups.items():
        sl = slice(6*i, 6*i+6)
        moves = [(sum(samples[u][0][sl])-sum(samples[u][1][sl]))*(rows[u]["first_pct"][i]-50)/100
                 for u in users]
        vote = synchrony.vote(moves)
        if vote["vote"]:
            for u in users:
                rows[u]["first_pct"][i] = (50+rows[u]["first_pct"][i])//2
        audit.append({"city": city, "reason": reason, "start": 6*i, **vote})
    return audit


def forecast(choice, history, valid, quarantine, calendar, day, end, cities, observed, issued):
    refs = choice["reference_dates"]
    base = choice["predictions"]
    rows, samples = {}, {}
    if (len(refs) not in (1, 2) or len(set(refs)) != len(refs) or any(d > end or d in quarantine for d in refs)
            or base.keys() | choice["missing"].keys() != valid.keys() or base.keys() & choice["missing"].keys()
            or not choice["sample_fallbacks"].keys() <= base.keys()):
        raise ValueError("差异化选日需要同一名单和已到件的共享参考日")
    for u in sorted(valid):
        if u in choice["missing"]:
            rows[u] = {"reason": "missing"}
        elif u in choice["sample_fallbacks"]:
            rows[u] = {"reason": "fallback"}
        elif len(refs) == 1:
            rows[u] = {"reason": "single"}
        else:
            curves = {d: history[u][d]["amounts"] for d in sorted(valid[u]-quarantine) if d <= end}
            a, b = samples[u] = [curves[d] for d in refs]
            if len(a) != 24 or [(x+y)/2 for x, y in zip(a, b, strict=True)] != list(map(Decimal, base[u])):
                raise ValueError("直接覆盖户的原等权曲线无法复现")
            rows[u] = classify(curves, calendar, refs, day, end, cities[u], observed, issued)
    votes = damp(rows, samples)
    predictions = dict(base)
    with localcontext() as ctx:
        ctx.prec = 60
        for u, (a, b) in samples.items():
            weights = rows[u]["first_pct"]
            if any(w != 50 for w in weights):
                predictions[u] = list(base[u])
                for h in range(24):
                    w = weights[h//6]
                    if w != 50:
                        predictions[u][h] = format((a[h]*w+b[h]*(100-w))/100, "f")
    subtotal = [exact_sum(col) for col in zip(*predictions.values(), strict=True)]
    return {"version": VERSION, "counts": dict(Counter(r["reason"] for r in rows.values())),
            "users": rows, "votes": votes, "predictions": predictions, "subtotal_hours": subtotal}
