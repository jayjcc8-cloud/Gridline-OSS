"""Hourly direction and lost cancellation checks on a frozen class proposal."""

from collections import defaultdict
from decimal import Decimal, localcontext

from . import portfolio_guard, similar_amplitude, similar_direction
from . import similar_marginal as marginal

VERSION = "class_offset_check_v1"
VARIANTS = ("half", "direction", "offset", "joint")


def _groups(labels, users):
    groups = defaultdict(list)
    for u in sorted(users):
        groups[labels[u]].append(u)
    return groups


def _effect(own, portfolio, net, delta):
    """Compare the whole class with two portfolio orders, always against the same actual."""
    alone, last = marginal._effect(portfolio, net, delta)
    change = abs(own+delta)-abs(own)
    return change, alone, last, change < 0 and min(alone, last) > 0


def _signal(kind, delta, total, own, portfolio):
    direction = similar_direction._hour(own)["direction"]
    correct = (direction == "low" and delta > 0) or (direction == "high" and delta < 0)
    effects = [_effect(a, b, total, delta) for a, b in zip(own, portfolio, strict=True)]
    gains = sum(change < 0 for change, *_ in effects)
    lost = sum(row[-1] for row in effects)
    return {"direction": direction, "supported": correct, "gains": gains, "lost": lost,
            "direction_risk": kind == "broad" and not correct,
            "offset_risk": lost >= 2 and 2*lost >= gains}


def _scenario_errors(base, moves, labels, pool, dates, core):
    if not moves.keys() <= set(core):
        raise ValueError("调整用户超出已检验的共同户")
    groups = _groups(labels, core)
    initial = {k: marginal._sum([marginal._curve(base[u]) for u in members]) for k, members in groups.items()}
    errors = defaultdict(list)
    portfolio = []
    for d in dates:
        for k, members in groups.items():
            actual = marginal._sum([marginal._curve(pool[d][u]) for u in members])
            errors[k].append(marginal._diff(initial[k], actual))
        portfolio.append(marginal._sum([series[-1] for series in errors.values()]))
    return errors, portfolio


def _scenario_cells(moves, labels, errors, portfolio):
    total = marginal._sum(list(moves.values()))
    for row in marginal.move_exposure(moves, labels, "class")["rows"]:
        k, h = row["band"], row["hour"]
        signal = _signal(row["kind"], Decimal(row["net"]), total[h],
                         [e[h] for e in errors[k]], [e[h] for e in portfolio])
        yield {**{key: row[key] for key in ("band", "hour", "kind", "net", "up", "down")}, **signal}


def proposals(base, guarded, labels, pool, guard, *, amplitude=False):
    """Rebuild G's as-of panel. No target observations are available to this function."""
    with localcontext() as ctx:
        ctx.prec = 90
        moves = marginal._changes(base, guarded)
        cells, errors, portfolio = [], {}, []
        if moves:
            panel = portfolio_guard.coverage(pool, base)
            if (guard["fallback"] or panel["fallback"] or panel["dates"] != guard["dates"]
                    or len(panel["core"]) != guard["core_users"] or panel["forecast_share"] != guard["forecast_share"]):
                raise ValueError("方向检查与原分类组合检查的场景或覆盖不一致")
            errors, portfolio = _scenario_errors(base, moves, labels, pool, panel["dates"], panel["core"])
            cells = list(_scenario_cells(moves, labels, errors, portfolio))
        masks = {m: {c["hour"] for c in cells if c[m+"_risk"]} for m in ("direction", "offset")}
        masks["joint"] = masks["direction"] | masks["offset"]
        masks["half"] = {c["hour"] for c in cells}
        forecasts = {}
        for method, hours in masks.items():
            result = guarded.copy()
            for u in moves:
                result[u] = [format((Decimal(p)+Decimal(y))/2, "f") if h in hours else y
                             for h, (p, y) in enumerate(zip(base[u], guarded[u], strict=True))]
            forecasts[method] = result
        audit = {"version": VERSION, "dates": guard["dates"], "cells": cells,
                 "half_hours": {m: sorted(hours) for m, hours in masks.items()}}
        if amplitude:
            extra, audit["amplitude"] = similar_amplitude.fit(
                base, guarded, labels, moves, errors, portfolio, guard["dates"])
            forecasts.update(extra)
        return forecasts, audit


def decomposition(predictions, labels, actual):
    """Post-delivery identity on a predeclared scoring roster. Never used in ranking."""
    if not actual or not actual.keys() <= labels.keys() or not actual.keys() <= predictions.keys():
        raise ValueError("抵消分析必须覆盖非空评分名单")
    with localcontext() as ctx:
        ctx.prec = 90
        gross = Decimal(0)
        groups, by_class = {}, {}
        for k, members in _groups(labels, actual).items():
            errors = [marginal._diff(marginal._curve(predictions[u]), marginal._curve(actual[u])) for u in members]
            amount = sum(marginal._loss(e) for e in errors)
            gross += amount
            groups[k] = marginal._sum(errors)
            by_class[k] = {"gross": str(amount), "within": str(amount-marginal._loss(groups[k]))}
        subtotal = sum(marginal._loss(e) for e in groups.values())
        portfolio = marginal._sum(list(groups.values()))
        loss = marginal._loss(portfolio)
        return {"gross": gross, "within": gross-subtotal, "between": subtotal-loss,
                "loss": loss, "groups": groups, "by_class": by_class, "residual": portfolio}


def realized(base, adjusted, labels, actual, before, after):
    """Score the full-cohort vote on the fixed research subset, flagging incomplete cells."""
    with localcontext() as ctx:
        ctx.prec = 90
        moves = marginal._changes(base, adjusted)
        rows = []
        for cell in marginal.move_exposure(moves, labels, "class")["rows"]:
            h, k = cell["hour"], cell["band"]
            members = [u for u in cell["members"] if u in actual]
            delta = sum((moves[u][h] for u in members), Decimal(0))
            own = before["groups"][k][h] if k in before["groups"] else Decimal(0)
            aligned = [u for u in members if moves[u][h]*Decimal(cell["net"]) > 0]
            residuals = {u: Decimal(base[u][h])-Decimal(actual[u][h]) for u in aligned}
            wrong = sum(v*moves[u][h] > 0 for u, v in residuals.items())
            worse = sum(abs(v+moves[u][h]) > abs(v) for u, v in residuals.items())
            error = before["residual"][h]
            total = after["residual"][h]-error
            change, alone, last, lost = _effect(own, error, total, delta)
            direction = "neutral" if not delta or not own else "right" if delta*own < 0 else "wrong"
            rows.append({"band": k, "hour": h, "kind": cell["kind"], "members": len(cell["members"]),
                         "excluded": len(cell["members"])-len(members), "move": str(delta),
                         "aligned": len(aligned), "wrong": wrong, "worse": worse,
                         "own": str(own), "portfolio": str(error), "direction": direction,
                         "overshoot": direction == "right" and change > 0,
                         "group_mwh": str(change), "alone_mwh": str(alone), "last_mwh": str(last), "lost": lost})
        return rows


def review(base, trial, actual):
    """Decompose the fixed scoring subset without re-voting on it."""
    labels = {u: trial["users"][u]["class"] for u in base}
    before = decomposition(base, labels, actual)
    totals, cells = {}, {}
    scales = similar_amplitude.VARIANTS if "amplitude" in trial.get("offset_check", {}) else ()
    for key in ("similar", "classified", "guarded", *VARIANTS, *scales):
        predictions = base if key == "similar" else trial["variants"][key]["predictions"]
        stats = before if key == "similar" else decomposition(predictions, labels, actual)
        totals[key] = {k: str(stats[k]) for k in ("gross", "within", "between", "loss")}
        totals[key]["by_class"] = stats["by_class"]
        if key in ("classified", "guarded"):
            cells[key] = realized(base, predictions, labels, actual, before, stats)
    return {"totals": totals, "cells": cells}
