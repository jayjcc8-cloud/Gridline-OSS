"""Directional departures from the same three comparison weeks, before scoring."""

from decimal import Decimal, localcontext

from . import similar_balance, similar_stability


def _measure(users, curves):
    result = {"users": len(users), "direction": None}
    if len(users) < 5:
        return result
    # Aggregate each week first. A median of individual histories would combine
    # unrelated operating days and could manufacture an apparent group shift.
    original, *peers = [[sum(col) for col in zip(*(curves[u][i] for u in users), strict=True)]
                        for i in range(4)]
    scale = sum(map(abs, original))
    if not scale:
        return result
    gaps = [value-sorted(row)[1] for value, row in zip(original, zip(*peers, strict=True), strict=True)]
    net = sum(gaps)
    hours = sum(x*net > 0 for x in gaps)
    direction = 0
    if hours >= 16 and abs(net)*20 >= scale:
        direction = 1 if net > 0 else -1
    return dict(result, direction=direction, same_hours=hours, gap_mwh=str(net), base_mwh=str(scale))


def _compare(users, curves, frozen):
    full = _measure(users, curves)
    smaller = _measure([u for u in users if u not in frozen], curves)
    a, b = full["direction"], smaller["direction"]
    direction = None if a is None or b is None else a if a == b else 0
    return {"all": full, "without_leaders": smaller, "direction": direction}


def _consensus(items):
    votes = [item["direction"] for item in items if item["direction"] is not None]
    if len(votes) < 2:
        return None
    return 1 if votes.count(1) >= 2 else -1 if votes.count(-1) >= 2 else 0


def evaluate(choice, comparison, bands, history, valid, end, frozen):
    """Return a diagnostic on original, directly observed users only. Never fill a gap."""
    dates = comparison["dates"]
    report = {"dates": dates, "status": comparison["status"], "direction": None,
              "before_direction": None, "after_direction": None,
              "scope": "每组至少 5 户，原预测相对三周分时组总量中位数的净差达原绝对电量 5%，且至少 16 小时同向。"
                       "至少两个相同组在剔除两份前十名单前后均同向才确认跨组偏离。正为原选偏高，负为偏低。"
                       "仅表示历史差异。剔除后提示消失或证据不足均不能排除组合风险。"}
    if comparison["status"] != "compared":
        return report
    similar_stability.validate_peer_weeks(choice["reference_dates"], dates, end)
    with localcontext() as ctx:
        ctx.prec = 60
        curves = {u: [list(map(Decimal, choice["predictions"][u])), *(history[u][t]["amounts"] for t in dates)]
                  for u in similar_stability.direct_users(choice, history, valid)
                  if all(similar_stability.direct_sample(history, valid, u, t) for t in dates)}
        if any(len(row) != 24 for samples in curves.values() for row in samples):
            raise ValueError("跨组比较须使用完整的 24 小时曲线")
        if len(curves) != comparison["users"]:
            raise ValueError("跨周同户覆盖不一致")
        groups = {g: _compare([u for u in curves if bands[u] == g], curves, frozen) for g in similar_balance.BANDS}
        report.update(groups=groups, portfolio=_compare(list(curves), curves, frozen),
                      before_direction=_consensus(item["all"] for item in groups.values()),
                      after_direction=_consensus(item["without_leaders"] for item in groups.values()),
                      direction=_consensus(groups.values()))
        if report["direction"] is None:
            report["status"] = "insufficient_groups"
        return report
