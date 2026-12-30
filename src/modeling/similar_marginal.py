"""Stress-test adjustments to a shared forecast, keeping every customer in the portfolio."""

from collections import Counter, defaultdict
from decimal import Decimal, localcontext

from ..amounts import exact_sum
from . import portfolio_guard, similar_decision, synchrony

VERSION = "shared_day_marginal_v1"
COLLECTIVE_VERSION = "shared_day_collective_v2"
SCENARIOS = 8


def _curve(values):
    curve = list(map(Decimal, values))
    if len(curve) != 24 or not all(v.is_finite() for v in curve):
        raise ValueError("边际影响要求 24 个有限小时值")
    return curve


def _sum(curves):
    return [sum(col) for col in zip(*curves, strict=True)] if curves else [Decimal(0)]*24


def _diff(left, right):
    return [x-y for x, y in zip(left, right, strict=True)]


def _loss(curve):
    return sum(map(abs, curve))


def _changes(base, adjusted):
    if not base or base.keys() != adjusted.keys():
        raise ValueError("调权前后须使用相同的非空名单")
    changes = {}
    for u in sorted(base):
        delta = _diff(_curve(adjusted[u]), _curve(base[u]))
        if any(delta):
            changes[u] = delta
    return changes


def _effect(error, total, move):
    return abs(error+move)-abs(error), abs(error+total)-abs(error+total-move)


def _impact(before, net, move):
    # Positive means greater absolute loss. Hold all other proposed weights fixed.
    alone, last = [], []
    for e, d, x in zip(before, net, move, strict=True):
        a, b = _effect(e, d, x)
        alone.append(a)
        last.append(b)
    return alone, last


def _verdict(alone, last):
    n = len(alone)
    better = sum(x < 0 and y < 0 for x, y in zip(alone, last, strict=True))
    worse = sum(x > 0 and y > 0 for x, y in zip(alone, last, strict=True))
    if not n:
        status = "unknown"
    elif 4*better >= 3*n and max(sum(alone), sum(last)) < 0:
        status = "supported"
    elif 4*worse >= 3*n and min(sum(alone), sum(last)) > 0:
        status = "adverse"
    else:
        status = "mixed"
    return {"status": status, "better": better, "worse": worse,
            "alone_mwh": list(map(str, alone)), "last_mwh": list(map(str, last))}


def screened(base, adjusted, keep):
    if base.keys() != adjusted.keys() or not set(keep) <= base.keys():
        raise ValueError("保留调权的用户超出组合")
    return {u: adjusted[u] if u in keep else base[u] for u in base}


def stress(choice, proposal, audit, history, valid, quarantine, end, *, collective=False):
    """Use other eligible same-kind dates as scenarios, never as extra prediction references."""
    base = choice["predictions"]
    adjusted = proposal["predictions"]
    moves = _changes(base, adjusted)
    pool = scenario_pool(choice, proposal, moves, audit, history, valid, quarantine, end)
    return _assess(base, adjusted, moves, pool, proposal["users"] if collective else None)


def scenario_pool(choice, proposal, moves, audit, history, valid, quarantine, end):
    """Keep dates and direct coverage identical for marginal and conditional stress tests."""
    base = choice["predictions"]
    excluded = {str(d) for d in [*choice["reference_dates"], *quarantine]}
    for u in moves:
        if u in choice["sample_fallbacks"]:
            raise ValueError("补选户不应参与调权")
        if proposal["users"][u]["reason"] == "level_support":
            excluded.update(x["day"] for x in proposal["users"][u]["checks"])
    pool = {}
    if moves:
        direct = base.keys()-choice["sample_fallbacks"].keys()
        for row in similar_decision.ordered(audit["candidates"]):
            d = row["day"]
            if d > end:
                raise ValueError("压力测试日期超出实绩截止")
            if str(d) not in excluded:
                pool[str(d)] = {u: history[u][d]["amounts"] for u in direct if d in valid[u]}
                if len(pool) == SCENARIOS:
                    break
    return pool


def _assess(base, adjusted, moves, pool, profiles=None):
    support = portfolio_guard.coverage(pool, base)
    core = set(support["core"])
    if not moves:
        support["fallback"] = "no_adjustments"
    dates = [] if support["fallback"] else support["dates"]
    errors = []
    if dates:
        baseline = _sum([_curve(base[u]) for u in core])
        errors = [_diff(baseline, _sum([_curve(pool[d][u]) for u in core])) for d in dates]
    net = _sum([delta for u, delta in moves.items() if u in core])
    gross = sum(_loss(v) for v in moves.values())
    rows = {}
    for u, delta in moves.items():
        alone, last = [], []
        if u in core:
            for e in errors:
                a, b = _impact(e, net, delta)
                alone.append(sum(a))
                last.append(sum(b))
        peak = max(range(24), key=lambda h: abs(delta[h]))
        rows[u] = {**_verdict(alone, last), "bound_mwh": str(_loss(delta)),
                   "share": str(_loss(delta)/gross), "peak_hour": peak, "peak_mwh": str(delta[peak])}
    keep = [u for u in rows if rows[u]["status"] == "supported"]
    group = _sum([moves[u] for u in keep])
    joint = [_loss([v+w for v, w in zip(e, group, strict=True)])-_loss(e) for e in errors]
    passed = bool(keep) and _verdict(joint, joint)["status"] == "supported"
    retained = keep if passed else []
    selected = screened(base, adjusted, set(retained))
    extra = {}
    if profiles is not None:
        residuals = [{u: _diff(_curve(base[u]), _curve(pool[d][u])) for u in moves if u in core} for d in dates]
        extra["collective"] = _collective(moves, profiles, core, errors, net, residuals)
    return {**extra, "version": VERSION, "support": support, "users": rows,
            "counts": dict(Counter(r["status"] for r in rows.values())),
            "order": sorted(rows, key=lambda u: (-Decimal(rows[u]["bound_mwh"]), u)),
            "joint_change_mwh": list(map(str, joint)) if keep else [], "keep": retained,
            "subtotal_hours": [exact_sum(col) for col in zip(*selected.values(), strict=True)]}


def realized(base, adjusted, actual, *, collective=None):
    """Post-delivery attribution. Do not call this function while constructing a forecast."""
    if actual.keys() != base.keys():
        raise ValueError("实绩与固定评分户不一致")
    with localcontext() as ctx:
        ctx.prec = 60
        moves = _changes(base, adjusted)
        errors = {u: _diff(_curve(base[u]), _curve(actual[u])) for u in sorted(base)}
        before, net = _sum(list(errors.values())), _sum(list(moves.values()))
        total = [abs(e+d)-abs(e) for e, d in zip(before, net, strict=True)]
        rows = {}
        for u, delta in moves.items():
            alone, last = _impact(before, net, delta)
            own = sum(abs(e+x)-abs(e) for e, x in zip(errors[u], delta, strict=True))
            rows[u] = {"own_mwh": str(own), "alone_mwh": str(sum(alone)), "last_mwh": str(sum(last)),
                       "hourly_last_mwh": list(map(str, last)), "bound_mwh": str(_loss(delta))}
        groups = {}
        if collective is not None:
            groups["groups"] = [_settled_group(row, errors, moves, before, net) for row in collective["rows"]]
        return {**groups, "users": rows, "members": len(base), "change_mwh": str(sum(total)),
                "gross_change_mwh": exact_sum(r["own_mwh"] for r in rows.values()) or "0",
                "hourly_change_mwh": list(map(str, total))}


def _group_outcome(changes, residuals, direction, last):
    """Separate damage within the group from lost offsets elsewhere in the portfolio."""
    aligned = [u for u, delta in changes.items() if delta*direction > 0]
    worse = sum(abs(residuals[u]+changes[u]) > abs(residuals[u]) for u in aligned)
    initial = sum(residuals.values())
    cost = abs(initial+sum(changes.values()))-abs(initial)
    if last > 0 and cost < 0:
        pattern = "lost_offset"
    elif last > 0 and cost > 0 and aligned and 3*worse >= 2*len(aligned):
        pattern = "aligned_loss"
    elif last > 0:
        pattern = "other_loss"
    elif last < 0:
        pattern = "improved"
    else:
        pattern = "flat"
    return {"aligned": len(aligned), "aligned_worse": worse, "group_mwh": str(cost), "pattern": pattern}


def _collective(moves, profiles, core, errors, net, residuals):
    """Cross-city hourly exposure after local damping. A majority alone need not drive the net."""
    cells = defaultdict(dict)
    for u, curve in moves.items():
        profile = profiles[u]
        for h, x in enumerate(curve):
            if x:
                cells[profile["reason"], profile["band"], h][u] = x
    rows = []
    for (reason, band, h), changes in sorted(cells.items()):
        vote = synchrony.vote(changes.values())
        delta = Decimal(vote["net"])
        gross = _loss(changes.values())
        aligned = {u: abs(v) for u, v in changes.items() if v*delta > 0}
        mass = sum(aligned.values())
        top = max(aligned, key=aligned.get, default=None)
        if len(changes) < synchrony.MIN_USERS:
            kind = "small"
        elif not vote["vote"] or 3*mass < 2*gross:
            kind = "divided"
        elif 2*aligned[top] >= mass:
            kind = "concentrated"
        else:
            kind = "broad"
        alone, last = [], []
        outcomes = []
        missing = sorted(changes.keys()-core)
        if not missing:
            for e, users in zip(errors, residuals, strict=True):
                a, b = _effect(e[h], net[h], delta)
                outcomes.append(_group_outcome(changes, {u: users[u][h] for u in changes}, delta, b))
                alone.append(a)
                last.append(b)
        test = _verdict(alone, last)
        rows.append({"reason": reason, "band": band, "hour": h, "members": sorted(changes),
                     "cities": len({profiles[u]["city"] for u in changes if profiles[u]["city"]}),
                     "kind": kind, **vote, "gross_mwh": str(gross), "aligned_mwh": str(mass),
                     "top": top, "top_share": str(aligned[top]/mass) if top else None,
                     "missing_core": missing, **test, "outcomes": outcomes,
                     "patterns": dict(Counter(r["pattern"] for r in outcomes)),
                     "trial_half": kind == "broad" and test["status"] == "adverse"})
    rows.sort(key=lambda r: -abs(Decimal(r["net"])))
    return {"version": COLLECTIVE_VERSION, "rows": rows, "counts": dict(Counter(r["kind"] for r in rows))}


def paired_exposure(predictions, bands):
    """Group automatic minus manual moves using only stability known at the forecast origin."""
    return group_exposure(predictions["manual"], predictions["similar"], bands, "paired")


def group_exposure(base, adjusted, bands, reason):
    """Use a fixed pre-delivery cohort and never regroup using actuals."""
    if not base.keys() <= bands.keys():
        raise ValueError("配对户缺少预测截止时的周稳定性分组")
    with localcontext() as ctx:
        ctx.prec = 60
        moves = _changes(base, adjusted)
        cells = move_exposure(moves, bands, reason)
    return {"bands": dict(Counter(bands[u] for u in base)), "changed_users": len(moves), **cells}


def move_exposure(moves, bands, reason):
    """Classify unbalanced moves before looking at delivery outcomes."""
    profiles = {u: {"reason": reason, "band": bands[u], "city": None} for u in moves}
    return _collective(moves, profiles, moves.keys(), [], [], [])


def guarded(base, adjusted, collective):
    """Trial only. Halve residual group moves together, preserving offsets within each cell."""
    result = {u: list(curve) for u, curve in adjusted.items()}
    with localcontext() as ctx:
        ctx.prec = 60
        for row in collective["rows"]:
            if row["trial_half"]:
                h = row["hour"]
                for u in row["members"]:
                    result[u][h] = format((Decimal(base[u][h])+Decimal(adjusted[u][h]))/2, "f")
    return result


def _settled_group(row, errors, moves, before, net):
    """Never re-vote on the scoring roster. Report any exclusions from the frozen cell."""
    h = row["hour"]
    included = [u for u in row["members"] if u in errors]
    changes = {u: moves[u][h] for u in included}
    delta = sum(changes.values())
    if len(included) == len(row["members"]) and delta != Decimal(row["net"]):
        raise ValueError("同类调整合计与留样不一致")
    alone, last = _effect(before[h], net[h], delta)
    outcome = _group_outcome(changes, {u: errors[u][h] for u in included}, Decimal(row["net"]), last)
    return {**{k: row[k] for k in ("reason", "band", "hour", "kind", "status")},
            "members": len(included), "excluded": len(row["members"])-len(included),
            **outcome, "net": str(delta),
            "alone_mwh": str(alone), "last_mwh": str(last)}
