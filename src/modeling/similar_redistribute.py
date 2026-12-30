"""Reallocate a fixed hourly portfolio correction using as-of account evidence."""

from collections import Counter
from decimal import Decimal, localcontext
from statistics import median

from . import similar_balance, similar_common_bias, similar_marginal, similar_profile
from .load_patterns import DAY
from .similar_balance import SCALE
from .similar_decision import MAX_GAP_DAYS

VERSION = "reference_redistribution_v1"
VARIANTS = ("class_share", "pool_share", "leader_share", "two_way_share")


def _limits(anchor, proposal, peers):
    """Transfer toward the hourly median, rounded toward zero before integer matching."""
    one_way, two_way = [], []
    for x, y, samples in zip(anchor, proposal, zip(*peers, strict=True), strict=True):
        cap = max(0, x)*similar_common_bias.CAP
        if abs(y-x) > cap:
            raise ValueError("分配前的修正超过单户正电量上限")
        if x == y:
            one_way.append(0)
            two_way.append(0)
            continue
        desired = (median(samples)-y)/2
        delta = max(x-cap-y, min(x+cap-y, desired))
        # In the primary trial a recipient cannot cross back through the anchor.
        limited = max(x-y, delta) if y > x else min(x-y, delta)
        one_way.append(int(limited*SCALE))
        two_way.append(int(delta*SCALE))
    return one_way, two_way


def _apply(source, moves, frozen):
    report = similar_balance._describe(moves, frozen)
    curves = source["predictions"].copy()
    for u, changes in moves.items():
        if any(changes):
            curves[u] = [format(Decimal(x)+Decimal(q)/SCALE, "f") if q else x
                         for x, q in zip(curves[u], changes, strict=True)]
    report["transferred_mwh"] = str(Decimal(report["gross_mwh"])/2)
    return {"status": "changed" if report["changed_users"] else "unchanged",
            "changes": report, "anchor": source["anchor"], "predictions": curves}


def extend(trial, day, end, target, calendar, history, valid, masses, base):
    report = {"version": VERSION, "action": "diagnostic_only", "load_through": str(end),
              "status": "unavailable"}
    trial["redistribution"] = report
    if trial["status"] != "trial":
        return
    variants = trial["variants"]
    source = variants["kind_protected"]
    proposal = source["predictions"]
    anchor = variants["keep_alert"]["predictions"]
    if not anchor or anchor.keys() != proposal.keys() or anchor.keys() != base["predictions"].keys():
        raise ValueError("重新分配需要相同的完整预测名单")
    excluded = set(base["reference_dates"])
    if not excluded or not max(excluded) <= end < day:
        raise ValueError("重新分配只允许交付前可见的参考日")

    with localcontext() as ctx:
        ctx.prec = 90
        frozen = set().union(*similar_balance.leaders(anchor, masses))
        labels, bounded, flexible = {}, {}, {}
        dates_used = Counter()
        stale = (day-end).days > MAX_GAP_DAYS
        for u in sorted(anchor):
            if stale or u in base["sample_fallbacks"]:
                continue
            raw = similar_profile.raw_history(history, valid, u, end)
            if not raw or max(raw) <= end-7*DAY:
                continue
            dates = sorted((d for d in raw if d not in excluded and calendar[d] == target), reverse=True)[:5]
            if len(dates) < 3:
                continue
            x, y = map(similar_marginal._curve, (anchor[u], proposal[u]))
            bounded[u], flexible[u] = _limits(x, y, [raw[d] for d in dates])
            labels[u] = trial["users"][u]["class"]
            dates_used.update(dates)
        report.update(status="stale" if stale else "assessed" if labels else "insufficient_history",
                      eligible=len(labels), by_class=dict(Counter(labels.values())), leaders=len(frozen),
                      history=[{"day": d, "users": n} for d, n in sorted(dates_used.items())])
        groups = (labels, dict.fromkeys(labels, "portfolio"), labels, labels)
        for name, group in zip(VARIANTS, groups, strict=True):
            limits = flexible if name == "two_way_share" else bounded
            if name == "leader_share":
                limits = {u: row for u, row in limits.items() if u not in frozen}
            moves = similar_balance.match_groups(limits, group)
            variants[name] = _apply(source, moves, frozen)
