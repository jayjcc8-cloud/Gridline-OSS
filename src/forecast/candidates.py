"""Generate and read immutable candidate curves using the cutoff's frozen inputs."""

from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Context, Decimal, localcontext
from itertools import islice
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb

from .inputs import record as record_inputs
from ..hainan_readiness import SyncRequired, require_synced
from ..local_db import begin_snapshot, read_connection
from ..markets.projections import projection
from ..markets.quality import negative_readings
from .storage import publish_snapshot, table_exists
from ..versions import fingerprint as _fingerprint
from src.markets import LOCAL, interval_bounds, market_store
from src.markets.day_types import known_day_type
from src.markets.history import (comparable_history, curve_issue, forecast_history, history_limits,
                                 province_load_window, reference_bounds, window_history)
from ..markets.registry import official_semantics, province_analog, registered, require_enabled
from ..portfolio.rosters import delivery_roster, member_scope_issue
from ..amounts import exact_sum
from .roster_coverage import reconcile
from ..modeling.similar_convergence import VERSION as SIMILAR_METHOD
from .reference_model import MANUAL_REFERENCE_METHOD, SELECTED_METHOD, model_user
from .reference_segments import normalize_segments, segment_dates
from .reference_weather import default_manual_basis, reference_weights, roster_weight_basis, validate_manual_weight


METHOD = "weekday_replay_v1"
PROVINCE_WEATHER_METHOD = "province_weather_analog_v1"


class VersionNotFound(ValueError):
    """The requested candidate or adoption is absent from the archive."""


class ForecastInputsChanged(ValueError):
    """The inspected delivery roster or settlement snapshot has since changed."""


def model_hours(candidate):
    """Project the candidate's own frozen output, including older interval-only snapshots."""
    users = candidate["users"]
    result = []
    for index, hour in enumerate(candidate["hours"]):
        if "covered" in hour:
            count, subtotal, total = hour["covered"], hour["observed_mwh"], hour["total_mwh"]
        else:
            values = [user["values"][index] for user in users]
            count = len(users) - values.count(None)
            subtotal = exact_sum(values)
            total = subtotal if count == len(users) and candidate["scope"] == "roster" else None
        result.append({**hour, "model_count": count, "model_subtotal_mwh": subtotal, "model_mwh": total})
    return result


def _fallback_rows(connection, market, cutoff, delivery_date, lookback_days, roster, source, dates, history,
                   period_count, requested=None, auto=False, *, limit=None):
    """Use the same eligible users, complete days and bounds for preview and generation."""
    limits = history_limits(roster)
    history = comparable_history(history, limits)
    missing = {}
    for code in roster["members"]:
        if member_scope_issue(roster, code, source["meter_scope"]):
            continue
        qualified = [day for day in dates if curve_issue(history.get(code, {}).get(day), period_count) is None]
        if len(qualified) < len(dates):
            missing[code] = qualified
    if requested is not None:
        unknown = sorted(requested.keys() - missing.keys())
        if unknown:
            raise ValueError("补全户不在缺样名单或计量范围待核：" + "、".join(unknown))
    if not missing:
        return
    first, last = reference_bounds(source, delivery_date, cutoff, lookback_days)
    # Explicit choices need only the selected users and dates, even with years of history.
    selected = sorted({d for days in requested.values() for d in days}) if requested and not auto else None
    rows = window_history(connection, first, last, source["revision"], cutoff, list(missing if auto or not requested else requested),
                          market=market, dates=selected)
    rows = comparable_history(rows, limits)
    shared = set(dates)
    for code, qualified in sorted(missing.items()):
        usable = ((day, row) for day, row in sorted(rows.get(code, {}).items(), reverse=True)
                  if day not in shared and curve_issue(row, period_count) is None)
        yield code, qualified, dict(islice(usable, limit))


def _fill_sample_dates(connection, market, cutoff, delivery_date, params, roster, source, dates, history, period_count):
    requested = {code: sorted(map(date.fromisoformat, days), reverse=True)
                 for code, days in params.get("sample_fallbacks", {}).items()}
    auto = params.get("fill_missing_samples")
    if not requested and not auto:
        return {}
    fills = {}
    for code, qualified, usable in _fallback_rows(connection, market, cutoff, delivery_date, params.get("lookback_days"),
                                                   roster, source, dates, history, period_count, requested, auto):
        chosen = requested.get(code, [])
        for day in chosen:
            if day not in usable:
                raise ValueError(f"{code} 的补全参考日 {day} 不在可补范围或没有完整 24 段实绩")
        count = len(dates) - len(qualified)
        if auto:
            chosen = list(dict.fromkeys([*chosen, *usable]))
        if chosen:
            fills[code] = chosen[:count]
            history.setdefault(code, {}).update({day: usable[day] for day in fills[code]})
    return fills


def sample_fallback_options(dsn, *, market, portfolio, scope, delivery_date, cutoff, reference_dates,
                            lookback_days=None, roster_version=None, limit=10):
    """Show each short roster user's newest complete settled days for reference-day completion."""
    store = market_store(market)
    if scope != "roster":
        raise ValueError("历史样本试算已移除，请使用交付日代理名单")
    if cutoff.utcoffset() is None:
        raise ValueError("资料截止时间须带时区")
    reference_dates = sorted(set(reference_dates))
    if not reference_dates:
        raise ValueError("请至少选择一个参考日")

    def options_for_roster(connection):
        roster = delivery_roster(connection, market, portfolio, delivery_date, cutoff, roster_version)
        source, intervals, dates, history = forecast_history(
            connection, delivery_date, cutoff, lookback_days, reference_dates, market=market,
        )
        names = {relation["user_code"]: " / ".join((relation.get("profile") or {}).get("source_names") or [])
                 for relation in roster["relations"]}
        users = []
        for code, qualified, usable in _fallback_rows(connection, market, cutoff, delivery_date, lookback_days,
                                                       roster, source, dates, history, len(intervals), limit=limit):
            options = [{"date": day.isoformat(), "day_type": known_day_type(day, cutoff),
                        "daily_mwh": exact_sum(row["amounts"]), "values": [format(v, "f") for v in row["amounts"]]}
                       for day, row in usable.items()]
            users.append({"user_code": code, "user_name": names.get(code) or None,
                          "qualified_dates": [day.isoformat() for day in qualified],
                          "missing_days": len(dates) - len(qualified), "options": options})
        return {"market": market, "portfolio": portfolio, "scope": scope,
                "delivery_date": delivery_date.isoformat(), "cutoff": cutoff.isoformat(),
                "settlement_revision": source["revision"],
                "shared_reference_dates": [day.isoformat() for day in dates], "users": users}

    key = ("sample_fallbacks", market, portfolio, delivery_date, cutoff.isoformat(),
           reference_dates, lookback_days, roster_version, limit)
    with store._read(dsn) as conn:
        return projection(conn, key, lambda: options_for_roster(conn))


def _candidate_and_history(
    connection, market, portfolio, delivery_date, cutoff, scope, params, reference_dates, method, pinned=None,
    expected_roster_version=None, expected_settlement_revision=None, roster_version=None, correction_of=None,
    *, persist=True, max_gap_days=None, preceding=None,
):
    roster = delivery_roster(connection, market, portfolio, delivery_date, cutoff, roster_version, persist=persist)
    if method == METHOD and not roster["members"]:
        raise ValueError("截止时交付日没有有效代理关系，请核对该日名单。未生成试算，未沿用旧名单。")
    if expected_roster_version is not None and roster["roster_version"] != expected_roster_version:
        raise ForecastInputsChanged("交付日名单已变更，请重新核对名单及样本覆盖。")
    automatic = method == SIMILAR_METHOD
    provincial = method == PROVINCE_WEATHER_METHOD
    segments = params.get("reference_segments")
    if automatic:
        from .similar import select as select_similar
        source, history, users, metadata = select_similar(
            connection, market, portfolio, delivery_date, cutoff, roster, method, max_gap_days=max_gap_days,
            **({"preceding": preceding} if preceding else {}),
        )
        intervals = [interval_bounds(delivery_date, h) for h in range(24)]
    elif provincial:
        source, intervals, dates, history = province_load_window(
            connection, delivery_date, cutoff, params["lookback_days"], roster["members"], market=market,
        )
    else:
        history_dates = sorted(map(date.fromisoformat, segment_dates(segments))) if segments else reference_dates
        source, intervals, dates, history = forecast_history(
            connection, delivery_date, cutoff, params.get("lookback_days"), history_dates,
            market=market, user_codes=None if method == MANUAL_REFERENCE_METHOD else roster["members"],
        )
        if segments and len(intervals) != 24:
            raise ValueError("分段选日须使用 24 个小时区间")
    if expected_settlement_revision is not None and source["revision"] != expected_settlement_revision:
        raise ForecastInputsChanged("结算修订已变更，请重新核对样本覆盖。")
    limits = history_limits(roster)
    if not automatic:
        history = comparable_history(history, limits)
    meter_scope = source["meter_scope"]
    members = sorted(roster["members"])
    scopes, conflicts, version = roster["scopes"], roster["conflicts"], roster["roster_version"]
    selected_by_trader = reference_dates is not None
    day_ahead = selected_by_trader or provincial or automatic
    shared_gap = None
    zeroed = set(params.get("zeroed_users", ()))
    fills = {}
    if automatic:
        eligible_method = False
    elif provincial:
        metadata = province_analog(market).select(delivery_date=delivery_date, cutoff=cutoff, dates=dates, history=history,
                          members=members, scopes=scopes, conflicts=conflicts, source=source, roster=roster,
                          weight_basis=params["weight_basis"], period_count=len(intervals))
        weather = metadata["weather_selection"]
        model_dates = [date.fromisoformat(day) for day in weather["selected_dates"]]
        min_days = max_days = len(model_dates)
        shared_gap = weather["reason"] if weather["status"] != "ready" else None
        eligible_method = weather["status"] == "ready" and params["weight_basis"] == "portfolio_actuals"
    else:
        model_dates = dates
        min_days, max_days = params["min_days"], params["max_days"]
        eligible_method = selected_by_trader
        metadata = {
            "weather_version": None, "reference_window_dates": [day.isoformat() for day in dates],
            "calendar_basis": (params["reference_basis"] if selected_by_trader else
                               "按相同星期回放，尚未应用经核定的特殊日及调休日历"),
        }
        if method == MANUAL_REFERENCE_METHOD:
            eligible = {code for code in members if not member_scope_issue(roster, code, meter_scope)}
            for label, codes in (("停产", params.get("shutdown_users", ())), ("按零", zeroed)):
                invalid = set(codes) - eligible
                if invalid:
                    raise ValueError(f"{label}户不在可调整的交付日名单中：" + "、".join(sorted(invalid)))
            for day in dates:
                if not any(curve_issue(history.get(code, {}).get(day), len(intervals)) is None for code in eligible):
                    raise ValueError(f"参考日 {day} 在当前范围及截止结算版本内没有合格的 24 段实绩")
            fills = _fill_sample_dates(connection, market, cutoff, delivery_date, params, roster, source,
                                       dates, history, len(intervals))
            if fills:
                fallback_days = sorted({day for days in fills.values() for day in days}, reverse=True)
                metadata["reference_window_dates"] = list(dict.fromkeys(
                    metadata["reference_window_dates"] + [day.isoformat() for day in fallback_days]))
                metadata["sample_fallbacks"] = {code: [day.isoformat() for day in days]
                                                for code, days in fills.items()}
                params["sample_fallbacks"] = metadata["sample_fallbacks"]
            metadata["roster_reconciliation"] = reconcile(
                roster, dates, history, revision=source["revision"], meter_scope=meter_scope, period_count=len(intervals),
            )
            metadata["shared_reference_dates"] = params["reference_dates"]
            metadata["calendar_basis"] = params["reference_basis"] or (
                "交易员手选早晚共用参考日与午间参考日" if segments else "交易员手选全组共用参考日")
            basis = params["weight_basis"]
            weight_inputs = (connection, market, portfolio, scope, delivery_date, cutoff, basis)
            stopped = params.get("shutdown_users", ())
            excluded_weather = tuple(sorted(set(stopped) | zeroed))
            if stopped and roster_weight_basis(market, scope, basis):
                metadata["full_roster_weather"] = reference_weights(
                    *weight_inputs, roster=roster, pinned=pinned, settlement_revision=source["revision"],
                )
            metadata["reference_weather"] = reference_weights(
                *weight_inputs, roster=roster, pinned=pinned, shutdown_users=excluded_weather,
                settlement_revision=source["revision"],
            )
            if zeroed:
                metadata["reference_weather"] = {
                    **metadata["reference_weather"], "zeroed_users": sorted(zeroed),
                }
            eligible_method = params["weight_basis"] == "portfolio_actuals"
    if not automatic:
        users = []
        for code in members:
            scope_issue = member_scope_issue(roster, code, meter_scope)
            user_dates = list(dict.fromkeys([*model_dates, *fills.get(code, ())]))
            row = model_user(code, scopes.get(code), scope_issue or shared_gap, user_dates, history.get(code, {}),
                              len(intervals), len(model_dates) if segments else max_days, min_days,
                              segments=segments, replacements=fills.get(code, ()))
            if provincial and row["rejected_dates"] and row["gap"]:
                row["gap"] = f"全省共用参考日中有 {len(row['rejected_dates'])} 天缺少该户合格曲线"
            if code in zeroed:
                # The trader confirmed the user has no December load. Keep the rejected
                # reference evidence but contribute explicit zeros to the group total.
                row = {**row, "values": ["0"] * len(intervals), "gap": None,
                       "zeroed": True, "zero_basis": params.get("zero_basis")}
            users.append(row)
    if limits:
        for user in users:
            if (code := user["user_code"]) in limits:
                first = limits[code]
                user["history_start"] = first and str(first)
                if user["gap"]:
                    reason = f"合同主体变更，仅取 {first} 起的实绩" if first else "合同主体衔接待核"
                    user["gap"] = f"{reason}，{user['gap']}"
    covered = sum(None not in user["values"] for user in users)
    full = bool(members) and covered == len(members)
    # Loss allocation can exceed 28 decimal places when summed across the portfolio.
    # Keep legacy candidate fingerprints unchanged.
    precise = "guangdong" in metadata.get("similar_days", {})
    sums = []
    hours = []
    for index, interval in enumerate(intervals):
        amounts = [user["values"][index] for user in users if user["values"][index] is not None]
        subtotal = None
        if amounts:
            amount = Decimal(exact_sum(amounts)) if precise else sum(map(Decimal, amounts))
            sums.append(amount)
            subtotal = format(amount, "f")
        hours.append({**interval, "covered": len(amounts), "observed_mwh": subtotal,
                      "total_mwh": subtotal if len(amounts) == len(members) else None})
    subtotal = exact_sum(sums) if precise else (format(sum(sums), "f") if sums else None)
    if roster_version is not None:
        known_at = max(datetime.fromisoformat(item["known_at"]) for item in roster["sources"])
        metadata["roster_evidence"] = {
            "basis": "frozen_version", "roster_version": roster["roster_version"],
            "portfolio": roster["portfolio"], "roster_known_at": known_at.isoformat(),
            "retrospective": known_at > cutoff,
        }
    if correction_of:
        original = read_in_snapshot(connection, correction_of)
        if (original["market"], original["portfolio"], original["delivery_date"]) != (
                market, portfolio, delivery_date.isoformat()):
            raise ValueError("修正来源候选与所选市场、组合或交付日不一致")
        previous = {row["user_code"] for row in original.get("users", [])}
        metadata["correction_of"] = correction_of
        metadata["correction_excluded_users"] = sorted(previous - set(members))
        metadata["correction_added_users"] = sorted(set(members) - previous)
    return {
        "market": market, "portfolio": portfolio, "delivery_date": delivery_date.isoformat(),
        "cutoff": cutoff.astimezone(timezone.utc).isoformat(), "scope": scope,
        "roster_version": version, "settlement_revision": source["revision"],
        "input": {key: value for key, value in source.items() if key not in ("date_from", "date_to")},
        "unit": source["unit"],
        "method": method, "params": params, "purpose": "day_ahead" if day_ahead else "historical_replay",
        "adoptable": eligible_method and bool(members) and not conflicts
                     and all(scopes.get(code) == meter_scope for code in members)
                     and official_semantics(market, source),
        "coverage": {"members": len(members), "covered": covered, "missing": len(members) - covered},
        "users": users, "hours": hours, "observed_mwh": subtotal, "total_mwh": subtotal if full else None,
        **metadata,
    }, history


def read_in_snapshot(connection, candidate_id: str) -> dict:
    with connection.cursor(row_factory=psycopg.rows.tuple_row) as cur:
        row = cur.execute("""
            SELECT generated_at, payload FROM forecast.candidates WHERE candidate_id = %s
        """, (candidate_id,)).fetchone()
    if row is None:
        raise VersionNotFound("候选预测版本不存在")
    require_enabled(row[1]["market"])
    return {**row[1], "candidate_id": candidate_id,
            "generated_at": row[0].astimezone(timezone.utc).isoformat()}


def preview_weekday(connection, market, portfolio, delivery_date, cutoff, max_days):
    """Use the generation engine and decimal context, with no roster or candidate writes."""
    if cutoff.utcoffset() is None or cutoff > datetime.now(LOCAL) or cutoff.astimezone(LOCAL).date() >= delivery_date:
        raise ValueError("资料截止时间须带时区、已到达且早于交付日开始")
    if max_days not in (1, 4):
        raise ValueError("同星期试算请选择最近 1 天或最多 4 天")
    params = {"lookback_days": 28, "min_days": 1, "max_days": max_days}
    with localcontext(Context(prec=28)):
        payload, history = _candidate_and_history(
            connection, market, portfolio.strip(), delivery_date, cutoff, "roster", params, None, METHOD, persist=False,
        )
    return _preview(payload, history)


def similar_candidate(connection, market, portfolio, delivery_date, cutoff, *, persist_roster=False, max_gap_days=None, preceding=None):
    """Build one day for preview or a period, without publishing a standalone candidate."""
    with localcontext(Context(prec=28)):
        return _candidate_and_history(
            connection, market, portfolio.strip(), delivery_date, cutoff, "roster", {}, None, SIMILAR_METHOD,
            persist=persist_roster, max_gap_days=max_gap_days, preceding=preceding,
        )


def preview_similar(connection, market, portfolio, delivery_date, cutoff):
    """Use exactly the same inputs and fingerprint as the candidate writer."""
    payload, history = similar_candidate(connection, market, portfolio, delivery_date, cutoff)
    return {**_preview(payload, history), "similar_days": payload["similar_days"],
            "calendar_basis": payload["calendar_basis"],
            "subtotal_hours": [h["observed_mwh"] for h in payload["hours"]]}


def _preview(payload, history):
    selected = defaultdict(list)
    for user in payload["users"]:
        code = user["user_code"]
        for day in user["reference_dates"]:
            selected[day].append((code, history[code][date.fromisoformat(day)]["amounts"]))
    return {
        **{k: payload[k] for k in ("method", "coverage", "settlement_revision", "total_mwh", "observed_mwh")},
        "expected_candidate_id": "FC_" + _fingerprint(payload),
        "reference_days": [{"day": day, "users": len(selected[day]), "negative": negative_readings(selected[day])}
                           for day in payload["reference_window_dates"]],
        "negative_hours": [{"hour": h["hour"], "mwh": h["observed_mwh"]} for h in payload["hours"]
                           if h["observed_mwh"] is not None and Decimal(h["observed_mwh"]) < 0],
        "gaps": [{"user_code": u["user_code"], "reason": u["gap"]} for u in payload["users"] if u["gap"]],
    }


def generate(dsn: str, *, market: str, portfolio: str, delivery_date: date, cutoff: datetime,
             scope: str, lookback_days: int | None = None, max_days: int | None = None, min_days: int | None = None,
             reference_dates: list[date] | None = None, reference_basis: str | None = None,
             reference_segments: list[dict] | None = None,
             method: str | None = None, weight_basis: str | None = None, weight_from_candidate: str | None = None,
             expected_roster_version: str | None = None, expected_settlement_revision: int | None = None,
             expected_candidate_id: str | None = None,
             shutdown_users: list[str] | None = None, shutdown_decision_id: str | None = None,
             roster_version: str | None = None, correction_of: str | None = None,
             zeroed_users: list[str] | None = None, zero_basis: str | None = None,
             actor: str | None = None, request_id: str | None = None, fill_missing_samples: bool = False,
             sample_fallbacks: dict[str, list[date]] | None = None) -> dict:
    """Publish all rows and their evidence in the same transaction as the frozen roster."""
    market_store(market)
    if not portfolio.strip() or scope != "roster":
        raise ValueError("需要代理组标识，范围须为交付日代理名单")
    if cutoff.utcoffset() is None:
        raise ValueError("资料截止时间须带时区")
    if roster_version is not None and (not isinstance(roster_version, str) or not roster_version.strip()):
        raise ValueError("名单版本标识需要非空文本")
    if correction_of is not None and (not isinstance(correction_of, str) or not correction_of.strip()):
        raise ValueError("修正来源候选标识需要非空文本")
    if lookback_days is not None and lookback_days < 1:
        raise ValueError("回看天数须大于零")
    if reference_segments is not None:
        if method not in (None, MANUAL_REFERENCE_METHOD):
            raise ValueError("仅日前人工手选支持分段选日")
        reference_segments = normalize_segments(reference_segments, reference_dates)
        reference_dates = [date.fromisoformat(day) for day in reference_segments[0]["reference_dates"]]
        method = MANUAL_REFERENCE_METHOD
    if method is None:
        if min_days is not None or max_days is not None:
            method = SELECTED_METHOD if reference_dates is not None or reference_basis is not None else METHOD
        elif weight_basis is not None and reference_dates is None and reference_basis is None:
            method = PROVINCE_WEATHER_METHOD
        else:
            method = MANUAL_REFERENCE_METHOD
    if not registered(market).province_weather and method == PROVINCE_WEATHER_METHOD:
        raise ValueError("该市场尚未接入气象相似日选样")
    if method != METHOD and (cutoff > datetime.now(timezone.utc) or cutoff.astimezone(LOCAL).date() >= delivery_date):
        raise ValueError("预测截止须已到达并早于交付日开始")
    if weight_basis is not None and method not in (PROVINCE_WEATHER_METHOD, MANUAL_REFERENCE_METHOD):
        raise ValueError("此预测方法不使用气象权重")
    if weight_from_candidate and method != MANUAL_REFERENCE_METHOD:
        raise ValueError("仅手选参考日可沿用已保存候选的气象权重")
    if method == MANUAL_REFERENCE_METHOD and weight_basis is not None:
        validate_manual_weight(market, weight_basis)
    if method == PROVINCE_WEATHER_METHOD and weight_basis not in (None, "portfolio_actuals", "published_city_consumption"):
        raise ValueError("气象相似日选样仅支持组合实绩或公开用电占比权重")
    params = {"lookback_days": lookback_days or 28}
    if method == MANUAL_REFERENCE_METHOD:
        if not reference_dates:
            raise ValueError("请至少选择一个参考日")
        if len(set(reference_dates)) != len(reference_dates):
            raise ValueError("请移除重复的参考日")
        if min_days is not None or max_days is not None:
            raise ValueError("人工选日使用全部指定日期，请省略最少和最多参考日数")
        params = {"reference_dates": sorted((d.isoformat() for d in reference_dates), reverse=True),
                  "reference_basis": (reference_basis or "").strip() or None,
                  "weight_basis": weight_basis,
                  "min_days": len(reference_dates), "max_days": len(reference_dates)}
        if reference_segments:
            params["reference_segments"] = reference_segments
        if lookback_days is not None:
            params["lookback_days"] = lookback_days
    elif method == SIMILAR_METHOD:
        if any(v is not None for v in (lookback_days, min_days, max_days, reference_dates, reference_basis,
                                        roster_version, correction_of)):
            raise ValueError("相似日按截止时名单和固定规则自动选日，请勿指定样本、回看天数或事后名单")
        params = {}
    elif method == PROVINCE_WEATHER_METHOD:
        if any(v is not None for v in (min_days, max_days, reference_dates, reference_basis)):
            raise ValueError("全省气象相似日自动选日，无需指定参考日期及日数")
        params["weight_basis"] = weight_basis or "portfolio_actuals"
    else:
        if method not in (METHOD, SELECTED_METHOD):
            raise ValueError("未知日前预测方法")
        if (method == SELECTED_METHOD) != (reference_dates is not None):
            raise ValueError("指定参考日与预测方法不匹配")
        if min_days is None or max_days is None or not 1 <= min_days <= max_days:
            raise ValueError("最少合格日数须在 1 与最多参考日数之间")
        params.update(min_days=min_days, max_days=max_days)
        if reference_dates is not None:
            if not (reference_basis and reference_basis.strip()):
                raise ValueError("交易员指定参考日需要有据代理名单和选日依据")
            if not min_days <= len(reference_dates) <= max_days or len(set(reference_dates)) != len(reference_dates):
                raise ValueError("指定参考日需互不重复，个数须在最少和最多参考日数之间")
            params.update(reference_dates=sorted(day.isoformat() for day in reference_dates),
                          reference_basis=reference_basis.strip())
        elif reference_basis:
            raise ValueError("填写选日依据时请同时指定参考日期")
    if shutdown_users or shutdown_decision_id:
        if method != MANUAL_REFERENCE_METHOD:
            raise ValueError("手工标记交付日停产须使用代理名单和手选参考日")
        params["shutdown_users"] = sorted(set(shutdown_users or []))
        if shutdown_decision_id:
            # A new operator decision starts its own draft. Retrying that same decision
            # must return its existing version, including any subsequent corrections.
            params["shutdown_decision_id"] = shutdown_decision_id
    if zeroed_users or zero_basis:
        if method != MANUAL_REFERENCE_METHOD:
            raise ValueError("按零处理须使用代理名单和手选参考日")
        if not zeroed_users:
            raise ValueError("填写按零依据时请同时指定按零用户")
        if not isinstance(zero_basis, str) or not zero_basis.strip():
            raise ValueError("按零处理需要填写依据")
        codes = sorted(set(zeroed_users))
        if set(codes) & set(params.get("shutdown_users", ())):
            raise ValueError("同一户不能同时按停产和按零处理")
        params["zeroed_users"] = codes
        params["zero_basis"] = zero_basis.strip()
    if fill_missing_samples or sample_fallbacks:
        if method != MANUAL_REFERENCE_METHOD:
            raise ValueError("补全缺样参考日须使用代理名单和手选参考日")
        if sample_fallbacks is not None:
            if not isinstance(sample_fallbacks, dict) or not sample_fallbacks:
                raise ValueError("补全参考日需要指定用户和日期")
            normalized = {}
            for code, days in sample_fallbacks.items():
                if not isinstance(code, str) or not code.strip() or not days:
                    raise ValueError("补全参考日需要指定用户和日期")
                if code.strip() in normalized:
                    raise ValueError("补全参考日的用户编号重复")
                normalized[code.strip()] = sorted({day.isoformat() for day in days})
            params["sample_fallbacks"] = normalized
        if fill_missing_samples:
            params["fill_missing_samples"] = True

    operator = actor.strip() if actor is not None else None
    if actor is not None and not operator:
        raise ValueError("操作人不能为空")
    receipt = request_id or str(uuid4())
    command_hash = _fingerprint([market, portfolio.strip(), delivery_date.isoformat(), cutoff.isoformat(),
                                 scope, method, params, expected_settlement_revision, expected_roster_version,
                                 roster_version, correction_of, weight_from_candidate, operator])

    if expected_candidate_id is not None:
        command_hash = _fingerprint([command_hash, expected_candidate_id])

    def saved_request(connection):
        previous = connection.execute("SELECT command_hash, candidate_id FROM forecast.generations WHERE request_id=%s",
                                      (receipt,)).fetchone()
        if not previous:
            return None
        if previous[0] != command_hash:
            raise ForecastInputsChanged("生成标识已用于不同的输入")
        return read_in_snapshot(connection, previous[1])

    if market == "hainan":
        try:
            require_synced(dsn, cutoff=cutoff, through=delivery_date)
        except SyncRequired:
            # An exact retry may read its old receipt, never initialize tables or create a forecast.
            if request_id:
                with read_connection(dsn) as connection:
                    begin_snapshot(connection, "forecast", read_only=True)
                    if table_exists(connection, "generations") and (saved := saved_request(connection)):
                        return saved
            raise

    def build_and_save(connection):
        if saved := saved_request(connection):
            return saved
        pinned = read_in_snapshot(connection, weight_from_candidate) if weight_from_candidate else None
        frozen_params = dict(params)
        if method == MANUAL_REFERENCE_METHOD and weight_basis is None:
            frozen_params["weight_basis"] = default_manual_basis(market, portfolio, scope, pinned)
            validate_manual_weight(market, frozen_params["weight_basis"])
        payload, _ = _candidate_and_history(
            connection, market, portfolio.strip(), delivery_date, cutoff, scope, frozen_params, reference_dates,
            method, pinned=pinned, expected_roster_version=expected_roster_version,
            expected_settlement_revision=expected_settlement_revision, roster_version=roster_version,
            correction_of=correction_of,
        )
        candidate_id = "FC_" + _fingerprint(payload)
        if expected_candidate_id is not None and candidate_id != expected_candidate_id:
            raise ForecastInputsChanged("预览后名单、结算或样本已变化，请重新预览后再生成。")
        inserted = connection.execute("""
            INSERT INTO forecast.candidates (candidate_id, payload) VALUES (%s, %s)
            ON CONFLICT (candidate_id) DO NOTHING
        """, (candidate_id, Jsonb(payload)))
        if inserted.rowcount:
            record_inputs(connection, "candidate", candidate_id, payload)
        saved = connection.execute("""
            INSERT INTO forecast.generations (request_id, command_hash, candidate_id, actor) VALUES (%s,%s,%s,%s)
            ON CONFLICT (request_id) DO NOTHING RETURNING request_id
        """, (receipt, command_hash, candidate_id, operator)).fetchone()
        if not saved:
            raise ForecastInputsChanged("生成标识已被使用，请重读生成记录")
        return read_in_snapshot(connection, candidate_id)

    return publish_snapshot(dsn, market, "candidates", build_and_save, additional_tables=("generations",))


def generation_history(conn, candidate_id):
    if not table_exists(conn, "generations"):
        return []
    with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        return cur.execute("""SELECT request_id, actor, created_at FROM forecast.generations
                              WHERE candidate_id=%s ORDER BY created_at DESC, request_id""",
                           (candidate_id,)).fetchall()


def read(dsn: str, candidate_id: str) -> dict:
    with read_connection(dsn) as connection:
        begin_snapshot(connection, "forecast", read_only=True)
        if not table_exists(connection, "candidates"):
            raise VersionNotFound("候选预测版本不存在")
        return projection(connection, ("candidate", candidate_id), lambda: read_in_snapshot(connection, candidate_id))


def list_candidates(dsn: str, market: str | None = None, portfolio: str | None = None,
                    delivery_date: date | None = None) -> list[dict]:
    with read_connection(dsn) as connection:
        begin_snapshot(connection, "forecast", read_only=True)
        if not table_exists(connection, "candidates"):
            return []
        key = ("candidate_headers", market, portfolio, delivery_date)
        return projection(connection, key, lambda: _headers(connection, market, portfolio, delivery_date))


def _headers(connection, market, portfolio, delivery_date):
    with connection.cursor(row_factory=psycopg.rows.dict_row) as cursor:
        result = cursor.execute("""
            SELECT candidate_id, generated_at, market, portfolio, delivery_date, scope, cutoff, coverage,
                   observed_mwh, total_mwh, settlement_revision, roster_version, method,
                   params->>'weight_basis' AS weight_basis, params->'shutdown_users' AS shutdown_users,
                   params->'reference_segments' AS reference_segments,
                   COALESCE(shared_reference_dates, NULLIF(weather_selection->'selected_dates', 'null'::jsonb),
                            params->'reference_dates') AS reference_dates,
                   correction_of, roster_evidence,
                   jsonb_array_length(correction_excluded_users) AS correction_excluded,
                   jsonb_array_length(correction_added_users) AS correction_added,
                   jsonb_array_length(params->'zeroed_users') AS zeroed
            FROM forecast.candidates
            CROSS JOIN LATERAL jsonb_to_record(payload) AS header(
                market text, portfolio text, delivery_date text, scope text, cutoff text, coverage jsonb,
                observed_mwh text, total_mwh text, settlement_revision jsonb, roster_version text,
                method text, params jsonb, shared_reference_dates jsonb, weather_selection jsonb,
                correction_of text, roster_evidence jsonb, correction_excluded_users jsonb, correction_added_users jsonb)
            WHERE (%(market)s::text IS NULL OR payload->>'market' = %(market)s)
              AND (%(portfolio)s::text IS NULL OR payload->>'portfolio' = %(portfolio)s)
              AND (%(day)s::text IS NULL OR payload->>'delivery_date' = %(day)s)
            ORDER BY generated_at DESC, candidate_id
        """, {"market": market, "portfolio": portfolio, "day": delivery_date.isoformat() if delivery_date else None}).fetchall()
    return [{**row, "generated_at": row["generated_at"].astimezone(timezone.utc).isoformat()} for row in result]


def broken_corrections(conn, market):
    if not conn.execute("SELECT to_regclass('forecast.candidates') AS relation").fetchone()["relation"]:
        return []
    return conn.execute("""
        SELECT c.candidate_id, c.payload->>'delivery_date' AS day, c.payload->>'correction_of' AS original
        FROM forecast.candidates c LEFT JOIN forecast.candidates p ON p.candidate_id=c.payload->>'correction_of'
        WHERE c.payload->>'market'=%s AND c.payload->>'correction_of' IS NOT NULL AND p.candidate_id IS NULL
        ORDER BY c.generated_at DESC
    """, (market,)).fetchall()
