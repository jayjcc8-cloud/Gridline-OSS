"""Check a runner-up against other calendar weeks without using either selected week as evidence."""

from decimal import Decimal, localcontext

from . import similar_decision, similar_stability


def _dates(audit, selected, end):
    seen, result = set(), []
    for row in similar_stability.other_weeks(audit, selected):
        day = row["day"]
        if day > end:
            raise ValueError("次选对照日超出负荷截止")
        week = day.isocalendar()[:2]
        if week not in seen:
            seen.add(week)
            result.append(day)
            if len(result) == 3:
                break
    return result


def _votes(users, base, trial, history, dates, delta):
    if not users:
        return [[] for _ in range(24)]
    before, after = ([sum(col) for col in zip(*(curves[u] for u in users), strict=True)] for curves in (base, trial))
    peers = [[sum(col) for col in zip(*(history[u][day]["amounts"] for u in users), strict=True)] for day in dates]
    if any(len(curve) != 24 for curve in [before, after, *peers]):
        raise ValueError("次选对照需要完整的 24 小时曲线")
    votes = []
    for h, (a, b) in enumerate(zip(before, after, strict=True)):
        matches = []
        if (b-a)*delta[h] > 0:
            matches = [d for d, curve in zip(dates, peers, strict=True) if abs(b-curve[h]) < abs(a-curve[h])]
        votes.append(matches)
    return votes


def evaluate(audit, choice, trial, history, valid, end, leaders):
    """Only the original prediction cohort determines coverage and the sign of each adjustment."""
    report = {"status": trial["status"], "dates": [], "supported_hours": [], "robust_hours": [],
              "scope": "排除首选与次选所在周，按原排名另取三周。支持表示试算更接近至少两周的同户组合，"
                       "且同户变动与全部预测户同向。严格支持要求剔除两份前十户后仍获相同至少两周支持。"
                       "仅比较已知负荷，不代表交付日误差下降。"}
    if trial["status"] != "compared":
        return report
    selected = [*choice["reference_dates"], trial["second"]]
    if len(selected) != 2 or len(set(selected)) != 2 or max(selected) > end or trial["original"] != selected[:1]:
        raise ValueError("次选与首选须为截止内两个不同日期")
    delta = list(map(Decimal, trial["hourly_change_mwh"]))
    if len(delta) != 24:
        raise ValueError("次选对照需要完整的 24 小时变化量")
    report["changed_hours"] = [h for h, value in enumerate(delta) if value]
    dates = _dates(audit, selected, end)
    report["dates"] = dates
    if len(dates) < 3:
        return dict(report, status="insufficient_weeks")
    similar_stability.validate_peer_weeks(selected, dates, end)
    with localcontext() as ctx:
        ctx.prec = 60
        base = {u: list(map(Decimal, row)) for u, row in choice["predictions"].items()}
        trial_rows = {u: list(map(Decimal, row)) for u, row in trial["predictions"].items()}
        if base.keys() != trial_rows.keys():
            raise ValueError("次选对照必须保持全部原预测户")
        users = [u for u in trial["direct_users"] if all(
            similar_stability.direct_sample(history, valid, u, d) for d in dates)]
        mass = {u: sum(map(abs, row)) for u, row in base.items()}
        total = sum(mass.values())
        covered = sum(mass[u] for u in users)
        remaining = [u for u in users if u not in leaders]
        report.update(common=len(users), without_leaders=len(remaining),
                      volume_share=str(covered/total) if total else None)
        limit = Decimal(str(similar_decision.MIN_SHARE))
        if not total or len(users) < limit*len(base) or covered < limit*total:
            return dict(report, status="coverage")
        full = _votes(users, base, trial_rows, history, dates, delta)
        smaller = _votes(remaining, base, trial_rows, history, dates, delta)
        report["supported_hours"] = [h for h, votes in enumerate(full) if len(votes) >= 2]
        report["robust_hours"] = [h for h, votes in enumerate(smaller) if len(set(votes) & set(full[h])) >= 2]
        report.update(status="compared", votes=full, votes_without_leaders=smaller)
        report["absolute_change_mwh"] = str(sum(map(abs, delta)))
        report["unsupported_change_mwh"] = str(sum(abs(z) for h, z in enumerate(delta)
                                                   if h not in report["supported_hours"]))
        report["without_robust_support_mwh"] = str(sum(abs(z) for h, z in enumerate(delta)
                                                       if h not in report["robust_hours"]))
        return report
