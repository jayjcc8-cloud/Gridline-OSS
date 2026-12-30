"""Check a proposed block against other observed days without treating them as forecast labels."""

from datetime import date
from decimal import Decimal, localcontext
from math import fsum

from . import portfolio_guard, similar_decision, similar_marginal
from .load_patterns import DAY, LOOKBACK, MIN_DAYS

VERSION = "shared_correction_need_v1"
MESSAGES = {
    "unchanged": "没有修正量",
    "unstable": "预报扰动后组合修正方向不稳",
    "insufficient_days": "同日型、相近气温的有效对照日不足",
    "insufficient_coverage": "固定对照名单的户数或电量覆盖不足",
    "concentrated": "对照日不足两周或结论依赖单周",
    "adverse": "原修正和剔除对照日后的修正均倾向于放大组合误差",
    "mixed": "修正前后没有一致的组合改善证据",
    "supported": "两种试算均有跨周改善证据，仅供复核",
}


def _nearby(i, audit, observed, issued, index, day, end, excluded):
    """Choose dates before looking at losses, with the original portfolio's city weights."""
    def gap(d, offset):
        return fsum(w*abs(index(issued[c][day-offset]["blocks"][i])-index(observed[c][d-offset][i]))
                    for c, w in audit["weights"].items())

    pool = []
    for row in similar_decision.ordered(audit["candidates"]):
        d = row["day"]
        if d in excluded or not end-LOOKBACK*DAY <= d <= end:
            continue
        thermal = similar_decision.thermal(gap(d, 0*DAY), gap(d, DAY) if audit["lag"] else None)
        if thermal <= similar_decision.MAX_THERMAL:
            pool.append((thermal, d))
    pool.sort(key=lambda pair: (pair[0], -pair[1].toordinal()))
    return {d: t for t, d in pool[:similar_marginal.SCENARIOS]}


def _contrast(errors, block):
    """Sum across users before measuring portfolio loss. Also measure uncancelled changes."""
    net = [Decimal(0)]*6
    gross = Decimal(0)
    for u in errors.keys() & block["users"].keys():
        delta = list(map(Decimal, block["users"][u]["delta_mwh"]))
        for i, (e, v) in enumerate(zip(errors[u], delta, strict=True)):
            net[i] += v
            gross += abs(e+v)-abs(e)
    total = similar_marginal._sum(list(errors.values()))
    change = sum(abs(e+v)-abs(e) for e, v in zip(total, net, strict=True))
    return change, gross


def _verdict(days, fixed, refitted):
    verdict = similar_marginal._verdict(fixed, refitted)
    weeks = [d-d.weekday()*DAY for d in days]
    omitted = []
    sign = {"supported": -1, "adverse": 1}.get(verdict["status"])
    stable = True
    for week in sorted(set(weeks)):
        remaining = [sum(x for x, w in zip(series, weeks, strict=True) if w != week)
                     for series in (fixed, refitted)]
        if sign and any(v*sign <= 0 for v in remaining):
            stable = False
        omitted.append({"without_week": week, "fixed_mwh": str(remaining[0]), "refit_mwh": str(remaining[1])})
    status = verdict["status"] if stable and len(omitted) >= 2 else "concentrated"
    return {"reason": status, "before_week_check": verdict["status"], "better": verdict["better"],
            "worse": verdict["worse"], "week_checks": omitted}


def _assess(block, base, eligible, history, valid, refit, choice, *, sparse=False):
    start = block["start"]
    sl = slice(start, start+6)
    pool = {str(d): {u: history[u][d]["amounts"][sl] for u in base if d in valid[u]
                     and history[u][d].get("source_record_status", "VALID") == "VALID"
                     and not history[u][d].get("sample_changes")} for d in eligible}
    coverage = portfolio_guard.coverage(pool, choice["predictions"])
    core = coverage["core"]
    days = list(map(date.fromisoformat, coverage["dates"]))
    rows = [{"day": d, "thermal": eligible[d]} for d in days]
    info = {"comparisons": rows, "core_users": len(core), "forecast_share": coverage["forecast_share"],
            "weather_days": len(eligible)}
    if sparse and len(days) != len(eligible):
        return {**info, "reason": "insufficient_coverage"}
    if not days or (len(days) < MIN_DAYS and not sparse):
        reason = "insufficient_days" if len(eligible) < MIN_DAYS else "insufficient_coverage"
        return {**info, "reason": reason}
    if (Decimal(coverage["forecast_share"]) < Decimal(".95")
            or len(core) < similar_decision.MIN_SHARE*len(valid)):
        return {**info, "reason": "insufficient_coverage"}
    fixed, refitted = [], []
    for row, d in zip(rows, days, strict=True):
        errors = {u: similar_marginal._diff(base[u][sl], pool[str(d)][u]) for u in core}
        before, own = _contrast(errors, block)
        after, other = _contrast(errors, refit(d)[start//6])
        fixed.append(before)
        refitted.append(after)
        row.update(fixed_mwh=str(before), refit_mwh=str(after), fixed_user_mwh=str(own), refit_user_mwh=str(other))
    totals = {k: sum(Decimal(r[k]) for r in rows)
              for k in ("fixed_mwh", "refit_mwh", "fixed_user_mwh", "refit_user_mwh")}
    offset = any(totals[k+"_mwh"] < 0 < totals[k+"_user_mwh"] for k in ("fixed", "refit"))
    verdict = _verdict(days, fixed, refitted) if len(days) >= MIN_DAYS else {
        "reason": "insufficient_days",
        "better": sum(a < 0 and b < 0 for a, b in zip(fixed, refitted, strict=True)),
        "worse": sum(a > 0 and b > 0 for a, b in zip(fixed, refitted, strict=True)),
    }
    return {**info, **verdict, "offset_risk": offset,
            "totals": {k: str(v) for k, v in totals.items()}}


def evaluate(result, choice, history, valid, quarantine, audit, observed, issued, index, day, end, refit):
    report = {"version": VERSION, "action": "manual_review", "min_days": MIN_DAYS, "blocks": []}
    if result["status"] != "trial":
        return {**report, "status": "unavailable", "message": result["reason"]}
    base = {u: similar_marginal._curve(y) for u, y in choice["predictions"].items()
            if u not in choice["sample_fallbacks"]}
    for i, block in enumerate(result["blocks"]):
        status = block["sensitivity"]["status"]
        if status == "review":
            excluded = set(choice["reference_dates"]) | quarantine
            excluded.update(d for row in block["users"].values() for d in row.get("days", []))
            pool = _nearby(i, audit, observed, issued, index, day, end, excluded)
            with localcontext() as ctx:
                ctx.prec = 60
                detail = _assess(block, base, pool, history, valid, refit, choice)
        else:
            detail = {"reason": "unstable" if status == "hold" else "unchanged"}
        reason = detail["reason"]
        message = MESSAGES[reason]
        if detail.get("offset_risk"):
            message += "。组合误差下降伴随逐户绝对误差上升，须核实误差抵消风险"
        report["blocks"].append({"start": block["start"], **detail, "message": message,
                                 "action": "review" if reason == "supported" else "keep_original"})
    return {**report, "status": "trial"}
