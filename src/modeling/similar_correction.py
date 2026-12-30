"""Shadow corrections to the original shared dates. Never select or fill another day."""

from collections import Counter
from decimal import ROUND_DOWN, Decimal, localcontext
from math import fsum
from statistics import median

from . import (
    adaptive,
    portfolio_guard,
    similar_consistency,
    similar_decision,
    similar_stability,
    synchrony,
)
from .load_patterns import DAY

VERSION = "shared_reference_correction_v2"
USER_LIMIT = Decimal(".10")
PORTFOLIO_LIMIT = Decimal(".01")


def _thermal(curves, observed, weeks, i, temperatures, target, gap):
    if len(weeks) < 22:
        return {"reason": "short_history"}
    values = [observed[d][i] for week in weeks for d in week]
    lo, hi = min(values), max(values)
    if hi-lo < 4 or min(*temperatures, target) < lo or max(*temperatures, target) > hi:
        return {"reason": "outside_support"}
    pairs, gain = adaptive.weekly_response(curves, observed, weeks, i, gap=gap)
    if gain is None or gain < .05:
        return {"reason": "weak_response"}
    # Two different reference temperatures can lie on different parts of the response curve.
    slopes = [adaptive._slope(pairs, (t+target)/2) for t in temperatures]
    if min(slopes) <= 0:
        return {"reason": "nonpositive_slope"}
    change = fsum(s*(target-t) for s, t in zip(slopes, temperatures, strict=True))/len(slopes)
    return {"reason": "thermal", "request_mwh": str(change), "gain": gain, "slopes": slopes,
            "pairs": len(weeks), "low": lo, "high": hi}


def _level(curves, calendar, observed, refs, i, temperatures, target, end, amount):
    dates = sorted((d for d in curves if max(refs) < d <= end and d > end-14*DAY
                    and calendar[d] == calendar[refs[0]] and d in observed
                    and max(abs(observed[d][i]-t) for t in [target, *temperatures]) <= 1),
                   reverse=True)[:3]
    if len(dates) < 3 or (end-dates[0]).days > 2:
        return {"reason": "no_recent_match"}
    amounts = [sum(curves[d][6*i:6*i+6]) for d in dates]
    if min(amounts) <= 0 or not (min(amounts) > amount or max(amounts) < amount):
        return {"reason": "mixed_level"}
    if max([amount, *amounts]) >= similar_consistency.SCALE_FACTOR*min([amount, *amounts]):
        return {"reason": "scale_shift"}
    return {"reason": "level", "request_mwh": str(median(amounts)-amount),
            "days": dates, "amounts_mwh": list(map(str, amounts))}


def _user(base, refs, history, valid, calendar, day, end, observed, forecast):
    if not forecast or any(d not in observed for d in refs):
        return "missing_weather", []
    curves = {d: history[d]["amounts"] for d in valid if d <= end
              and history[d].get("source_record_status", "VALID") == "VALID"
              and not history[d].get("sample_changes") and min(history[d]["amounts"]) >= 0}
    if not all(d in curves for d in refs):
        return "invalid_reference", []
    if [sum(col)/len(refs) for col in zip(*(curves[d] for d in refs), strict=True)] != base:
        raise ValueError("参考日修正无法复现共享等权基准")
    amounts = [sum(curves.pop(d)) for d in refs]
    if max(amounts) >= similar_consistency.SCALE_FACTOR*min(amounts):
        return "scale_shift", []
    weeks = adaptive.weekly_dates(curves, calendar, observed)
    samples = {d: list(map(float, values)) for d, values in curves.items()}
    blocks = []
    for i in range(4):
        total = sum(base[6*i:6*i+6])
        t = forecast["blocks"][i]
        temps = [observed[d][i] for d in refs]
        if not total:
            row = {"reason": "zero_block"}
        elif max(abs(t-x) for x in temps) >= 1:
            row = _thermal(samples, observed, weeks, i, temps, t, (day-end).days)
        else:
            row = _level(curves, calendar, observed, refs, i, temps, t, end, total)
        if "request_mwh" in row:
            ratio = Decimal(row["request_mwh"])/total
            row.update(reference_c=temps, target_c=t, base_mwh=str(total),
                       ratio=str(max(-USER_LIMIT, min(USER_LIMIT, ratio))))
        blocks.append(row)
    return None, blocks


def _limit(base, rows, i):
    """Use one multiplier per block, preserving shape and bounding gross moves even under cancellation."""
    start = 6*i
    ratios = {u: Decimal(row["ratio"]) for u, row in rows.items()}
    votes = {}
    for cause in ("level", "thermal"):
        moves = [ratios[u]*Decimal(row["base_mwh"]) for u, row in rows.items() if row["reason"] == cause]
        votes[cause] = synchrony.vote(moves)
    for u, row in rows.items():
        if votes[row["reason"]]["vote"]:
            ratios[u] /= 2
    scale = Decimal(1)
    for h in range(start, start+6):
        gross = sum(abs(base[u][h]*v) for u, v in ratios.items())
        if gross:
            scale = min(scale, PORTFOLIO_LIMIT*abs(sum(y[h] for y in base.values()))/gross)
    for u, ratio in ratios.items():
        rows[u]["delta_mwh"] = [str((value*ratio*scale).quantize(portfolio_guard.GRID, rounding=ROUND_DOWN))
                                for value in base[u][start:start+6]]
    return {"start": start, "votes": votes, "scale": str(scale), "users": rows}


def _estimate(choice, history, valid, quarantine, calendar, day, end, cities, observed, issued, disputed):
    refs = choice["reference_dates"]
    result = {"version": VERSION, "action": "manual_review", "original_dates": refs,
              "last": end, "gap_days": (day-end).days, "user_limit": str(USER_LIMIT),
              "portfolio_limit": str(PORTFOLIO_LIMIT)}
    if not end < day <= end+similar_decision.MAX_GAP_DAYS*DAY:
        return {**result, "status": "unavailable", "reason": "最后结算日至交付日间隔不在一至七天内"}
    if (len(refs) not in (1, 2) or len(set(refs)) != len(refs)
            or any(d > end or d in quarantine for d in refs) or len({calendar[d] for d in refs}) != 1):
        raise ValueError("修正要求同日型、已到件且未隔离的原始参考日")
    with localcontext() as ctx:
        ctx.prec = 60
        base = {u: list(map(Decimal, y)) for u, y in choice["predictions"].items()}
        skips = Counter()
        proposed = [{} for _ in range(4)]
        counts = Counter()
        for u, curve in base.items():
            if u in choice["sample_fallbacks"] or u in disputed:
                skips["fallback" if u in choice["sample_fallbacks"] else "disputed"] += 1
                continue
            city = cities[u]
            skip, blocks = _user(curve, refs, history[u], valid[u]-quarantine, calendar, day, end,
                                 observed.get(city, {}), issued.get(city, {}).get(day))
            if skip:
                skips[skip] += 1
                continue
            for i, row in enumerate(blocks):
                counts[row["reason"]] += 1
                if "ratio" in row:
                    proposed[i][u] = row
        blocks = [_limit(base, rows, i) for i, rows in enumerate(proposed)]
    return {**result, "status": "trial", "blocks": blocks, "skipped_users": dict(skips),
            "missing_users": len(choice["missing"]), "block_counts": dict(counts)}


def _sensitivity(center, cold, warm):
    """Judge the whole block on the as-of roster. Never recompute the gate on a scoring subset."""
    def net(block):
        return [sum((Decimal(r["delta_mwh"][i]) for r in block["users"].values()), Decimal(0))
                for i in range(6)]

    mid, low, high = map(net, (center, cold, warm))
    active = {i for r in center["users"].values() for i, v in enumerate(r["delta_mwh"]) if Decimal(v)}
    conflict = [center["start"]+i for i in sorted(active) if mid[i]*low[i] <= 0 or mid[i]*high[i] <= 0]
    return {"status": "unchanged" if not active else "hold" if conflict else "review",
            "conflict_hours": conflict, "net_mwh": list(map(str, mid)),
            "minus_one_mwh": list(map(str, low)), "plus_one_mwh": list(map(str, high))}


def evaluate(choice, history, valid, quarantine, calendar, day, end, cities, observed, issued, disputed):
    def estimate(weather):
        return _estimate(choice, history, valid, quarantine, calendar, day, end, cities, observed, weather, disputed)

    result = estimate(issued)
    if result["status"] == "trial":
        cold, warm = (estimate(similar_stability.shift(issued, day, n)) for n in (-1, 1))
        for block, low, high in zip(result["blocks"], cold["blocks"], warm["blocks"], strict=True):
            block["sensitivity"] = _sensitivity(block, low, high)
        result["message"] = "仅试算筛选前原选日的变化量。预报上下浮动 1℃ 时方向不稳的时段保留原值，其余仅供复核"
    return result
