"""Explain the shared-day decision using only information in the original selection pack."""

from datetime import date, datetime, timedelta
from decimal import Decimal

from ..amounts import exact_difference, exact_sum
from ..markets import LOCAL
from ..markets.day_types import known_day_type
from . import similar_consistency

VERSION = "similar_decision_v4"
MIN_SHARE = .95
AGE_SCALE = 28
SECOND_GAP = .5
MAX_GAP_DAYS = 7
MAX_THERMAL = 4
MAX_DIVERGENCE = Decimal(".10")
SINGLE_PEERS = 3
SINGLE_MIN_SUPPORT = 2


def ordered(rows):
    return sorted((v for v in rows if "score" in v), key=lambda x: (x["score"], x["age"]))


def selected(ranking):
    return [v["day"] for v in ranking[:2] if v["score"] <= ranking[0]["score"]+SECOND_GAP]


def user_dates(choice, user, available):
    """Recover the shared days and exact fills recorded by V3, without selecting new days."""
    refs = choice["reference_dates"]
    used = [d for d in refs if d in available]
    used.extend(choice["sample_fallbacks"].get(user, ()))
    if len(used) != len(refs) or len(set(used)) != len(used) or not set(used) <= available:
        raise ValueError("选日及补选来源与有效样本不符")
    return used


def thermal(today, previous):
    return (3*today+previous)/4 if previous is not None else today


def explain_rows(audit, members):
    ranking = ordered(audit["candidates"])
    picks = audit["choices"].get("similar", [])
    if ranking and selected(ranking) != picks:
        raise ValueError("候选排序与留样参考日不符")
    rows = []
    for n, v in enumerate(ranking, 1):
        gap = v["score"]-ranking[0]["score"]
        if n == 1:
            why = "综合距离最小"
            if len(ranking) > 1 and ranking[1]["score"] == v["score"]:
                why += "，同分取较近日期"
        elif v["day"] in picks:
            why = f"与首名相差 {gap:.4f}，在 {SECOND_GAP} 以内，双日等权"
        elif v["score"] > ranking[0]["score"]+SECOND_GAP:
            why = f"与首名相差 {gap:.4f}，超过 {SECOND_GAP}"
        else:
            why = "分差合格，仅取前两名"
        rows.append({**v, "rank": n, "thermal": thermal(v["today"], v["previous"]), "gap": gap,
                     "weight": 1/len(picks) if v["day"] in picks else 0, "explanation": why})
    for v in audit["candidates"]:
        if "score" in v:
            continue
        chosen = v["day"] in picks
        if v["reason"] == "负荷覆盖不足":
            why = "、".join(k for k, value in (("户数", v["covered"]/members), ("近期电量", v["share"]))
                           if value < MIN_SHARE) + f"覆盖低于 {MIN_SHARE:.0%}"
        elif v["reason"] != "气温资料不足":
            why = v["reason"]
        elif chosen:
            why = "无可评分日期，退回最近合格同日型"
        elif audit["weather_share"] < MIN_SHARE:
            why = f"目标预报覆盖低于 {MIN_SHARE:.0%}"
        else:
            why = "历史气温资料不齐"
        rows.append({**v, "rank": None, "weight": int(chosen), "explanation": why})
    return rows


class NoReference(ValueError):
    """The request was valid but cannot produce a reference curve."""

    def __init__(self, code, reason, rows=(), quarantine=()):
        super().__init__(reason)
        self.decision = {"version": VERSION, "status": "unavailable", "selection_status": "unavailable",
                         "reasons": [{"code": code, "message": reason}], "candidates": list(rows),
                         "quarantined_dates": sorted(quarantine)}


def recent_comparison(choice, recent):
    """Compare fixed, directly covered users. Neither method can substitute another date here."""
    a, b = choice["predictions"], recent["predictions"]
    users = sorted((a.keys() & b.keys()) - choice["sample_fallbacks"].keys() - recent["sample_fallbacks"].keys())
    result = {"day": recent["reference_dates"][0], "users": len(users)}
    if not users:
        return result
    changes = []
    for u in users:
        if len(a[u]) != 24 or len(b[u]) != 24:
            raise ValueError("对照曲线应为完整的 24 小时")
        changes.append(exact_difference(Decimal(exact_sum(a[u])), Decimal(exact_sum(b[u]))))
    x, y = [[Decimal(exact_sum(col)) for col in zip(*(p[u] for u in users), strict=True)] for p in (a, b)]
    return {**result, **hourly_difference(x, y),
            "users_up": sum(v > 0 for v in changes), "users_down": sum(v < 0 for v in changes)}


def hourly_difference(x, y):
    """Compare two subtotals already aligned to the same measured customers."""
    delta = [exact_difference(s, r) for s, r in zip(x, y, strict=True)]
    base = Decimal(exact_sum(v.copy_abs() for v in y))
    absolute = Decimal(exact_sum(v.copy_abs() for v in delta))
    peak = max(range(24), key=lambda i: delta[i].copy_abs())
    return {"daily_change_mwh": exact_sum(delta), "hourly_change_mwh": list(map(str, delta)),
            "hours_up": sum(v > 0 for v in delta), "hours_down": sum(v < 0 for v in delta),
            "peak_hour": peak, "peak_change_mwh": str(delta[peak]),
            "divergence": str(absolute/base) if base else None}


def rationale(rows, chosen, recent, recent_label="最近合格同日型"):
    if not chosen[0]["rank"]:
        return f"没有可按气温评分的日期，采用最近合格同日型 {recent}。"
    best = chosen[0]
    text = (f"{best['day']} 排名第一，气温距离 {best['thermal']:.3f} 加时间扣分 "
            f"{best['age_penalty']:.3f}，综合距离 {best['score']:.3f}。")
    if len(chosen) == 2:
        text += f"{chosen[1]['day']} {chosen[1]['explanation']}。"
    elif len(rows) > 1 and rows[1]["rank"]:
        text += f"第二名 {rows[1]['explanation']}，仅选首日。"
    else:
        text += "仅有一天可评分。"
    if recent != best["day"]:
        alt = next(r for r in rows if r["day"] == recent)
        if alt["rank"]:
            text += (f"{recent_label} {recent} 的气温距离 {alt['thermal']:.3f}，"
                     f"综合距离 {alt['score']:.3f}，排名第 {alt['rank']}。")
        else:
            text += f"{recent_label} {recent} {alt['explanation']}。"
    return text


def consistency_text(chosen, status):
    if status in ("single", "not_checked"):
        return ""
    pair = chosen[1]["vs_first"]
    if pair["shape_gap"] is None:
        return "两天缺少可比较的非零组合曲线。"
    return (f"两天共同直接覆盖 {pair['users']} 户，日电量差异 {Decimal(pair['level_gap']):.2%}，"
            f"分时差异 {Decimal(pair['hourly_gap']):.2%}，形态差异 {Decimal(pair['shape_gap']):.2%}。"
            f"逐户逐时差异 {Decimal(pair['gross_gap']):.2%}，其中 {pair['material_users']} 户超过单户提示线。")


def horizons(origin):
    """Use the local information cutoff, even when the candidate was amended later."""
    day, last = (date.fromisoformat(origin[k]) for k in ("day", "last"))
    cutoff = datetime.fromisoformat(origin["cutoff"]).astimezone(LOCAL).date()
    return {"settlement_lag_days": (cutoff-last).days, "lead_days": (day-cutoff).days,
            "last_to_delivery_days": (day-last).days}


def load_end(pack):
    """V1 only recorded the source date. Its last non-quarantined date is an upper bound."""
    received = date.fromisoformat(pack["origin"]["last"])
    excluded = set(map(str, pack.get("quarantined_dates", ())))
    if "load_through" in pack:
        end = date.fromisoformat(pack["load_through"])
        if end > received or str(end) in excluded:
            raise ValueError("可用负荷截止日超出到件范围或已隔离")
        return end
    while str(received) in excluded:
        received -= timedelta(days=1)
    return received


def load_timing(pack):
    origin = pack["origin"]
    timing = horizons(origin)
    end = load_end(pack)
    delay = (date.fromisoformat(origin["last"])-end).days
    return {**timing, "load_through": str(end), "load_lag_days": timing["settlement_lag_days"]+delay,
            "load_to_delivery_days": timing["last_to_delivery_days"]+delay,
            "load_date_verified": "load_through" in pack}


def calendar_context(origin, references, through, *, radius=7):
    """Explain calendar exposure using only schedules published by the original cutoff."""
    cutoff = datetime.fromisoformat(origin["cutoff"])
    delivery = date.fromisoformat(origin["day"])
    week = timedelta(days=7)
    previous = delivery-week
    skipped = (previous > through and known_day_type(delivery, cutoff) in ("一", "六", "日")
               and known_day_type(previous, cutoff) == known_day_type(delivery, cutoff))
    events = []
    for value in (delivery, *references):
        day = date.fromisoformat(str(value))
        role = "delivery" if day == delivery else "reference"
        kind = known_day_type(day, cutoff)
        if kind == "工" and day.weekday() >= 5:
            events.append({"role": role, "day": str(day), "event": "weekend_work"})
        for sign, code in ((1, "before_break"), (-1, "after_break")):
            # Seven consecutive published days off must be visible. A shorter break
            # or an unpublished future calendar cannot supply the missing days.
            run = 0
            for distance in range(1, radius+7):
                t = day+timedelta(days=sign*distance)
                label = known_day_type(t, cutoff)
                run = run+1 if label and label.startswith("法") else 0
                if run == 7:
                    edge = day+timedelta(days=sign*(distance-6))
                    events.append({"role": role, "day": str(day), "event": code,
                                   "nearest_day_off": str(edge), "distance_days": distance-6})
                    break
    if not events and not skipped:
        return None
    messages = []
    if skipped:
        messages.append(f"上周同日型 {previous} 晚于可用负荷末日 {through}，核对较早样本能否代表当前负荷")
    for event in events:
        role = "交付日" if event["role"] == "delivery" else "参考日"
        if event["event"] == "weekend_work":
            text = "为周末调班工作日"
        else:
            side = "前" if event["event"] == "before_break" else "后"
            text = f"在连续至少七天的假期{side}第 {event['distance_days']} 天"
        messages.append(f"{role} {event['day']} {text}")
    return {"events": events, "unobserved_week": str(previous) if skipped else None,
            "message": "。".join(messages)}


def comparison_events(origin, comparison, through):
    """Only mark the dates actually used to form the peer median."""
    if comparison["status"] != "compared":
        return []
    context = calendar_context(origin, comparison["dates"], through) or {}
    return [{**event, "role": "comparison"} for event in context.get("events", ())
            if event["role"] == "reference"]


def switch_effect(pack):
    """Distinguish date effects from changes in coverage without imputing absent curves."""
    if not pack.get("forecast_update", {}).get("changed"):
        return {}
    old, new = (pack["results"][k]["predictions"] for k in ("previous_weather", "similar"))
    common = old.keys() & new.keys()
    gained, lost = new.keys()-common, old.keys()-common
    impact = pack["forecast_update"]["impact"]
    if set(impact["gained"]) != gained or set(impact["lost"]) != lost:
        raise ValueError("预报换日增减户与原曲线不一致")
    added = exact_sum(x for u in gained for x in new[u]) if gained else "0"
    removed = exact_sum(x for u in lost for x in old[u]) if lost else "0"
    delta = {u: exact_difference(Decimal(exact_sum(new[u])), Decimal(exact_sum(old[u]))) for u in sorted(common)}
    net = Decimal(exact_sum(delta.values()) or "0")
    if net != Decimal(impact["change_mwh"]):
        raise ValueError("预报换日共同户变化与原曲线不一致")
    subtotal = Decimal(exact_sum((net, added, Decimal(removed).copy_negate())))
    flips = []
    for u, move in delta.items():
        rest = exact_difference(net, move)
        if rest < 0 < net or rest > 0 > net:
            flips.append({"user_code": u, "change_mwh": str(move), "others_mwh": str(rest)})
    flips.sort(key=lambda r: Decimal(r["change_mwh"]).copy_abs(), reverse=True)
    return {"common": len(common), "common_change_mwh": str(net) if common else None,
            "added_mwh": added, "removed_mwh": removed, "subtotal_change_mwh": str(subtotal),
            "coverage_reversal": subtotal < 0 < net or subtotal > 0 > net, "direction_drivers": flips,
            "absolute_error_bound_mwh": exact_sum(Decimal(v).copy_abs() for v in impact["hourly_change_mwh"])
            if common else None}


def single_support(rows, members, last_to_delivery):
    """Inspect the next three ranked alternatives, never replacing a failed comparison."""
    def eligible(row):
        return row["age"]-last_to_delivery <= AGE_SCALE and row["thermal"] <= MAX_THERMAL

    peers = []
    seen = {rows[0]["day"]}
    for row in rows[1:SINGLE_PEERS+1]:
        if row["rank"] is None:
            break
        if row["day"] in seen:
            raise ValueError("单日佐证需要不同的参考日期")
        seen.add(row["day"])
        pair = row["vs_first"]
        accounts = pair["scale_shift_users"]
        if not eligible(row):
            state = "outside_range"
        elif pair["users"] < MIN_SHARE*members or pair["mass_share"] < MIN_SHARE or pair["shape_gap"] is None:
            state = "incomparable"
        elif pair["status"] == "ready":
            state = "consistent"
        elif accounts and similar_consistency.assess(
                {**pair, "top_changes": []}, members, MIN_SHARE, MAX_DIVERGENCE)["status"] == "ready":
            state = "account_only"
        else:
            state = "disagreement"
        peers.append({"day": row["day"], "rank": row["rank"], "state": state, "accounts": accounts})

    direct = sum(p["state"] == "consistent" for p in peers)
    support = direct+sum(p["state"] == "account_only" for p in peers)
    comparable = support+sum(p["state"] == "disagreement" for p in peers)
    if not eligible(rows[0]):
        status, message = "outside_range", "首选日过旧或气温距离过大"
    elif comparable < SINGLE_MIN_SUPPORT:
        status, message = "insufficient", "可比日期不足，无法判断首选日是否典型"
    elif support < SINGLE_MIN_SUPPORT:
        status, message = "disagreement", "首选日缺少一致的组合负荷佐证"
    elif direct < SINGLE_MIN_SUPPORT:
        status, message = "account_review", "组合曲线有佐证，仍须核对用电规模变化的用户"
    else:
        status, message = "supported", "至少两个备选日的负荷与首选日一致"
    return {"version": "single_support_v1", "status": status, "message": message, "reference": rows[0]["day"],
            "max_days_before_last": AGE_SCALE, "max_thermal": MAX_THERMAL,
            "comparable": comparable, "portfolio_support": support, "direct_support": direct,
            "peers": peers, "min_support": SINGLE_MIN_SUPPORT, "peer_limit": SINGLE_PEERS}


def explain(pack):
    origin, audit = pack["origin"], pack["audit"]
    choice = pack["results"]["similar"]
    rows = explain_rows(audit, pack["members"])
    chosen = [r for r in rows if r["weight"]]
    if [r["day"] for r in chosen] != choice["reference_dates"] or not chosen:
        raise ValueError("推荐日期与候选记录不符")
    scored = sum(r["rank"] is not None for r in rows)
    timing = load_timing(pack)
    context = calendar_context(origin, choice["reference_dates"], date.fromisoformat(timing["load_through"]))
    gap = timing["load_to_delivery_days"]
    comp = recent_comparison(choice, pack["results"]["recent"])
    issues = []

    def review(code, message):
        issues.append({"code": code, "message": message})

    report = pack.get("representativeness")
    recent_label = "最近覆盖达标同日型" if report else "最近合格同日型"
    if report:
        users = {u for r in report["account_review"] if r["day"] in report["original_dates"] for u in r["users"]}
        local = pack.get("local_distortion")
        if local and local["users"]:
            review("local_distortion", f"在本次共享日期下单独复核 {len(local['users'])} 户，"
                   f"其中 {len(local['adjusted'])} 户有局部调权试算，未自动采纳")
            if local["adjusted"] and not local["marginal"]["keep"]:
                review("local_impact", "其他合格历史日未能充分支持组合误差改善，保留等权")
        elif users:
            review("account_shift", f"原候选有组合负荷佐证，换日前先核实 {len(users)} 户用电规模变化")
        if report["original_dates"] != choice["reference_dates"]:
            review("reselected", "原入选组合未通过代表性检查，已从合格候选中重新选择，须复核更换原因")
        rivals = sum(r.get("vs_anchor", {}).get("status") == "review" and not r["vs_anchor"].get("isolated")
                     for r in report["checks"])
        if rivals:
            review("competing_load", f"{rivals} 个候选日也有历史佐证，但与首选日不一致，核实当前用电状态")
    if not scored:
        review("no_weather", "仅按近期同日型选取，需复核天气差异")
    else:
        if scored == 1:
            review("single_candidate", "仅一个日期能评分，缺少可比较的备选日")
        if not audit["lag"]:
            review("no_previous", "前一日预报不齐，未比较持续温度影响")
        if min(v["thermal"] for v in chosen) > MAX_THERMAL:
            review("thermal_gap", f"入选日期气温距离均超过 {MAX_THERMAL}，检查极端天气")
    if any(v["age"]-timing["last_to_delivery_days"] > AGE_SCALE for v in chosen):
        review("old_reference", f"有参考日早于最后实绩日超过 {AGE_SCALE} 天，核实工况变化")
    if gap > MAX_GAP_DAYS:
        bound = "" if timing["load_date_verified"] else "至少"
        review("long_gap", f"到件至 {origin['last']}，可用负荷{'最晚至' if bound else '截至'} {timing['load_through']}，"
               f"距交付日{bound} {gap} 天，核实期间开停工及大户变化")
    if comp.get("divergence") is None:
        review("no_comparison", "无共同直接覆盖户或最近日分母为零，无法核对曲线分歧")
    elif comp["users"] < MIN_SHARE*pack["members"]:
        review("thin_comparison", f"两方案共同直接覆盖不足名单的 {MIN_SHARE:.0%}，核实缺样和补选户")
    if comp.get("divergence") is not None and Decimal(comp["divergence"]) > MAX_DIVERGENCE:
        review("load_gap", f"与{recent_label}的分时分歧为 {Decimal(comp['divergence']):.2%}，"
               f"超过 {MAX_DIVERGENCE:.0%}，优先核对 {comp['peak_hour']:02d} 时负荷")
    consistency = "single" if len(chosen) == 1 else "not_checked"
    if "load_comparisons" in pack:
        alternatives = rows[1:scored]
        for row, pair in zip(alternatives, pack["load_comparisons"], strict=True):
            if pair["first"] != str(chosen[0]["day"]) or pair["other"] != str(row["day"]):
                raise ValueError("负荷一致性对照日期与候选排名不一致")
            row["vs_first"] = similar_consistency.assess(pair, pack["members"], MIN_SHARE, MAX_DIVERGENCE)
        if len(chosen) == 2:
            pair = chosen[1]["vs_first"]
            if pair["users"] != len(choice["predictions"])-len(choice["sample_fallbacks"]):
                raise ValueError("入选两日共同户数与直接覆盖不符")
            consistency = pair["status"]
            if pair["reasons"]:
                review("reference_disagreement", "双日等权需复核，"+"，".join(pair["reasons"]))
    support = None
    if len(chosen) == 1 and scored and "load_comparisons" in pack and not report:
        support = single_support(rows, pack["members"], timing["last_to_delivery_days"])
    update = pack.get("forecast_update")
    effect = switch_effect(pack)
    if update and update["status"] == "review":
        review("forecast_update", "目标日预报更新引起选日风险，"+"，".join(update["impact"]["reasons"]))
    if "stability" in pack and pack["stability"]["flagged"]:
        review("sensitivity", f"有 {pack['stability']['flagged']} 个气温或剔除参考日情景需复核，详见情景明细")
    selection_status = "review" if issues else "ready"
    stale = (report or pack.get("stability", {})).get("coverage", {}).get("stale", {})
    if stale:
        review("stale_coverage", f"{len(stale)} 户虽有参考曲线，但最近七个结算自然日无完整可用实绩，须核实用电状态")
    last = date.fromisoformat(origin["last"])
    old_fills = {u: [str(d) for d in dates if (last-date.fromisoformat(str(d))).days > AGE_SCALE]
                 for u, dates in choice["sample_fallbacks"].items()}
    old_fills = {u: dates for u, dates in old_fills.items() if dates}
    if old_fills:
        review("old_fallback", f"{len(old_fills)} 户补选日期早于最后到件日超过 {AGE_SCALE} 天，核实补选户用电状态")
    missing = len(choice["missing"])
    fills = len(choice["sample_fallbacks"])
    if missing:
        review("missing", f"{missing} 户缺样，只能使用覆盖小计，须核实缺口")
    if not choice["predictions"]:
        raise NoReference("no_curves", "没有可用的逐户曲线", rows, pack["quarantined_dates"])
    return {"version": VERSION if "load_comparisons" in pack else "similar_decision_v1",
            **({"action": "manual_review" if issues else "candidate"} if report else {}),
            **({"switch_effect": effect} if effect else {}), **({"old_fallbacks": old_fills} if old_fills else {}),
            **({"single_support": support} if support else {}),
            **({"calendar_context": context} if context else {}),
            "consistency": consistency, "status": "review" if issues else "ready", "selection_status": selection_status,
            "rationale": rationale(rows, chosen, comp["day"], recent_label)+consistency_text(chosen, consistency),
            "reasons": issues, "candidates": rows, "scored": scored, "fallback_users": fills,
            "direct_users": len(choice["predictions"])-fills, "missing_users": missing,
            **timing, "vs_recent": comp}
