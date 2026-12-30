"""Read the sample decisions of an immutable forecast and reproduce its hourly arithmetic."""

from datetime import date, datetime
from decimal import Context, Decimal, localcontext

from ..amounts import exact_sum
from ..markets import market_store, read_snapshot
from ..markets.hainan import forecast_load, january
from ..markets.history import comparable_day
from ..markets.registry import registered
from ..sample_processing import apply_curve
from . import candidates
from .reference_model import manual_reference_fields
from .reference_segments import format_segment_span, segment_at, segment_dates


STATUSES = ("used", "qualified_only", "rejected", "limit", "scope")


def _weather_exclusions(candidate):
    if not registered(candidate["market"]).province_weather or candidate["method"] != candidates.PROVINCE_WEATHER_METHOD:
        return None
    selection = candidate.get("weather_selection")
    if not selection or not isinstance(selection.get("selected_dates"), list) or selection["selected_dates"] != candidate.get("shared_reference_dates"):
        raise ValueError("候选缺少一致的全省天气选样记录，无法还原")
    shared = set(selection["selected_dates"])
    ranked_days = selection.get("ranked_days", [])
    if shared != {row["date"] for row in ranked_days if row["selected"]} or not shared.issubset(candidate["reference_window_dates"]):
        raise ValueError("共用参考日与冻结的气象排名或结算窗口不一致，无法还原")
    ranked = {row["date"]: f"气象距离 {row['distance']}，未入选全省共用参考日"
              for row in ranked_days if not row["selected"]}
    ranked.update({row["date"]: row["reason"] for row in selection.get("excluded_days", [])})
    result = {}
    for day in candidate["reference_window_dates"]:
        if day not in shared:
            reason = ranked.get(day) or selection.get("reason")
            if not reason:
                raise ValueError(f"{day} 缺少省级气象选样判定，无法还原")
            result[day] = reason
    return result


def _choices(candidate, user, weather_exclusions):
    """Use the weather ranking or the trader's frozen per-user selection, as applicable."""
    accepted = set(user["reference_dates"])
    rejected = {r["date"]: r["reason"] for r in user["rejected_dates"]}
    plan = (candidate.get("params") or {}).get("reference_segments") or []
    planned = segment_dates(plan) if plan else set(candidate.get("shared_reference_dates") or ())
    segments = user.get("reference_segments") or []
    if [(s["start_hour"], s["end_hour"]) for s in segments] != [(s["start_hour"], s["end_hour"]) for s in plan]:
        raise ValueError("用户冻结的参考时段与候选不一致，无法还原")
    if segments and segment_dates(segments) != accepted:
        raise ValueError("分时段合格样本与用户冻结的参考日不一致，无法还原")
    for day in candidate["reference_window_dates"]:
        if candidate["method"] == candidates.SIMILAR_METHOD:
            if user.get("january_reference", {}).get("mode") == "monthly":
                yield day, "unused", user["january_reference"]["basis"]
            elif user.get("zeroed"):
                yield day, "unused", user["zero_basis"]
            elif day in accepted:
                reason = user.get("reference_fallback")
                yield day, "used", ("原选等权回退 · " + reason if reason else "分时加权，详见逐时计算")
            elif user["gap"]:
                yield day, "rejected", user["gap"]
            else:
                yield day, "unused", "该户未选用此日"
        elif weather_exclusions is not None and day in weather_exclusions:
            yield day, "weather_out", weather_exclusions[day]
        elif day in accepted:
            if user.get("zeroed"):
                yield day, "qualified_only", "交易员确认该户按零预测"
            elif segments:
                used = [format_segment_span(s) for s in segments if day in s["reference_dates"] and not s["gap"]]
                if used:
                    yield day, "used", "入模时段 " + "、".join(used)
                else:
                    yield day, "qualified_only", user["gap"]
            elif user["gap"]:
                yield day, "qualified_only", user["gap"]
            else:
                yield day, "used", "已用于该户分时均值"
        elif day in rejected:
            yield day, "rejected", rejected[day]
        elif (candidate["method"] == candidates.MANUAL_REFERENCE_METHOD
              and candidate["params"].get("sample_fallbacks") and day not in planned):
            yield day, "unused", "该日仅用于其他缺样户补全"
        elif user["meter_scope"] != candidate["input"]["meter_scope"]:
            yield day, "scope", user["gap"] or "计量范围待核对"
        elif (candidate["method"] in (candidates.METHOD, candidates.SELECTED_METHOD)
              and len(accepted) == candidate["params"]["max_days"]):
            yield day, "limit", "已选够较近的合格参考日，本日未再评估"
        else:
            raise ValueError("候选中缺少该户参考日的判定记录，无法还原")


def sample_library(candidate, selected_date=None):
    days = candidate["reference_window_dates"]
    manual = manual_reference_fields(candidate)
    weather_exclusions = _weather_exclusions(candidate)
    if candidate["method"] == candidates.MANUAL_REFERENCE_METHOD:
        statuses = ("used", "qualified_only", "rejected", "scope")
        if candidate["params"].get("sample_fallbacks"):
            statuses += ("unused",)
    elif candidate["method"] == candidates.SIMILAR_METHOD:
        statuses = ("used", "rejected", "unused")
    elif weather_exclusions is not None:
        statuses = ("used", "qualified_only", "rejected", "weather_out", "scope")
    else:
        statuses = STATUSES
    if selected_date is None:
        preferred = candidate.get("shared_reference_dates") or days
        selected_date = preferred[0] if preferred else None
    elif selected_date not in days:
        raise LookupError("该日期不在本版候选的参考日窗口内")
    by_date = {day: {"date": day, **dict.fromkeys(statuses, 0)} for day in days}
    users = []
    for user in candidate["users"]:
        for day, status, reason in _choices(candidate, user, weather_exclusions):
            by_date[day][status] += 1
            if day == selected_date:
                users.append({"user_code": user["user_code"], "status": status, "reason": reason})
    return {
        "candidate_id": candidate["candidate_id"], "settlement_revision": candidate["settlement_revision"],
        "snapshot_id": candidate["input"]["snapshot_id"], "dates": list(by_date.values()),
        "selected_date": selected_date, "users": users, **manual,
    }


def _frozen_facts(dsn, candidate, code, dates):
    market = candidate["market"]
    facts = market_store(market).frozen_reference_days(
        dsn, dates, candidate["settlement_revision"], candidate["input"]["snapshot_id"], code,
    )
    if market == "hainan":
        origin = candidate.get("reference_source", {}).get("origin", {})
        batches = {d: i for d, i in origin.get("user_hourly_batches", {}).items() if d in dates}
        if batches:
            with read_snapshot(dsn, market) as conn:
                days = forecast_load.readings(conn, batches, datetime.fromisoformat(candidate["cutoff"]), [code])
            for day, records in days.items():
                facts.pop(str(day), None)
                if code in records:
                    facts[str(day)] = records[code]
    return facts


def _source_samples(dsn, candidate, user):
    if user.get("month_absent"):
        latest = date.fromisoformat(candidate["reference_source"]["origin"]["last"])
        first = date.fromisoformat(candidate["delivery_date"]).replace(day=1)
        dates = [first.replace(day=i).isoformat() for i in range(1, latest.day + 1)]
        if latest < first or _frozen_facts(dsn, candidate, user["user_code"], dates):
            raise ValueError("交付月无到件置零依据与冻结实绩不符，无法还原")
        return []
    zero_dates = user.get("zero_dates")
    dates = [d for d in zero_dates or candidate["reference_window_dates"] if comparable_day(user, d)]
    facts = _frozen_facts(dsn, candidate, user["user_code"], dates)
    if zero_dates:
        from .recent_load import recent_zero_dates
        latest = date.fromisoformat(candidate["reference_source"]["origin"]["last"])
        raw = {date.fromisoformat(d): fact["amounts"] for d, fact in facts.items()
               if fact and fact["record_status"] == "VALID" and fact.get("amounts") is not None}
        if list(map(str, recent_zero_dates(raw, latest))) != zero_dates:
            raise ValueError("连续三日置零依据与冻结实绩不符，无法还原")
        return [{"date": d, "status": "qualified_only", "reason": "连续三日置零依据",
                 "record_status": "VALID", "values": [format(v, "f") for v in facts[d]["amounts"]]}
                for d in zero_dates]
    periods = len(candidate["hours"])
    samples = []
    for day, status, reason in _choices(candidate, user, _weather_exclusions(candidate)):
        trace = user.get("sample_changes", {}).get(day, [])
        fact = apply_curve(facts.get(day), trace)
        record_status = fact["record_status"] if fact else None
        amounts = fact["amounts"] if fact else None
        values = [None] * periods if amounts is None else [
            format(v, "f") if v is not None and v.is_finite() else None for v in amounts
        ]
        if status in ("used", "qualified_only") and (
            record_status != "VALID" or len(values) != periods or None in values
        ):
            raise ValueError(f"{day} 的源记录与候选保存的合格样本不符，无法还原")
        samples.append({"date": day, "status": status, "reason": reason, "record_status": record_status,
                        "values": values, **({"sample_changes": trace} if trace else {})})
    return samples


def _number(value):
    return None if value is None else Decimal(value)


def calculation(dsn, candidate, user_code):
    manual = manual_reference_fields(candidate)
    user = next((u for u in candidate["users"] if u["user_code"] == user_code), None)
    if not user:
        raise LookupError("该用户不在本版候选的冻结范围内")
    samples = _source_samples(dsn, candidate, user)
    gd = candidate.get("similar_days", {}).get("guangdong", {})
    for sample in samples:
        restored = gd.get("restored", {}).get(user_code, {}).get(sample["date"])
        if restored and sample["status"] == "used":
            if list(map(_number, sample["values"])) != list(map(_number, restored["raw"])):
                raise ValueError("高供低计还原依据与冻结实绩不符")
            sample.update(raw_values=sample["values"], values=restored["normal"])
    by_date = {s["date"]: s for s in samples}
    used = [sample for sample in samples if sample["status"] == "used"]
    weighted = None
    if candidate["method"] == candidates.SIMILAR_METHOD and "reference_weights" in user:
        from .similar import reproduce
        weighted = reproduce(user, used)
    hours = []
    # Match the decimal context and operation order of the persisted hourly means.
    with localcontext(Context(prec=28)):
        for i, hour in enumerate(candidate["hours"]):
            segment = segment_at(user.get("reference_segments"), hour["hour"])
            contributors = used
            if segment:
                contributors = [] if segment["gap"] or user.get("zeroed") else [by_date[d] for d in segment["reference_dates"]]
            if weighted:
                mean, weights = weighted[i]
                terms = [{"date": d, "mwh": by_date[d]["values"][i], "weight": w} for d, w in weights.items()]
            else:
                terms = [{"date": s["date"], "mwh": s["values"][i]} for s in contributors]
                mean = sum(Decimal(t["mwh"]) for t in terms) / len(terms) if terms else None
            if user.get("zeroed"):
                mean = Decimal(0)
            details = {}
            if user.get("gd_adjusted"):
                from .gd_blend import adjusted
                details.update(baseline_mwh=str(mean), hour_ratio=gd["ratio"][i], blend_factor=gd["factor"])
                mean = adjusted(mean, gd, i)
            if loss := user.get("gd_loss"):
                from .gd_metering import add_loss
                final = add_loss(mean, loss, i)
                details.update(ordinary_mwh=str(mean), loss_mwh=str(final-mean))
                mean = final
            covered = [u["values"][i] for u in candidate["users"] if u["values"][i] is not None]
            subtotal = _number(exact_sum(covered)) if gd else (sum(map(Decimal, covered)) if covered else None)
            hours.append({
                **details, "hour": hour["hour"], "terms": terms, "divisor": 1 if weighted else len(terms),
                **({"qualified_dates": segment["reference_dates"], "gap": segment["gap"]} if segment else {}),
                "calculated_mwh": format(mean, "f") if mean is not None else None,
                "model_mwh": user["values"][i], "matches": mean == _number(user["values"][i]),
                "covered_users": len(covered), "group_sum_mwh": format(subtotal, "f") if subtotal is not None else None,
                "group_model_mwh": hour["observed_mwh"], "group_matches": subtotal == _number(hour["observed_mwh"]),
            })
    reference = user.get("january_reference")
    if reference:
        ordinary = [h["calculated_mwh"] for h in hours]
        if (reference["mode"] != "monthly"
                and list(map(_number, ordinary)) != list(map(_number, reference["ordinary_hours"]))):
            raise ValueError("元旦周末基准与冻结参考日复算不符")
        adjusted = january.calculate(reference, ordinary)
        for hour, value in zip(hours, adjusted, strict=True):
            hour["ordinary_mwh"] = hour["calculated_mwh"]
            hour.update(calculated_mwh=value, matches=_number(value) == _number(hour["model_mwh"]))
    return {
        "candidate_id": candidate["candidate_id"], "user_code": user_code,
        "settlement_revision": candidate["settlement_revision"], "snapshot_id": candidate["input"]["snapshot_id"],
        "gap": user["gap"], "samples": samples, "hours": hours, **manual,
        **({"gd_loss": user["gd_loss"]} if user.get("gd_loss") else {}),
        **({"january_reference": reference} if reference else {}),
        **({"reference_fallback": user["reference_fallback"]} if user.get("reference_fallback") else {}),
        **({"zeroed": True, "zero_basis": user.get("zero_basis")} if user.get("zeroed") else {}),
    }
