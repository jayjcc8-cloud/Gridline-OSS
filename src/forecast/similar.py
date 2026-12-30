"""Adapt the fixed similar-day calculation to the immutable candidate and evidence formats."""

from collections import Counter
from datetime import date
from decimal import Decimal
from math import fsum, isclose, isfinite

from psycopg.rows import dict_row

from ..markets.hainan import january, profile_roster
from ..modeling import similar_convergence as model
from ..modeling import similar_base, similar_decision, similar_factors, similar_profile
from .recent_load import recent_zero_dates

REASONS = {
    "stale": "可用负荷距交付超过七天",
    "sparse": "合格原始参考日不足两天",
    "missing": "连续三日实绩不全",
    "zero": "连续三日用电为零",
    "insufficient": "近期工况缺少可比历史",
    "up": "全天用电持续上升",
    "down": "全天用电持续下降",
    "evening_up": "晚间用电持续上升",
    "evening_down": "晚间用电持续下降",
}


def _zero_if_measured(row, history, valid, latest):
    raw = similar_profile.raw_history(history, valid, row["user_code"], latest)
    if days := recent_zero_dates(raw, latest):
        row.update(values=["0"] * 24, gap=None, zeroed=True, zero_dates=list(map(str, days)),
                   zero_basis=f"{days[0]} 至 {latest} 连续三天 72 个小时的原始实绩均为零")
        return True
    return False


def _users(roster, pack, valid, history, reasons, limit):
    base = pack["results"]["similar"]
    trial = pack["pool_trial"]
    curves = trial["predictions"][model.PRIMARY]
    if curves.keys() != base["predictions"].keys() or not curves:
        raise ValueError("相似日预测覆盖范围与原选不符")
    latest = date.fromisoformat(pack["origin"]["last"])
    absent = set(pack.get("month_absent", ()))
    check_new = (profile_roster.contract_roster(roster)
                 and (date.fromisoformat(pack["origin"]["day"]) - latest).days <= limit)
    users = []
    for code in sorted(roster["members"]):
        row = {
            "user_code": code,
            "meter_scope": roster["scopes"].get(code),
            "gap": base["missing"].get(code),
            "rejected_dates": [],
            "reference_dates": [],
            "values": curves.get(code, [None] * 24),
        }
        if code in absent:
            row.update(values=["0"] * 24, zeroed=True, month_absent=True,
                       zero_basis=f"{latest.replace(day=1)} 至 {latest} 交付月无实绩（无结算记录），按零预测")
        elif code in curves:
            detail = trial["details"][code]
            plans = detail[model.PRIMARY]
            if len(plans) != len(model.SEGMENTS):
                raise ValueError("相似日方案未覆盖全部时段")
            if all(plans):
                row["reference_weights"] = plans
                row["reference_dates"] = sorted({d for plan in plans for d in plan}, reverse=True)
            else:
                if any(plans) or curves[code] != base["predictions"][code]:
                    raise ValueError("相似日回退与原选预测不一致")
                # The frozen trial keeps its original fallback. Only the operational candidate is adjusted.
                if detail["labels"][0] in ("zero", "sparse") and _zero_if_measured(row, history, valid, latest):
                    users.append(row)
                    continue
                dates = similar_decision.user_dates(base, code, valid[code])
                row["reference_dates"] = list(map(str, dates))
                row["reference_fallback"] = reasons[detail["labels"][0]]
                changes = {str(d): history[code][d]["sample_changes"] for d in dates
                           if history[code][d].get("sample_changes")}
                if changes:
                    row["sample_changes"] = changes
        elif not row["gap"]:
            raise ValueError("缺少未覆盖用户的缺样原因")
        elif check_new:
            # Even before two comparable days exist, a measured 72-hour zero
            # is stronger evidence than a monthly fallback. A gap is never zero.
            _zero_if_measured(row, history, valid, latest)
        users.append(row)
    return users


def select(conn, market, portfolio, day, cutoff, roster, method, *, max_gap_days=None, preceding=None):
    limit = model.LIMIT if max_gap_days is None else max_gap_days
    # The read-only preview uses dict rows, the candidate writer normally uses tuples.
    factory = conn.row_factory
    try:
        conn.row_factory = dict_row
        if (market, portfolio) == ("guangdong", "广东零售"):
            from . import gd_blend, schedule
            if gd_blend.enabled(schedule.configured_settings(), market, portfolio, cutoff):
                return gd_blend.select(conn, day, cutoff, roster, method, limit, preceding)
        pack, window = similar_base.operational(
            conn, market, portfolio, day, cutoff, max_gap_days=limit
        )
    finally:
        conn.row_factory = factory
    users, meta = from_pack(roster, pack, window.history, window.valid, method, limit)
    return window.source, window.history, users, meta


def _segments(trial, users):
    """Recount plans when a measured zero or a monthly proxy supersedes a model gap or plan."""
    segments = model.preview(trial)["segments"]
    fallback = sum("reference_fallback" in row for row in users)
    adjusted = any(row.get("january_reference", {}).get("mode") == "monthly"
                   or (row.get("zero_dates") and row["user_code"] not in trial["details"]) for row in users)
    for i, segment in enumerate(segments):
        segment["fallback"] = fallback
        if not adjusted:
            continue
        classes, weights, warnings = Counter(), Counter(), Counter()
        applied = 0
        for row in users:
            if row["gap"] or row.get("month_absent"):
                continue
            if row.get("zero_dates"):
                classes["zero"] += 1
            elif row.get("january_reference", {}).get("mode") == "monthly":
                classes["monthly"] += 1
            else:
                detail = trial["details"][row["user_code"]]
                classes[detail["labels"][i]] += 1
                if plan := row.get("reference_weights"):
                    applied += 1
                    weights.update(plan[i])
                    warnings.update(d for d in detail["low_dates"] if d in plan[i])
        segment.update(classes=classes, low_day_users_by_date=dict(sorted(warnings.items())),
                       mean_weights={d: v / applied for d, v in sorted(weights.items(), reverse=True)})
    return segments


def from_pack(roster, pack, history, valid, method, limit=model.LIMIT):
    """Use the same fallback, zero and evidence rules for preview and forward validation."""
    if roster["roster_version"] != pack["origin"]["roster_version"]:
        raise ValueError("相似日预测与交付日名单不一致")
    trial = pack["pool_trial"]
    if trial["version"] != method or model.PRIMARY != "pool":
        raise ValueError("相似日方法与固定版本不一致")
    if trial["status"] != "trial":
        raise ValueError("可比较的气象相似日不足两天，请核对天气与负荷覆盖或改用手选")
    # Preserve the wording (and fingerprint) of existing day-ahead predictions.
    reasons = REASONS if limit == model.LIMIT else {**REASONS, "stale": f"可用负荷距交付超过 {limit} 天"}
    users = _users(roster, pack, valid, history, reasons, limit)
    origin = pack["origin"]
    monthly = None
    if profile_roster.contract_roster(roster) and origin["day"].startswith("2027-01-"):
        monthly = january.apply(roster, origin, users, valid, limit)
    selected = sorted({d for u in users for d in u["reference_dates"]}, reverse=True)
    factor = pack["factor_trial"]
    ranking = {r["day"]: r for r in pack["audit"]["candidates"]}
    scores = {}
    for r in factor["candidates"]:
        age = ranking[r["day"]]["age_penalty"]
        scores[str(r["day"])] = {
            "temperature": r["v3"] - age,
            "age": age,
            "profile": r["profile"],
            "total": [model.pool_score(r, i) for i in range(len(model.SEGMENTS))],
            "weather": [{k: seg[k] for k in similar_factors.WEATHER if k in seg} for seg in r["segments"]],
        }
    summary = {
        "load_through": pack["load_through"],
        "zeroed": sum(bool(u.get("zero_dates")) for u in users),
        "month_absent": pack.get("month_absent", []),
        "fields": [k for k in similar_factors.WEATHER if k in factor["fields"]],
        "segments": _segments(trial, users),
        "scores": scores,
        "fallbacks": dict(Counter(u["reference_fallback"] for u in users if "reference_fallback" in u)),
    }
    meta = {
        "reference_window_dates": selected,
        "day_type": pack["origin"]["target_kind"],
        "calendar_basis": f"交付日前{similar_base.WINDOW}天同日型，分五段按气温、远近、用电特征及可用气象项加权",
        "similar_days": summary,
        "reference_source": {
            "origin": pack["origin"], "parent": pack["version"], "roster_rule": pack["roster_rule"],
            "original_dates": list(map(str, pack["results"]["similar"]["reference_dates"])),
            "quarantined_dates": list(map(str, pack["quarantined_dates"])),
            "weather": pack["forecasts"], "city_weights": pack["audit"]["weights"],
        },
    }
    excluded = origin.get("ranking_excluded", ())
    if excluded:
        summary["ranking_excluded"] = len(excluded)
    if monthly is not None:
        summary["january_reference"] = monthly
        counts = monthly["counts"]
        if origin.get("reference_kind") == january.WEEKEND:
            meta["calendar_basis"] = (
                f"元旦按近 {similar_base.WINDOW} 天普通周末和交割日天气选日。"
                f"按 1 月月度版同户假期分时与普通周末日均比例调整 {counts.get('holiday', 0)} 户，"
                f"沿用单独假期方案 {counts.get('separate', 0)} 户。")
        if counts.get("monthly"):
            meta["calendar_basis"] += f" 近期缺样 {counts['monthly']} 户使用已核对的 1 月月度分时预测。"
        if "prior_january" in monthly:
            meta["calendar_basis"] += f" 其中 {monthly['prior_january']['count']} 户用上年 1 月同户同日型台账估算，置信度低。"
        if monthly.get("unavailable") or counts.get("invalid"):
            meta["calendar_basis"] += " 月度参考资料缺少或未通过核验，未使用对应数据。"
    if excluded:
        meta["calendar_basis"] += f" {len(excluded)} 户缺少城市或可比日，仅退出组合天气选日，保留逐户测算。"
    return users, meta


def reproduce(user, samples):
    """Recover the stored curve and the effective date weights, including each boundary hour."""
    plans = user["reference_weights"]
    curves = {s["date"]: list(map(float, s["values"])) for s in samples if s["status"] == "used"}
    if (len(plans) != len(model.SEGMENTS)
            or any(not 2 <= len(plan) <= model.MAX_DAYS or not isclose(fsum(plan.values()), 1, rel_tol=0, abs_tol=1e-12)
                   or any(w <= 0 or not isfinite(w) for w in plan.values()) for plan in plans)
            or {d for plan in plans for d in plan} != curves.keys()):
        raise ValueError("相似日分时权重与冻结样本不符")
    values = model.blend(curves, [None] * 24, plans)
    result = []
    for i, (a, b) in enumerate(model.SEGMENTS):
        for h in range(a, b):
            sources = model.hour_plans(plans, i, h)
            weights = Counter()
            for plan in sources:
                for d, w in plan.items():
                    weights[d] += w / len(sources)
            result.append((Decimal(values[h]), weights))
    return result
