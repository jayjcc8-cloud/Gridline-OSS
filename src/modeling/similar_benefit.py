"""Compare single-account proposals under matched portfolio and recent account scenarios."""

from datetime import date
from decimal import Decimal, localcontext

from . import portfolio_guard, similar_consistency, similar_marginal

VERSION = "local_benefit_v1"


def effects(own, rest, move):
    """Hourly change in absolute error. Positive offset loss means less cancellation."""
    account, portfolio = [], []
    for e, r, delta in zip(own, rest, move, strict=True):
        account.append(abs(e+delta)-abs(e))
        portfolio.append(abs(e+r+delta)-abs(e+r))
    lost = [p-a for p, a in zip(portfolio, account, strict=True)]
    return {"own_mwh": str(sum(account)), "portfolio_mwh": str(sum(portfolio)),
            "lost_offset_mwh": str(sum(lost)), "hourly_lost_offset_mwh": list(map(str, lost)),
            "hourly_portfolio_mwh": list(map(str, portfolio))}


def _contrast(before, after, recent, residuals):
    # One vote per historical date, using the least favourable of the three recent curves.
    move = similar_marginal._diff(after, before)
    own = {d: similar_marginal._diff(before, y) for d, y in recent.items()}
    account = {d: similar_marginal._loss(similar_marginal._diff(after, y))-similar_marginal._loss(own[d])
               for d, y in recent.items()}
    scenarios = []
    worst = []
    for day, rest in residuals.items():
        outcomes = {d: effects(e, rest, move) for d, e in own.items()}
        key = max(outcomes, key=lambda d: Decimal(outcomes[d]["portfolio_mwh"]))
        worst.append(Decimal(outcomes[key]["portfolio_mwh"]))
        scenarios.append({"day": day, "worst_account_day": key, **outcomes[key]})
    verdict = similar_marginal._verdict(worst, worst)
    stable = bool(worst) and sum(worst)-min(worst) < 0
    supported = verdict["status"] == "supported" and stable and max(account.values()) < 0
    return {"own_changes_mwh": {d: str(v) for d, v in account.items()},
            "scenarios": scenarios, "better_days": verdict["better"], "worse_days": verdict["worse"],
            "stable_without_best": stable, "supported": supported}


def evaluate(choice, local, audit, history, valid, quarantine, end):
    """Read-only diagnostic. Unsupported proposals never supply a replacement to another account."""
    result = {"version": VERSION, "preference": "equal"}
    if not local["adjusted"]:
        return {**result, "reason": "没有通过单户工况和影响检查的调权方案"}
    user, = local["adjusted"]
    row = local["users"][user]
    base = choice["predictions"]
    refs = choice["reference_dates"]
    preferred = refs[0 if row["direction"] == 1 else 1]
    dates = {date.fromisoformat(r["day"]) for r in row["checks"]}
    if (len(dates) != 3 or dates.intersection(refs) or dates.intersection(quarantine)
            or not dates <= valid[user] or max(dates) > end):
        raise ValueError("组合收益核查需要三次不同且已到件的独立同日型对照")
    pool = similar_marginal.scenario_pool(choice, local, [user], audit, history, valid, quarantine, end)
    support = portfolio_guard.coverage(pool, base)
    core = support["core"]
    result.update(user=user, single_day=str(preferred), dates=support["dates"], core_users=len(core),
                  account_days=sorted(map(str, dates)), fallback=support["fallback"])
    if support["fallback"] or user not in core:
        return {**result, "reason": "独立情景不足、共同覆盖不足或争议户不在共同名单，保留等权"}
    with localcontext() as ctx:
        ctx.prec = 60
        rest = [u for u in core if u != user]
        other_base = similar_marginal._sum([similar_marginal._curve(base[u]) for u in rest])
        residuals = {d: similar_marginal._diff(other_base, similar_marginal._sum([pool[d][u] for u in rest]))
                     for d in support["dates"]}
        recent = {str(d): history[user][d]["amounts"] for d in sorted(dates)}
        equal = similar_marginal._curve(base[user])
        tilt = similar_marginal._curve(local["predictions"][user])
        single = history[user][preferred]["amounts"]
        volume = similar_marginal._loss(similar_marginal._sum([similar_marginal._curve(v) for v in base.values()]))
        impact = similar_marginal._loss(similar_marginal._diff(single, equal))
        result["single_within_limit"] = bool(volume) and impact <= similar_consistency.MAX_USER*volume
        result["tilt_vs_equal"] = _contrast(equal, tilt, recent, residuals)
        result["single_vs_equal"] = _contrast(equal, single, recent, residuals)
        result["single_vs_tilt"] = _contrast(tilt, single, recent, residuals)
    if not result["tilt_vs_equal"]["supported"]:
        result["reason"] = "调权缺少稳定的单户与组合共同改善证据"
    elif local["marginal"]["users"][user]["status"] == "adverse":
        result["reason"] = "原组合情景与近期工况情景方向冲突，保留等权"
    elif (result["single_within_limit"] and result["single_vs_equal"]["supported"]
          and result["single_vs_tilt"]["supported"]):
        result.update(preference="single", reason="该户单日方案相对等权和调权均有稳定改善，待复核")
    else:
        result.update(preference="tilt", reason="局部调权有稳定改善，单日方案未通过全部检查，待复核")
    return result
