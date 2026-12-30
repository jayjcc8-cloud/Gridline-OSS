"""Compare each scored reference day with the winner before averaging or filling any gaps."""

from decimal import Decimal, localcontext
from math import fsum

MAX_LEVEL = Decimal(".10")
MAX_SHAPE = Decimal(".05")
MAX_USER = Decimal(".01")
SCALE_FACTOR = 2


def _ratio(value, base):
    return str(value/base) if base else None


def _contribution(user, left, right, gross, base):
    delta = [w-v for v, w in zip(left, right, strict=True)]
    peak = max(range(24), key=lambda i: abs(delta[i]))
    small, large = sorted((sum(map(abs, left)), sum(map(abs, right))))
    return {"scale_shift": large > 0 and large >= SCALE_FACTOR*small,
            "user_code": user, "gross_mwh": str(gross), "impact": _ratio(gross, base),
            "first_mwh": str(sum(left)), "other_mwh": str(sum(right)), "change_mwh": str(sum(delta)),
            "peak_hour": peak, "peak_change_mwh": str(delta[peak]),
            "first_all_zero": not any(left), "other_all_zero": not any(right)}


def compare_curves(a, b, users):
    x, y = [Decimal(0)]*24, [Decimal(0)]*24
    changes = []
    for u in users:
        left, right = a[u], b[u]
        if len(left) != 24 or len(right) != 24:
            raise ValueError("候选日对照要求两天各有完整的 24 小时")
        gross = Decimal(0)
        for i, (v, w) in enumerate(zip(left, right, strict=True)):
            x[i] += v
            y[i] += w
            gross += abs(w-v)
        changes.append((gross, u, sum(right)-sum(left)))
    changes.sort(key=lambda r: (-r[0], r[1]))
    total = sum(r[0] for r in changes)
    delta = [w-v for v, w in zip(x, y, strict=True)]
    peak = max(range(24), key=lambda i: abs(delta[i]))
    sx, sy = sum(map(abs, x)), sum(map(abs, y))
    base = (sx+sy)/2
    # Cross-multiply before dividing. Pure proportional scaling has zero shape distance.
    shape = _ratio(sum(abs(v*sy-w*sx) for v, w in zip(x, y, strict=True)), 2*sx*sy)
    absolute = sum(map(abs, delta))
    # Retain every material contributor even when three larger accounts moved in opposite directions.
    contributors = [_contribution(u, a[u], b[u], gross, base)
                    for i, (gross, u, _) in enumerate(changes)
                    if gross and (i < 3 or (base and gross > MAX_USER*base))]
    return {"first_mwh": str(sum(x)), "other_mwh": str(sum(y)), "change_mwh": str(sum(delta)),
            "hourly_change_mwh": list(map(str, delta)), "peak_hour": peak, "peak_change_mwh": str(delta[peak]),
            "level_gap": _ratio(abs(sum(delta)), base), "hourly_gap": _ratio(absolute, base), "shape_gap": shape,
            "gross_gap": _ratio(total, base), "cancelled_share": _ratio(total-absolute, total),
            "users_up": sum(v > 0 for _, _, v in changes), "users_down": sum(v < 0 for _, _, v in changes),
            "top_changes": contributors}


def comparisons(ranking, history, valid, masses):
    if len(ranking) < 2:
        return []
    first = ranking[0]["day"]
    total = fsum(masses.values())
    left = {u: history[u][first]["amounts"] for u in valid if first in valid[u]}
    result = []
    with localcontext() as ctx:
        ctx.prec = 60
        for row in ranking[1:]:
            other = row["day"]
            users = sorted(u for u in left if other in valid[u])
            right = {u: history[u][other]["amounts"] for u in users}
            share = fsum(masses[u] for u in users)/total if total else 0
            result.append({"first": str(first), "other": str(other), "users": len(users),
                           "mass_share": share, **compare_curves(left, right, users)})
    return result


def assess(pair, members, min_share, max_hourly, *, direct=True):
    reasons = []
    if pair["users"] < min_share*members or pair["mass_share"] < min_share:
        reasons.append("共同直接覆盖户数或近期电量不足" if direct else "共同覆盖户数或近期电量不足")
    material = [r for r in pair["top_changes"] if r["impact"] is not None and Decimal(r["impact"]) > MAX_USER]
    shifts = [r["user_code"] for r in material if r["scale_shift"]]
    if not pair["users"]:
        reasons.append("两天没有共同有效用户")
    elif pair["shape_gap"] is None:
        reasons.append("至少一天组合曲线全零，无法核对形态")
    else:
        if Decimal(pair["level_gap"]) > MAX_LEVEL:
            reasons.append(f"日电量差异超过 {MAX_LEVEL:.0%}")
        if Decimal(pair["shape_gap"]) > MAX_SHAPE:
            reasons.append(f"归一化形态差异超过 {MAX_SHAPE:.0%}")
        if Decimal(pair["hourly_gap"]) > max_hourly:
            reasons.append(f"分时差异超过 {max_hourly:.0%}，重点核对 {pair['peak_hour']:02d} 时")
        if shifts:
            reasons.append(f"{len(shifts)} 户逐时绝对差额各超过组合基数的 {MAX_USER:.0%}，"
                           f"且较高日用电规模至少为较低日的 {SCALE_FACTOR} 倍")
    return {**pair, "status": "review" if reasons else "ready", "reasons": reasons,
            "material_users": len(material), "scale_shift_users": shifts}
