"""Six-hour temperature stress tests. Only the diagnostic decomposition accepts hindsight data."""

from collections import Counter
from decimal import Decimal, Inexact, localcontext
from itertools import combinations, product

from . import similar_decision, similar_temperature


def selector(audit, history):
    """Change only the target temperature. Retain the cutoff ranking terms and city weights."""
    rows = similar_decision.ordered(audit["candidates"])
    if not rows or not audit["weather_used"]:
        raise ValueError("未使用气温排序，不能进行气温分段试验")
    weights = audit["weights"]

    def select(target):
        if weights.keys() != target.keys() or any(len(v) != 4 for v in target.values()):
            raise ValueError("情景须覆盖原排序城市和四个六小时时段")
        ranked = similar_temperature.rank_target(rows, weights, history, target)
        return tuple(sorted(similar_decision.selected(ranked), reverse=True))

    return select


def _distances(curves, counts, original, options):
    """Measure exposure against the original forecast and distances between choices."""
    with localcontext() as ctx:
        ctx.prec = 80
        ctx.traps[Inexact] = True
        data = {key: {u: tuple(map(Decimal, y)) for u, y in p.items()} for key, p in curves.items()}
        if any(len(y) != 24 or not all(x.is_finite() for x in y) for p in data.values() for y in p.values()):
            raise ValueError("每户需要完整的 24 个有限分时预测值")
        totals = {k: tuple(map(sum, zip(*v.values(), strict=True))) for k, v in data.items()}
        scores = {k: [Decimal(0), Decimal(0)] for k in curves}
        distances = {k: {k: (Decimal(0), Decimal(0))} for k in curves}

        def distance(a, b):
            return sum(abs(x-y) for x, y in zip(a, b, strict=True))

        for a, b in combinations(curves, 2):
            gross = sum(distance(data[a][u], data[b][u]) for u in data[a])
            portfolio = distance(totals[a], totals[b])
            for left, right in ((a, b), (b, a)):
                distances[left][right] = portfolio, gross
                scores[left][0] += counts[right]*portfolio
                scores[left][1] += counts[right]*gross
        for k, (portfolio, gross) in scores.items():
            delta = [x-y for x, y in zip(totals[k], totals[original], strict=True)]
            hour = max(range(24), key=lambda i: abs(delta[i]))
            p, g = distances[original][k]
            options[k].update(portfolio_sum_mwh=str(portfolio), gross_sum_mwh=str(gross),
                              from_original_mwh=str(p), from_original_gross_mwh=str(g),
                              peak_hour=hour if p else None, peak_change_mwh=str(delta[hour]))
        scale = sum(map(abs, totals[original]))
        p, g = scores[original]
        status = "portfolio" if p else "offsetting" if g else "unchanged"
        exposure = {"status": status if scale else "zero_base", "base_abs_mwh": str(scale),
                    "portfolio_sum_mwh": str(p), "gross_sum_mwh": str(g),
                    "max_mwh": str(max(pair[0] for pair in distances[original].values()))}
        return scores, distances, exposure


def _support(held, distances, original, medoid, mode):
    """Each slice holds one block at the issued temperature, leaving 27 scenarios."""
    with localcontext() as ctx:
        ctx.prec = 80
        ctx.traps[Inexact] = True
        slices = []
        supported = True
        for i, counts in enumerate(held):
            p, g = (sum(n*(distances[original][k][j]-distances[medoid][k][j])
                        for k, n in counts.items()) for j in (0, 1))
            supported = supported and p > 0 and g > 0
            slices.append({"start": i*6, "portfolio_saved_mwh": str(p), "gross_saved_mwh": str(g)})
        agree = original != medoid == mode
        return {"agreement": agree, "block_support": supported, "joint_support": agree and supported,
                "held": slices}


def evaluate(target, select, forecast, base):
    """Cutoff-only trial. Do not give this function realized weather, labels or a scoring subset."""
    original = tuple(sorted(base["reference_dates"], reverse=True))
    if select(target) != original or not base["predictions"]:
        raise ValueError("原气温不能复现参考日或没有可比较的预测户")
    counts = Counter()
    held = [Counter() for _ in range(4)]
    uniform, single = set(), set()
    examples = {}
    for shifts in product((-1, 0, 1), repeat=4):
        refs = select({c: [x+y for x, y in zip(blocks, shifts, strict=True)] for c, blocks in target.items()})
        counts[refs] += 1
        for i, shift in enumerate(shifts):
            if not shift:
                held[i][refs] += 1
        if refs not in examples or shifts.count(0) > examples[refs].count(0):
            examples[refs] = shifts
        if len(set(shifts)) == 1:
            uniform.add(refs)
        if shifts.count(0) >= 3:
            single.add(refs)

    curves = {k: base["predictions"] if k == original else forecast(k) for k in counts}
    users = curves[original].keys()
    options = {k: {"dates": k, "count": n, "example_c": examples[k],
                   "lost": len(users-curves[k].keys()), "gained": len(curves[k].keys()-users),
                   "uniform": k in uniform, "one_block": k in single} for k, n in counts.items()}
    result = {"original": original, "mode": original, "medoid": original, "options": list(options.values()),
              "changed": 81-counts[original], "coverage_changes": sum(
                  counts[k] for k in counts if curves[k].keys() != users)}
    if result["coverage_changes"]:
        return {**result, "status": "coverage", "exposure": {"status": "coverage"}}
    scores, distances, exposure = _distances(curves, counts, original, options)
    result["exposure"] = exposure
    if exposure["status"] == "zero_base":
        return {**result, "status": "zero_base"}
    leaders = [k for k, n in counts.items() if n == max(counts.values())]
    if len(leaders) == 1:
        result["mode"] = leaders[0]
    admissible = [k for k, (p, g) in scores.items() if p < scores[original][0] and g < scores[original][1]]
    if admissible:
        result["medoid"] = min(admissible, key=lambda k: (scores[k], -counts[k], k))
    result["intervention"] = _support(held, distances, original, result["medoid"], result["mode"])
    return {**result, "status": "trial"}


def preview(day, audit, history, issued, base, forecast):
    """Attach scenario evidence to the optional weather inspection, never to the decision."""
    detail = {"action": "diagnostic_only", "offsets_c": [-1, 0, 1], "block_starts": [0, 6, 12, 18]}
    if not audit["weather_used"] or not base["predictions"]:
        return {**detail, "status": "unavailable"}
    target = {c: issued[c][day]["blocks"] for c in audit["weights"]}
    return {**detail, **evaluate(target, selector(audit, history), forecast, base)}


def diagnostic_paths(target, observed, select):
    """All subsets of the four realized blocks. Never feed the result to a forecast."""
    if target.keys() != observed.keys() or any(len(v) != 4 for v in (*target.values(), *observed.values())):
        raise ValueError("事后气温须对应全部原城市及四个六小时时段")
    return [select({c: [observed[c][i] if mask & (1 << i) else x for i, x in enumerate(blocks)]
                    for c, blocks in target.items()}) for mask in range(16)]


def contributions(paths, errors):
    """Return the exact sum of marginal error reductions over all 24 replacement orders."""
    if len(paths) != 16 or any(k not in errors for k in paths):
        raise ValueError("必须在固定名单上完整核验 16 种分段组合")
    with localcontext() as ctx:
        ctx.prec = 80
        ctx.traps[Inexact] = True
        values = [Decimal(errors[k]) for k in paths]
        # With s predecessors the given edge occurs s! * (3-s)! times.
        counts = (6, 2, 2, 6)
        return [sum(counts[i.bit_count()]*(values[i]-values[i | bit]) for i in range(16) if not i & bit)
                for bit in (1, 2, 4, 8)]


def _bounds(paths, curves, actual):
    """Extrema of each block attribution. For an unknown hour every kink is a prediction."""
    def at_hour(h, y):
        return contributions(paths, {k: abs(v[h]-y) for k, v in curves.items()})

    if actual is not None:
        errors = {k: sum(abs(x-Decimal(y)) for x, y in zip(v, actual, strict=True)) for k, v in curves.items()}
        return [(n, n) for n in contributions(paths, errors)]
    limits = [(Decimal(0), Decimal(0))]*4
    for h in range(24):
        knots = {v[h] for v in curves.values()}
        # Outside the outermost predictions all absolute-error differences are constant.
        values = zip(*(at_hour(h, y) for y in knots), strict=True)
        limits = [(a+min(v), b+max(v)) for (a, b), v in zip(limits, values, strict=True)]
    return limits


def attribute(paths, forecasts, actual, issues):
    """Bound the effects on a fixed cohort. Each missing reading is shared across all paths."""
    users = actual.keys() | issues.keys()
    if not users or actual.keys() & issues.keys() or len(paths) != 16 or set(paths) != forecasts.keys():
        raise ValueError("气温归因需要全部分段方案和不重复的实绩、缺项名单")
    lost = set.union(*(users-p.keys() for p in forecasts.values()))
    if lost:
        return {"status": "coverage", "lost_users": len(lost)}
    with localcontext() as ctx:
        ctx.prec = 80
        ctx.traps[Inexact] = True
        totals = {k: [Decimal(0)]*24 for k in forecasts}
        gross = [(Decimal(0), Decimal(0))]*4
        for u in sorted(users):
            curves = {k: tuple(map(Decimal, p[u])) for k, p in forecasts.items()}
            for k, curve in curves.items():
                totals[k] = [a+b for a, b in zip(totals[k], curve, strict=True)]
            local = _bounds(paths, curves, actual.get(u))
            gross = [(a+c, b+d) for (a, b), (c, d) in zip(gross, local, strict=True)]
        measured = None if issues else [sum(hour) for hour in zip(*actual.values(), strict=True)]
        portfolio = _bounds(paths, totals, measured)
    return {"status": "bounded" if issues else "complete", "orders": 24,
            "blocks": [{"start": 6*i, "portfolio_sum_mwh": p, "gross_sum_mwh": g}
                       for i, (p, g) in enumerate(zip(portfolio, gross, strict=True))]}
