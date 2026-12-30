"""Read-only subtotal for sparse Mondays and weekends, using disjoint calendar weeks."""

from decimal import Decimal, localcontext
from itertools import combinations
from math import fsum
from statistics import median

from . import similar_consistency, similar_decision, similar_marginal
from .load_patterns import DAY, calendar_plan

VERSION = "portfolio_synthetic_reference_v1"
MIN_WEEKS = 3


def _center(curves):
    return [median(col) for col in zip(*curves, strict=True)]


def _product(level, factors):
    return [x*y for x, y in zip(level, factors, strict=True)]


def _stress(anchors, ratios, trial):
    """Hold membership fixed. Delete one recent day or one historical week at a time."""
    checks = []
    for source, rows in (("anchor", anchors), ("week", ratios)):
        for d in rows:
            rest = _center([v for k, v in rows.items() if k != d])
            alt = (_product(rest, _center(ratios.values())) if source == "anchor"
                   else _product(_center(anchors.values()), rest))
            gaps = [abs(x-y) for x, y in zip(alt, trial, strict=True)]
            checks.append({"source": source, "without": d, "hourly_gap": str(sum(gaps)/sum(trial)),
                           "peak_hour": gaps.index(max(gaps)), "peak_mwh": str(max(gaps))})
    return checks


def evaluate(day, end, target, calendar, history, valid, masses, quarantine, workdays, original_dates):
    result = {"version": VERSION, "status": "unavailable", "action": "manual_review",
              "target_kind": target, "last": end, "members": len(valid)}

    def stop(code, reason):
        return {**result, "reason": code, "message": reason}

    if target not in ("一", "六", "日"):
        return stop("day_type", "仅试算周一、周六和周日")
    if not end < day <= end+similar_decision.MAX_GAP_DAYS*DAY:
        return stop("stale", "最后结算日距交付日须为一至七天")
    visible = {d: k for d, k in calendar.items() if end-similar_decision.AGE_SCALE*DAY <= d <= end}
    _, pairs = calendar_plan(visible)
    mass = fsum(masses.values())

    def share(users):
        return fsum(masses[u] for u in users)/mass if mass else 0

    def enough(users):
        return len(users) >= similar_decision.MIN_SHARE*len(valid) and share(users) >= similar_decision.MIN_SHARE

    clean = {}
    for d, kind in visible.items():
        if kind not in ("工", target) or d in quarantine:
            continue
        users = {u for u in valid if d in valid[u]
                 and history[u][d].get("source_record_status", "VALID") == "VALID"
                 and not history[u][d].get("sample_changes")}
        if enough(users):
            clean[d] = users

    recent = sorted(d for d in clean if visible[d] == "工" and 1 <= d.weekday() <= 4 and d > end-7*DAY)
    result["anchors"] = recent
    if len(recent) < 2:
        return stop("anchors", "最近七个结算自然日内，覆盖达标的普通工作日不足两天")
    # Even if the most recent week has enough data, it cannot also vote for a day-type ratio.
    first_week = recent[0]-recent[0].weekday()*DAY
    weeks = []
    for (d,), refs, monday in pairs[target]:
        ordinary = [t for t in refs if t in clean]
        if monday < first_week and d in clean and len(ordinary) >= 3:
            weeks.append({"day": d, "ordinary": ordinary})
    result["weeks"] = weeks
    if len(weeks) < MIN_WEEKS:
        return stop("weeks", "扣除近期基准所在周后，独立配对周不足三周")
    dates = recent+[d for w in weeks for d in [w["day"], *w["ordinary"]]]
    users = sorted(set.intersection(*(clean[d] for d in dates)))
    result.update(covered=len(users), mass_share=share(users), excluded_users=sorted(set(valid)-set(users)))
    if not enough(users):
        return stop("coverage", "全期共同原始曲线的户数或近期电量覆盖不足 95%")

    with localcontext() as ctx:
        ctx.prec = 40
        totals = {d: similar_marginal._sum([history[u][d]["amounts"] for u in users]) for d in dates}
        if any(min(v) <= 0 for v in totals.values()):
            return stop("nonpositive", "组合存在非正时段，不能可靠计算日型比例")
        synthesis = compose(totals, recent, weeks)
        stress = synthesis["stress"]
        warnings = []
        checks = []
        for a, b in combinations(recent, 2):
            left, right = ({u: history[u][d]["amounts"] for u in users} for d in (a, b))
            pair = similar_consistency.compare_curves(left, right, users)
            check = similar_consistency.assess({**pair, "users": len(users), "mass_share": share(users)},
                                               len(valid), similar_decision.MIN_SHARE, similar_decision.MAX_DIVERGENCE)
            checks.append({"days": [a, b], "hourly_gap": check["hourly_gap"],
                           "scale_shift_users": check["scale_shift_users"], "reasons": check["reasons"]})
        if any(c["reasons"] for c in checks):
            warnings.append("近期工作日负荷或大户规模不一致，须复核")
        if any(Decimal(c["hourly_gap"]) > similar_decision.MAX_DIVERGENCE for c in stress):
            warnings.append("删除单日或单周后分时差异超过 10%")
        weather = [{"day": r["day"], "thermal": similar_decision.thermal(r["today"], r["previous"])
                    if "score" in r else None} for r in workdays if r["day"] in recent]
        if not any(r["thermal"] is not None and r["thermal"] <= similar_decision.MAX_THERMAL for r in weather):
            warnings.append("近期工作日缺少接近目标天气的样本")
        comparison = {"dates": original_dates, "status": "unavailable"}
        if original_dates and all(set(users) <= clean.get(d, set()) for d in original_dates):
            base = [sum(col)/len(original_dates) for col in zip(*(
                similar_marginal._sum([history[u][d]["amounts"] for u in users]) for d in original_dates
            ), strict=True)]
            comparison.update(status="compared", **similar_decision.hourly_difference(
                list(map(Decimal, synthesis["trial_hours"])), base))
            up, down = comparison["hours_up"], comparison["hours_down"]
            if max(up, down) >= 18:
                side = "高于" if up > down else "低于"
                warnings.append(f"合成曲线有 {max(up, down)} 小时{side}原选日，存在同向偏移风险")
            if comparison["divergence"] is None or Decimal(comparison["divergence"]) > similar_decision.MAX_DIVERGENCE:
                warnings.append("与原选日分时差异超过 10% 或对照基数为零")
        else:
            warnings.append("原选日超出近期窗口或同一批用户缺少完整原始曲线，无法对照")
        return {**result, **synthesis, "vs_original": comparison, "status": "trial", "anchor_checks": checks, "anchor_weather": weather,
                "warnings": warnings, "message": "仅为共同覆盖户的合成小计，未做温度修正，不可直接采纳"}


def compose(totals, recent, weeks):
    """Reapply an already frozen date plan to the same roster across every input day."""
    with localcontext() as ctx:
        ctx.prec = 40
        anchors = {d: totals[d] for d in recent}
        ratios = {}
        for w in weeks:
            d = w["day"]
            ordinary = _center([totals[t] for t in w["ordinary"]])
            ratios[d] = [x/y for x, y in zip(totals[d], ordinary, strict=True)]
        level, factors = _center(anchors.values()), _center(ratios.values())
        trial = _product(level, factors)
        return {"weeks": [{**w, "hourly_ratios": list(map(str, ratios[w["day"]]))} for w in weeks],
                "anchor_hours": list(map(str, level)), "hourly_ratios": list(map(str, factors)),
                "trial_hours": list(map(str, trial)), "stress": _stress(anchors, ratios, trial)}
