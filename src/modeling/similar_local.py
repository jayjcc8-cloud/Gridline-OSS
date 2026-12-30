"""Hold the shared dates fixed. Test a bounded move only on directly implicated accounts."""

from datetime import date
from decimal import Decimal, localcontext

from . import similar_consistency, similar_marginal, similar_users

REASONS = {
    "missing": "缺少完整参考曲线，不补零",
    "fallback": "使用了补选日，无法直接比较共享双日",
    "single": "只有一个共享参考日",
    "edited": "共享日有修改或缺少完整原始记录",
    "signed": "含负电量，不能按用电规模判断",
    "no_pair_shift": "共享两日未出现倍数级变化，保留等权",
    "stale": "交付日距最后结算日超过七天",
    "sparse": "缺少三次有效同日型对照或最新对照已超过两天",
    "mixed": "近期对照不能一致支持同一个负荷水平",
    "hourly_conflict": "日电量支持调权，但未能在三次对照中逐次降低分时绝对差额，保留等权",
    "collective_review": "多户同时满足调权条件，暂停单户试算",
    "impact_review": "试算影响超限或组合基数为零",
    "level_support": "三次对照支持同一参考日，需另核组合影响",
}


def _blend(a, b, weight):
    return [(weight*x+(100-weight)*y)/100 for x, y in zip(a, b, strict=True)]


def _hourly_checks(a, b, curves, checks, direction):
    """Historical distances only. A curve with the right total can run at the wrong hours."""
    options = {"first": a, "second": b, "equal": _blend(a, b, 50)}
    if direction:
        options["tilt"] = _blend(a, b, 50+similar_users.STEP*direction)
    for check in checks:
        actual = curves[date.fromisoformat(check["day"])]
        gaps = {key: similar_marginal._loss(similar_marginal._diff(y, actual)) for key, y in options.items()}
        check["hourly_absolute_mwh"] = {key: str(value) for key, value in gaps.items()}


def _evidence(user, choice, history, valid, quarantine, calendar, day, end):
    refs = choice["reference_dates"]
    if user in choice["missing"]:
        return {"reason": "missing"}
    if user in choice["sample_fallbacks"]:
        return {"reason": "fallback"}
    if len(refs) != 2:
        return {"reason": "single"}
    curves = {d: history[user][d]["amounts"] for d in valid[user]-quarantine
              if d <= end and history[user][d].get("source_record_status", "VALID") == "VALID"
              and not history[user][d].get("sample_changes")}
    if any(d not in curves for d in refs):
        return {"reason": "edited"}
    a, b = (curves[d] for d in refs)
    info = {"reference_mwh": [str(sum(a)), str(sum(b))]}
    if min(a) < 0 or min(b) < 0:
        return {**info, "reason": "signed"}
    small, large = sorted((sum(a), sum(b)))
    if not large or large < similar_consistency.SCALE_FACTOR*small:
        return {**info, "reason": "no_pair_shift"}
    reason, sign, evidence = similar_users.scale_evidence(curves, calendar, refs, day, end)
    checks = evidence["checks"]
    if len(checks) == 3 and all(min(curves[date.fromisoformat(r["day"])]) >= 0 for r in checks):
        _hourly_checks(a, b, curves, checks, sign)
    return {**info, **evidence, "reason": reason, "direction": sign}


def evaluate(choice, checks, history, valid, quarantine, calendar, day, end, audit):
    refs = choice["reference_dates"]
    flagged = sorted({u for row in checks if row["day"] in refs for u in row.get("isolated_users", [])})
    base = choice["predictions"]
    predictions = dict(base)
    adjusted = []
    # Multiple simultaneous changes need a separate collective-risk decision.
    with localcontext() as ctx:
        ctx.prec = 60
        rows = {u: _evidence(u, choice, history, valid, quarantine, calendar, day, end) for u in flagged}
        moves = [u for u in rows if rows[u].get("direction")]
        for u in moves:
            row = rows[u]
            if len(moves) > 1:
                row["reason"] = "collective_review"
                continue
            gaps = [check["hourly_absolute_mwh"] for check in row["checks"]]
            if any(Decimal(r["tilt"]) >= Decimal(r["equal"]) for r in gaps):
                row["reason"] = "hourly_conflict"
                continue
            a, b = (history[u][d]["amounts"] for d in refs)
            old = list(map(Decimal, base[u]))
            if [(x+y)/2 for x, y in zip(a, b, strict=True)] != old:
                raise ValueError("局部调权无法复现原双日等权曲线")
            w = 50+similar_users.STEP*row["direction"]
            trial = _blend(a, b, w)
            delta = [x-y for x, y in zip(trial, old, strict=True)]
            volume = sum(abs(sum(map(Decimal, hour))) for hour in zip(*base.values(), strict=True))
            impact = sum(map(abs, delta))
            row.update(trial_weight_pct=[w, 100-w], trial_change_mwh=str(sum(delta)),
                       trial_absolute_mwh=str(impact), trial_share=str(impact/volume) if volume else None)
            if not volume or impact > similar_consistency.MAX_USER*volume:
                row["reason"] = "impact_review"
                continue
            predictions[u] = list(map(str, trial))
            adjusted.append(u)
    for row in rows.values():
        row["message"] = REASONS[row["reason"]]
    result = {"users": rows, "adjusted": adjusted, "unchanged": len(base)-len(adjusted), "predictions": predictions}
    if adjusted:
        stress = similar_marginal.stress(choice, result, audit, history, valid, quarantine, end)
        support = stress["support"]
        result["marginal"] = {"dates": support["dates"], "core_users": len(support["core"]),
                              "fallback": support["fallback"], "users": stress["users"], "keep": stress["keep"]}
    return result
