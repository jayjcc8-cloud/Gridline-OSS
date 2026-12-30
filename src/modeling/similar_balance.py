"""Read-only account allocation experiment. Never replace the shared-day forecast."""

from collections import defaultdict
from decimal import Decimal, localcontext

from . import direct_load, similar_marginal, similar_stability

PEER_VERSION = "shared_day_peer_balance_v1"
SCALE = 10**9  # Integer moves in 1e-9 MWh. Never round the original load.
BANDS = ("low", "medium", "high")


def leaders(predictions, masses):
    """Rank before scoring, including users who might later lack actuals."""
    def top(values):
        return sorted((u for u in predictions if values[u] > 0), key=lambda u: (-values[u], u))[:10]

    return top({u: sum(abs(Decimal(x)) for x in curve) for u, curve in predictions.items()}), top(masses)


def limits(choice, bands, history, valid, calendar, end, target, day, cities, observed, issued):
    """Half the signed model difference, before pairing opposing moves."""
    cache = defaultdict(dict)
    moves = {}
    fitted = weather = 0
    for u, base in choice["predictions"].items():
        if bands[u] not in BANDS or u in choice["sample_fallbacks"]:
            continue
        city = cities[u]
        curves = {t: list(map(float, history[u][t]["amounts"])) for t in valid[u] if t <= end}
        model = direct_load.predict(curves, calendar, end, target, observed.get(city, {}),
                                    issued.get(city, {}).get(day), cache[city])
        if "stages" not in model:
            continue
        fitted += 1
        weather += int(model["weather"])
        moves[u] = [int((b-a)*SCALE/2) if min(a, b) > 0 else 0 for a, b in
                    zip(map(Decimal, base), map(Decimal, model["stages"]["direct"]), strict=True)]
    return moves, {"fitted": fitted, "with_weather": weather}


def peer_limits(choice, comparison, bands, history, valid, end):
    """Move at most halfway to the hourly median of the three fixed comparison weeks."""
    if comparison["status"] != "compared":
        return {}
    dates = comparison["dates"]
    refs = choice["reference_dates"]
    similar_stability.validate_peer_weeks(refs, dates, end)
    moves = {}
    for u, base in choice["predictions"].items():
        if bands[u] not in BANDS or u in choice["sample_fallbacks"]:
            continue
        if not all(similar_stability.direct_sample(history, valid, u, d) for d in [end, *refs, *dates]):
            continue
        curves = [history[u][d]["amounts"] for d in [*dates, *refs]]
        row = []
        for x, *values in zip(map(Decimal, base), *curves, strict=True):
            if x <= 0 or min(values) <= 0:
                row.append(0)
            else:
                median = sorted(values[:3])[1]
                row.append(int((median-x)*SCALE/2))
        moves[u] = row
    return moves


def match(moves, bands):
    """Only shrink the larger side, independently for each weekly band and hour."""
    if any(bands[u] not in BANDS or len(row) != 24 for u, row in moves.items()):
        raise ValueError("配平需要有效周波动分组和完整 24 时调整量")
    return match_groups(moves, bands)


def match_groups(moves, labels):
    """Match signed integer limits deterministically within each group and hour."""
    groups = defaultdict(list)
    for u in sorted(moves):
        if not labels.get(u) or len(moves[u]) != 24:
            raise ValueError("配平需要有效分组和完整 24 时调整量")
        groups[labels[u]].append(u)
    result = {u: [0]*24 for u in moves}
    for users in groups.values():
        for hour in range(24):
            up, down = [], []
            for u in users:
                q = moves[u][hour]
                if q:
                    (up if q > 0 else down).append((u, abs(q)))
            pos, neg = sum(v for _, v in up), sum(v for _, v in down)
            target = min(pos, neg)
            if not target:
                continue
            for direction, rows, total in ((1, up, pos), (-1, down, neg)):
                for u, amount in _allocate(rows, total, target):
                    result[u][hour] = direction*amount
    return result


def _allocate(rows, total, target):
    # Carry integer remainders in stable account order. The last remainder is zero.
    carry = 0
    for u, value in rows:
        amount, carry = divmod(value*target+carry, total)
        if amount:
            yield u, amount


def agreement(predictions, peer, model, balanced, frozen):
    """Test a bounded net change on top of the protected, zero-sum peer moves.

    Both signals must survive removal of all leaders. Neither the ranking nor
    the protected baseline sees the allocation. Inputs and moves are pre-score.
    """
    common = sorted(peer.keys() & model.keys())
    remaining = [u for u in common if u not in frozen]
    trial = {u: list(row) for u, row in balanced.items()}
    hours = []
    for h in range(24):
        sums = [sum(moves[u][h] for u in users) for users in (common, remaining) for moves in (peer, model)]
        row = {"hour": h, "signals_mwh": [str(Decimal(v)/SCALE) for v in sums],
               "net_mwh": "0", "participants": 0}
        hours.append(row)
        if not remaining or min(sums) <= 0 <= max(sums):
            row["reason"] = "disagree" if remaining else "insufficient"
            continue
        sign = 1 if sums[0] > 0 else -1
        room = []
        for u in remaining:
            bound = min(sign*peer[u][h], sign*model[u][h]) - abs(balanced[u][h])
            if bound > 0:
                room.append((u, bound))
        total = sum(v for _, v in room)
        volume = sum(abs(Decimal(predictions[u][h])) for u in remaining)
        cap = int(volume*SCALE*3/100)
        target = min(total, cap, *map(abs, sums))
        row.update(cap_mwh=str(Decimal(cap)/SCALE), candidates=len(room))
        if not target:
            row["reason"] = "no_room"
            continue
        allocation = dict(_allocate(room, total, target))
        if len(allocation) < 5 or max(allocation.values())*2 >= target:
            row["reason"] = "concentrated"
            continue
        for u, amount in allocation.items():
            trial[u][h] += sign*amount
        row.update(reason="trial", net_mwh=str(Decimal(sign*target)/SCALE), participants=len(allocation))
    return trial, {"scope": "仅做偏差诊断。信号依次为跨周、模型、剔除大户后跨周及模型。未应用净调整。",
                   "common": len(common), "without_leaders": len(remaining), "hours": hours}


def peer_trial(choice, comparison, bands, history, valid, end, *, curves=False, direction=None):
    """An opt-in experiment. The immutable shared-day curves are never modified."""
    with localcontext() as ctx:
        ctx.prec = 60
        limits = peer_limits(choice, comparison, bands, history, valid, end)
        moves = match(limits, bands)
        changed = {u: row for u, row in moves.items() if any(row)}
        stats = {}
        for band in BANDS:
            users = [u for u in limits if bands[u] == band]
            if not users:
                continue
            original = list(zip(*(limits[u] for u in users), strict=True))
            balanced = list(zip(*(moves[u] for u in users), strict=True))
            if any(sum(col) for col in balanced):
                raise ValueError("跨周试验不能改变分组逐时合计")
            stats[band] = {"eligible": len(users), "changed_users": sum(u in changed for u in users),
                           "before_net_mwh": [str(Decimal(sum(col))/SCALE) for col in original],
                           "gross_mwh": str(Decimal(sum(abs(v) for col in balanced for v in col))/SCALE)}
        exposure = similar_marginal.move_exposure(
            {u: [Decimal(x)/SCALE for x in row] for u, row in limits.items() if any(row)}, bands, "peer")
        report = {"version": PEER_VERSION, "comparison": comparison["status"], "dates": comparison["dates"],
                  "scope": "分组逐时合计保持不变。仅试算，不替换原选日或预测。缺对照时沿用原值。",
                  "eligible": len(limits), "changed_users": len(changed), "groups": stats,
                  "before_alerts": [{k: row[k] for k in ("band", "hour", "up", "down", "kind", "net", "top")}
                                    for row in exposure["rows"] if row["kind"] in ("broad", "concentrated")]}
        if direction is not None:
            model, frozen = direction
            protected = protect(moves, bands, frozen)
            _, report["agreement"] = agreement(choice["predictions"], limits, model, protected, frozen)
            report["cap_check"] = cap_check(choice["predictions"], moves, protected, bands, frozen)
        if curves:
            predictions = dict(choice["predictions"])
            for u, row in changed.items():
                predictions[u] = [format(Decimal(x)+Decimal(v)/SCALE, "f")
                                  for x, v in zip(predictions[u], row, strict=True)]
            report.update(predictions=predictions, bands={u: bands[u] for u in limits})
        return report


def protect(balanced, bands, frozen):
    """Re-match existing moves only. No new or larger moves on remaining accounts."""
    return match({u: row for u, row in balanced.items() if u not in frozen}, bands)


def cap_protected(predictions, protected, bands):
    """Shrink already protected moves to 10% of each positive forecast, then restore balance."""
    clipped = {}
    with localcontext() as ctx:
        ctx.prec = 60
        for u, row in protected.items():
            curve = list(map(Decimal, predictions[u]))
            limits = [max(0, int(x*SCALE/10)) for x in curve]
            moves = [max(-limit, min(limit, q)) for q, limit in zip(row, limits, strict=True)]
            # Negative hours can reduce the daily net. Bound total movement so even
            # asymmetric shrinking in match() cannot break the daily limit.
            budget = max(0, int(sum(curve)*SCALE/10))
            gross = sum(map(abs, moves))
            if gross > budget:
                moves = [(1 if q > 0 else -1)*(abs(q)*budget//gross) for q in moves]
            clipped[u] = moves
    return match(clipped, bands)


def _describe(changes, frozen=None):
    gross = {u: sum(map(abs, row)) for u, row in changes.items() if any(row)}
    report = {"changed_users": len(gross), "gross_mwh": str(Decimal(sum(gross.values()))/SCALE),
              "max_user_mwh": str(Decimal(max(gross.values(), default=0))/SCALE)}
    if frozen is not None:
        report["changed_leaders"] = len(frozen.intersection(gross))
    return report


def cap_check(predictions, original, protected, bands, frozen):
    """A pre-score bound on each account's change in summed hourly absolute error."""
    capped = cap_protected(predictions, protected, bands)
    return {"scope": "跨周试算先冻结两份前十名单并重新配平，再按逐时正电量和全天正净电量的 10% 限幅并配平。"
                     "单户上界指逐时绝对误差之和最多变化多少，不能判断改善方向。未应用调整。",
            "original": _describe(original, frozen), "protected": _describe(protected, frozen),
            "capped": _describe(capped, frozen)}


def synchronous(balanced, bands, leaders):
    """Hold the factor constant across each affected band and the entire day.

    Applying 1/2 without hourly rounding preserves the hourly group sums and
    bounds each account's absolute error by the mean of the two endpoint losses.
    """
    affected = {bands[u] for u in leaders if u in balanced and any(balanced[u])}
    return sorted(affected), {u: [Decimal(x)/2 for x in row] if bands[u] in affected else list(row)
                              for u, row in balanced.items()}


def diagnostic(choice, masses, bands, history, valid, calendar, end, target, day, cities, observed, issued):
    predicted, recent = leaders(choice["predictions"], masses)
    frozen = set(predicted) | set(recent)
    moves, stats = limits(choice, bands, history, valid, calendar, end, target, day, cities, observed, issued)
    initial = match(moves, bands)
    guarded = protect(initial, bands, frozen)
    affected, reduced = synchronous(initial, bands, frozen)

    report = {
        "scope": "仅试算已预测户。比较冻结两份前十名单与涉及分组全天减半。各组每小时净调整为零，未应用调整。",
        "by_prediction": predicted, "by_recent": recent, "protected_users": len(frozen),
        **stats, "before": _describe(initial), "protected": _describe(guarded),
        "synchronous": {**_describe(reduced), "halved_bands": affected},
    }
    return report, (moves, frozen)
