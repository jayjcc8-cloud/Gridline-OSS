"""Bounded six-hour adjustment weights, fitted only on G's common historical panel."""

from decimal import Decimal
from itertools import product

from . import similar_marginal as marginal

VERSION = "class_amplitude_v1"
VARIANTS = ("group_scale", "portfolio_scale", "robust_scale")
GRID = (4, 3, 2, 1, 0)
WIDTH = 6


def _losses(errors, delta):
    return [sum(abs(e+x) for e, x in zip(row, delta, strict=True)) for row in errors]


def _robust(gains):
    return 4*sum(x > 0 for x in gains) >= 3*len(gains) and sum(gains) > max(gains)


def _block(own, portfolio, changes):
    """Compare all three objectives on the same feasible grid. G is always admissible."""
    keys = sorted(changes)
    full = (4,)*len(keys)
    moves, costs = {}, {}
    for k in keys:
        moves[k] = {q: [x*q/4 for x in changes[k]] for q in GRID}
        costs[k] = {q: sum(_losses(own[k], v)) for q, v in moves[k].items()}

    def losses(weights):
        delta = marginal._sum([moves[k][q] for k, q in zip(keys, weights, strict=True)])
        return _losses(portfolio, delta)

    original = losses(full)
    independent = tuple(min(GRID, key=costs[k].get) for k in keys)
    best = robust = full
    best_gain = robust_gain = (Decimal(0), sum(full), full)
    allowed = [[q for q in GRID if costs[k][q] <= costs[k][4]] for k in keys]
    for weights in product(*allowed):
        gains = marginal._diff(original, losses(weights))
        rank = sum(gains), sum(weights), weights
        if rank > best_gain:
            best, best_gain = weights, rank
        if rank > robust_gain and _robust(gains):
            robust, robust_gain = weights, rank
    rows = {}
    for method, weights in zip(VARIANTS, (independent, best, robust), strict=True):
        gains = marginal._diff(original, losses(weights))
        rows[method] = {"weights": {k: q/4 for k, q in zip(keys, weights, strict=True)},
                        "better": sum(x > 0 for x in gains), "gain_mwh": str(sum(gains)),
                        "without_best_mwh": str(sum(gains)-max(gains))}
    return rows


def _blend(base, guarded, weights):
    values = []
    for h, (x, y) in enumerate(zip(base, guarded, strict=True)):
        w = weights[h//WIDTH]
        if w == 1:
            values.append(y)
        elif w == 0 or Decimal(x) == Decimal(y):
            values.append(x)
        else:
            values.append(format(Decimal(x)+Decimal(w)*(Decimal(y)-Decimal(x)), "f"))
    if marginal._curve(values) == marginal._curve(base):
        return base
    if marginal._curve(values) == marginal._curve(guarded):
        return guarded
    return values


def fit(base, guarded, labels, moves, errors, portfolio, dates):
    """Called in the same precision context as G. Empty moves require no scenario fit."""
    audit = {"version": VERSION, "dates": dates, "blocks": [], "status": "no_adjustments"}
    if not moves:
        return dict.fromkeys(VARIANTS, guarded), audit
    keys = sorted({labels[u] for u in moves})
    if len(keys) > 3 or len(portfolio) != len(dates) or not portfolio:
        raise ValueError("调幅需要原分类检查的分组和完整场景")
    deltas = {k: marginal._sum([v for u, v in moves.items() if labels[u] == k]) for k in keys}
    for start in range(0, 24, WIDTH):
        span = slice(start, start+WIDTH)
        rows = _block({k: [v[span] for v in errors[k]] for k in keys},
                      [v[span] for v in portfolio], {k: v[span] for k, v in deltas.items()})
        audit["blocks"].append({"start": start, **rows})

    forecasts = {}
    for method in VARIANTS:
        weights = {k: [row[method]["weights"][k] for row in audit["blocks"]] for k in keys}
        forecast = guarded.copy()
        for u in moves:
            forecast[u] = _blend(base[u], guarded[u], weights[labels[u]])
        forecasts[method] = forecast

    proposed = forecasts["robust_scale"]
    net = marginal._sum(list(marginal._changes(base, proposed).values()))
    losses = marginal._diff(_losses(portfolio, net), [marginal._loss(e) for e in portfolio])
    audit["daily"] = marginal._verdict(losses, losses)
    if audit["daily"]["status"] != "supported":
        forecasts["robust_scale"] = guarded
        audit["status"] = "daily_fallback"
    else:
        audit["status"] = "changed" if proposed != guarded else "unchanged"
    return forecasts, audit
