"""Estimate the net cooling still needed after switching to a lower-volume day."""

from decimal import ROUND_DOWN, Decimal, localcontext
from math import fsum
from statistics import median

from . import similar_decision, similar_marginal
from .load_patterns import MIN_DAYS
from .similar_extrapolate import COOLING_C

VERSION = "reference_remainder_v1"
VARIANTS = ("remaining_drop", "switch_trim", "local_trim", "unadjusted_drop", "stable_trim")


def _estimate(dates, options, audit, observed, start, forecast, slope):
    """Invert 2*(right-left)/(right+left) fitted on weekly changes."""
    rows = []
    for d in dates:
        energy = sum(options[(d,)][start:start+6])
        if energy <= 0:
            continue
        temp = fsum(w*observed[c][d][start//6] for c, w in audit["weights"].items())
        gap = max(0., temp-max(COOLING_C, forecast))
        shift = Decimal(str(slope or 0))*Decimal(str(gap))
        factor = max(Decimal(".90"), (2-shift)/(2+shift))
        rows.append({"day": d, "temp_c": temp, "load_mwh": str(energy), "adjusted_mwh": str(energy*factor)})
    raw = target = None
    if len(rows) >= MIN_DAYS:
        raw = median(Decimal(r["load_mwh"]) for r in rows)
        if slope is not None:
            target = median(Decimal(r["adjusted_mwh"]) for r in rows)
    return rows, raw, target


def _weight(before, after, target):
    """Use only downward interpolation. Never go farther than the fixed proposal."""
    if target is None or not 0 < after < before or target >= before:
        return Decimal(0)
    return min(Decimal(1), (before-target)/(before-after)).quantize(Decimal("1e-12"), rounding=ROUND_DOWN)


def _mix(curves, left, right, span, weight):
    for u, row in curves.items():
        if weight == 0:
            row[span] = left[u][span]
        elif weight == 1:
            row[span] = right[u][span]
        else:
            row[span] = [format(Decimal(a)+weight*(Decimal(b)-Decimal(a)), "f")
                         for a, b in zip(left[u][span], right[u][span], strict=True)]


def extend(trial, end, audit, observed, options):
    """Freeze all decisions on the full prediction roster, before identifying scored users."""
    variants = trial["variants"]
    prior, low, fixed = (variants[k]["predictions"] for k in ("period_alert", "cold_anchor", "fixed_drop"))
    if not prior or not prior.keys() == low.keys() == fixed.keys():
        raise ValueError("剩余修正试验的各组预测名单须一致")
    fits = trial["extrapolation"]["blocks"]
    blocks = []
    trial["remainder"] = {"version": VERSION, "blocks": blocks, "action": "diagnostic_only"}
    anchors = {"remaining_drop": low, "switch_trim": low, "local_trim": prior, "unadjusted_drop": low,
               "stable_trim": fixed}
    proposals = anchors.copy()
    if fits:
        candidates = {v["day"] for v in similar_decision.ordered(audit["candidates"])}
        if any(d > end for d in candidates):
            raise ValueError("剩余修正只能使用已到件的候选日")
        dates = sorted((d for d in candidates if (d,) in options), reverse=True)[:5]
        proposals = {k: {u: list(row) for u, row in a.items()} for k, a in anchors.items()}
        with localcontext() as ctx:
            ctx.prec = 90
            for fit in fits:
                start = fit["start"]
                span = slice(start, start+6)
                forecast = trial["downside"]["blocks"][start//6]["target_c"]
                rows, raw, target = _estimate(dates, options, audit, observed, start, forecast, fit["slope"])
                p = Decimal(fit["limit"]["prior_mwh"])
                f = Decimal(fit["limit"]["proposal_mwh"])
                b = f + Decimal(fit["reduction_mwh"]["fixed_drop"])
                keep = _weight(b, f, target)
                trim = _weight(p, f, target)
                control = _weight(b, f, raw)
                _mix(proposals["remaining_drop"], low, fixed, span, keep)
                _mix(proposals["unadjusted_drop"], low, fixed, span, control)
                _mix(proposals["switch_trim"], prior, fixed, span, trim)
                stable = target is not None and fit["passed"] and fit["earlier"]["passed"]
                for u, row in proposals["local_trim"].items():
                    row[span] = proposals["switch_trim"][u][span]
                    if stable:
                        proposals["stable_trim"][u][span] = row[span]
                blocks.append({"start": start, "samples": rows, "stable": stable, "prior_mwh": str(p), "low_mwh": str(b),
                               "fixed_mwh": str(f), "switch_mwh": str(p-b),
                               "raw_mwh": str(raw) if raw is not None else None,
                               "target_mwh": str(target) if target is not None else None,
                               "remaining_mwh": str(b-target) if target is not None else None,
                               "extra_mwh": str(keep*(b-f)), "keep": str(keep),
                               "trim": str(trim), "control": str(control)})
    for k, curves in proposals.items():
        anchor = anchors[k]
        n = len(similar_marginal._changes(anchor, curves)) if curves is not anchor else 0
        comparison = {"local_trim": "users_vs_period_alert", "stable_trim": "users_vs_fixed_drop"}.get(
            k, "users_vs_cold_anchor")
        variants[k] = {"status": "changed" if n else "unchanged", "anchor": variants["period_alert"]["anchor"],
                       "changes": {comparison: n}, "predictions": curves}
