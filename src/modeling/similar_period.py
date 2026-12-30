"""As-of portfolio checks for both class moves and common reference errors."""

from decimal import Decimal, localcontext
from statistics import median

from . import similar_decision, similar_marginal, similar_profile
from .load_patterns import DAY, MIN_DAYS
from .similar_amplitude import WIDTH

VERSION = "reference_period_v1"
VARIANTS = ("period_revert", "period_blend", "period_alert")
GAP = Decimal(".05")


def _block(start, panels, core, original, guarded, peers):
    span = slice(start, start+WIDTH)
    curve = similar_marginal._sum([guarded[u][span] for u in core])
    scale = sum(map(abs, curve))
    levels = {u: sum(guarded[u][span]) for u in core}
    move = sum(curve)-sum(sum(original[u][span]) for u in core)
    gaps, bounds = {}, {}
    for d, rows in peers.items():
        delta = [sum(rows[u][span])-levels[u] for u in core]
        gaps[d] = sum(delta)
        # Worst single-customer deletion, allowing a different account on each date.
        bounds[d] = (gaps[d]-max(0, max(delta)), gaps[d]-min(0, min(delta)))
    reps = [sorted(dates, key=gaps.get)[1] for dates in panels]
    near = min(reps, key=lambda d: abs(gaps[d]))
    side = 1 if gaps[near] > 0 else -1
    large = scale > 0 and all(side*gaps[d] >= GAP*scale for d in reps)
    broad = all(median(side*bounds[d][int(side < 0)] for d in dates) > 0 for dates in panels)
    revert = scale > 0 and all(abs(gaps[d]+move) < abs(gaps[d]) for d in reps)
    return {"start": start, "scale_mwh": str(scale), "move_mwh": str(move),
            "rank_gap_mwh": str(gaps[reps[0]]), "recent_gap_mwh": str(gaps[reps[1]]),
            "peer": near, "revert": revert, "blend": bool(scale),
            "large_gap": large, "single_user_veto": large and not broad, "alert": large and broad}


def _apply(guarded, base, core, peers, blocks):
    rollback, blend, alert = {}, {}, {}
    for u, values in guarded.items():
        a, b, c = [], [], []
        for row in blocks:
            span = slice(row["start"], row["start"]+WIDTH)
            current = values[span]
            a.extend(base[u][span] if row["revert"] else current)
            mixed = current
            if row["blend"] and u in core:
                mixed = [format((Decimal(x)+y)/2, "f")
                         for x, y in zip(current, peers[row["peer"]][u][span], strict=True)]
            b.extend(mixed)
            c.extend(mixed if row["alert"] else current)
        rollback[u], blend[u], alert[u] = a, b, c
    return dict(zip(VARIANTS, (rollback, blend, alert), strict=True))


def _evaluate(trial, end, audit, history, valid, base):
    original = base["predictions"]
    guarded = trial["variants"]["guarded"]
    current = guarded["predictions"]
    if not current or original.keys() != current.keys():
        raise ValueError("时段检查须与原预测名单一致")
    excluded = set(base["reference_dates"]).union(*base["sample_fallbacks"].values())
    for change in guarded["changes"].values():
        excluded.update(change["dates"])
    ranked = [v["day"] for v in similar_decision.ordered(audit["candidates"]) if v["day"] not in excluded]
    if len(set(ranked)) != len(ranked) or any(d > end for d in ranked):
        raise ValueError("时段检查的候选日期重复或超出可见实绩")
    panels = (ranked[:3], sorted(ranked, reverse=True)[:3])
    dates = sorted(set().union(*panels))
    info = {"version": VERSION, "ranked": panels[0], "recent": panels[1], "blocks": [],
            "status": "insufficient_dates", "action": "diagnostic_only"}
    fallback = dict.fromkeys(VARIANTS, current)
    if len(ranked) < 3:
        return fallback, info
    raw = {u: similar_profile.raw_history(history, valid, u, end) for u in current}
    core = {u for u in current if all(d in raw[u] for d in dates)}
    curves = {u: similar_marginal._curve(v) for u, v in current.items()}
    weights = {u: sum(map(abs, v)) for u, v in curves.items()}
    mass = sum(weights.values())
    share = sum(weights[u] for u in core)/mass if mass else Decimal(0)
    info.update(core_users=len(core), forecast_share=str(share))
    if 100*len(core) < 95*len(current) or share < Decimal(".95"):
        info["status"] = "insufficient_coverage"
        return fallback, info
    peers = {d: {u: similar_marginal._curve(raw[u][d]) for u in core} for d in dates}
    initial = {u: similar_marginal._curve(original[u]) for u in core}
    blocks = [_block(h, panels, core, initial, curves, peers) for h in range(0, 24, WIDTH)]
    info.update(status="checked", blocks=blocks)
    return _apply(current, original, core, peers, blocks), info


def extend(trial, end, audit, history, valid, base):
    """Run after classification. No delivery measurements or scoring roster enter this path."""
    if trial["status"] != "trial":
        return
    with localcontext() as ctx:
        ctx.prec = 90
        forecasts, trial["period_risk"] = _evaluate(trial, end, audit, history, valid, base)
        current = trial["variants"]["guarded"]["predictions"]
        for method, curves in forecasts.items():
            changes = similar_marginal._changes(current, curves)
            trial["variants"][method] = {"status": "changed" if changes else "unchanged",
                                         "anchor": base["reference_dates"], "predictions": curves,
                                         "changes": {"users_vs_guarded": len(changes)}}


def history_check(day, through, gains):
    """Offline only. Map prior alert dates to G minus P absolute loss on that day's scoring roster."""
    if through >= day:
        raise ValueError("历史检验不能使用交付日及以后的实绩")
    dates = sorted(d for d in gains if through-56*DAY < d <= through)
    values = [Decimal(gains[d]) for d in dates]
    if not all(v.is_finite() for v in values):
        raise ValueError("历史复核需要完整的有限误差差额")
    wins = sum(v > 0 for v in values)
    remaining = sum(values)-max(values, default=Decimal(0))
    supported = len(values) >= MIN_DAYS and 2*wins > len(values) and remaining > 0
    return {"dates": dates, "wins": wins, "without_best_mwh": str(remaining), "supported": supported}
