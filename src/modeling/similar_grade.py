"""Scale a frozen correction for sparse Mondays and weekends. No new dates or automatic adoption."""

from decimal import ROUND_DOWN, Decimal, localcontext

from . import similar_decision, similar_marginal, similar_need

VERSION = "shared_correction_grade_v1"
LOW = Decimal(".25")
HIGH = Decimal(".50")
GRID = Decimal(".0001")


def _envelope(sensitivity):
    # One common scale preserves the six-hour shape and cancellations between accounts.
    limit = Decimal(1)
    hours = zip(sensitivity["minus_one_mwh"], sensitivity["net_mwh"], sensitivity["plus_one_mwh"], strict=True)
    for left, mid, right in hours:
        center = Decimal(mid)
        if center:
            limit = min(limit, Decimal(left)/center, Decimal(right)/center)
    return max(Decimal(0), limit).quantize(GRID, rounding=ROUND_DOWN)


def _sparse(block, need, choice, history, valid, refit):
    direct = {u: similar_marginal._curve(y) for u, y in choice["predictions"].items()
              if u not in choice["sample_fallbacks"]}
    mass = sum(similar_marginal._loss(y) for y in direct.values())
    total = sum(similar_marginal._loss(similar_marginal._curve(y)) for y in choice["predictions"].values())
    eligible = {r["day"]: r["thermal"] for r in need["comparisons"]}
    if (len(eligible) != need["weather_days"] or len(direct) < similar_decision.MIN_SHARE*len(valid)
            or not total or mass < Decimal(".95")*total):
        return Decimal(0), "直接覆盖不足或有对照日缺量", {}
    if not eligible:
        return LOW, "没有合格对照日，最多试算四分之一", {}
    check = similar_need._assess(block, direct, eligible, history, valid, refit, choice, sparse=True)
    if check["reason"] != "insufficient_days":
        return Decimal(0), "稀少对照的共同覆盖不足", check
    if check["worse"]:
        return Decimal(0), "存在原修正和剔除后重算均恶化的对照日", check
    if check["better"] == len(eligible) and not check["offset_risk"]:
        return HIGH, "所有可比日两种试算均改善，最多试算一半", check
    return LOW, "对照结论不一致或存在抵消风险，最多试算四分之一", check


def _grade(block, need, target, choice, history, valid, refit):
    cap, message, evidence = Decimal(0), need["message"], {}
    sensitivity = block["sensitivity"]
    if block["start"] != need["start"]:
        raise ValueError("分级修正与必要性检查的时段不一致")
    if sensitivity["status"] == "review":
        if need["reason"] == "supported":
            cap = Decimal(1)
        elif need["reason"] == "insufficient_days" and target in ("一", "六", "日"):
            cap, message, evidence = _sparse(block, need, choice, history, valid, refit)
    limit = _envelope(sensitivity) if 0 < cap < 1 else None
    scale = min(cap, limit) if limit is not None else cap
    if scale < cap:
        message += "，按预报扰动下最小同向幅度进一步缩减"
    return {"start": block["start"], "basis": need["reason"], "message": message,
            "action": "keep_original" if not scale else "full_review" if scale == 1 else "limited_trial",
            "cap": str(cap), "weather_limit": str(limit) if limit is not None else None,
            "scale": str(scale), "trial_net_mwh": [str(Decimal(x)*scale) for x in sensitivity["net_mwh"]],
            "sparse_check": evidence}


def evaluate(trial, choice, target, history, valid, refit):
    need = trial["necessity"]
    report = {"version": VERSION, "action": "manual_review", "target_kind": target, "blocks": []}
    if need["status"] != "trial":
        return {**report, "status": "unavailable", "message": need["message"]}
    with localcontext() as ctx:
        ctx.prec = 60
        blocks = [_grade(b, n, target, choice, history, valid, refit)
                  for b, n in zip(trial["blocks"], need["blocks"], strict=True)]
    return {**report, "status": "trial", "blocks": blocks,
            "message": "仅对原修正量分级试算，参考日、原权重、拒选及采纳状态不变"}
