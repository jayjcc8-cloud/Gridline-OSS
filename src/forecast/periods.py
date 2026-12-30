"""Immutable periods built from daily forecasts or shared weekday templates."""

from calendar import monthrange
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone

import psycopg
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from ..migrations import ensure
from .inputs import record as record_inputs
from ..hainan_readiness import require_synced
from ..local_db import read_connection
from .storage import publish_snapshot, table_exists
from ..markets import LOCAL, market_store
from ..markets.registry import require_enabled
from ..markets.history import history_limits, sample_history
from ..portfolio import rosters
from . import candidates, recent_load, roster_coverage
from .reference_model import model_user
from ..amounts import exact_sum, input_mwh
from ..versions import fingerprint


METHOD = "weekday_period_mean_v1"
MULTI_DAY_MAX_GAP_DAYS = 14
HORIZONS = ("multi_day", "monthly", "annual")


def _validate(horizon, start_date, end_date, market, portfolio, scope, cutoff):
    market_store(market)
    if not portfolio.strip() or scope != "roster":
        raise ValueError("历史样本试算已移除，请使用交付日代理名单")
    if cutoff.utcoffset() is None or cutoff > datetime.now(timezone.utc):
        raise ValueError("资料截止时间须带时区且不晚于当前时间")
    if cutoff > datetime.combine(start_date, time.min, LOCAL):
        raise ValueError("资料截止时间不能晚于首个交付日开始")
    if horizon not in HORIZONS:
        raise ValueError("请选择多日、月度或年度预测")
    if horizon == "multi_day" and not 2 <= (end_date - start_date).days + 1 <= 366:
        raise ValueError("多日预测须选择连续 2 至 366 个交付日")
    if horizon == "monthly" and (start_date.day != 1 or end_date != start_date.replace(
            day=monthrange(start_date.year, start_date.month)[1])):
        raise ValueError("月度预测须覆盖一个完整自然月")
    if horizon == "annual" and (start_date != date(start_date.year, 1, 1) or end_date != date(start_date.year, 12, 31)):
        raise ValueError("年度预测须覆盖一个完整自然年")


def _range_groups(conn, market, portfolio, start, end, cutoff):
    frozen = rosters.resolve_span(conn, market, portfolio, start, end, cutoff)
    groups = {}
    for day, roster in frozen.items():
        if roster is None:
            groups[day] = {"roster_version": None, "members": [], "conflicts": {}, "scopes": {}}
        else:
            groups[day] = {key: roster[key] for key in ("roster_version", "members", "conflicts", "scopes")}
            if limits := history_limits(roster):
                groups[day]["history_start"] = {code: first and str(first) for code, first in limits.items()}
    return groups


def _scoped_users(group, template, meter_scope):
    for code in group["members"]:
        limits = group.get("history_start", {})
        model = (template["by_start"][limits[code] or "review"][code]
                 if code in limits else template["users"][code])
        assigned = group["scopes"].get(code)
        reason = rosters.member_scope_issue(group, code, meter_scope)
        if reason:
            yield {**model, "meter_scope": assigned, "values": [None] * 24,
                   "reference_dates": [], "rejected_dates": [], "gap": reason}
        else:
            yield model


def curve_totals(users):
    available = [u.get("final", u["values"]) for u in users if "final" in u or not u["gap"]]
    covered, members = len(available), len(users)
    complete = bool(members) and members == covered
    subtotals = [exact_sum(column) for column in zip(*available, strict=True)] if covered else [None] * 24
    observed = exact_sum(subtotals)
    return {"members": members, "covered": covered, "observed_mwh": observed,
            "total_mwh": observed if complete else None}, subtotals


def summary(days):
    return {
        "day_count": len(days),
        "complete_days": sum(bool(d["members"]) and d["covered"] == d["members"] for d in days),
        "member_days": sum(d["members"] for d in days),
        "covered_member_days": sum(d["covered"] for d in days),
        "observed_mwh": exact_sum(d["observed_mwh"] for d in days),
        "total_mwh": exact_sum(d["total_mwh"] for d in days) if all(d["total_mwh"] is not None for d in days) else None,
    }


def _calendar(days):
    months = defaultdict(list)
    for row in days:
        months[row["date"][:7]].append(row)
    return {"days": days, "months": [{"month": month, **summary(rows)} for month, rows in months.items()]}


def daily_candidates(conn, start, end, market, portfolio, cutoff, *, persist_roster=False, first=None):
    """Build an ordered control. Month-end weights need earlier curves from this very run."""
    daily = {}
    source = None
    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        try:
            if offset == 0 and first is not None:
                payload = first
            else:
                payload, _ = candidates.similar_candidate(
                    conn, market, portfolio, day, cutoff, persist_roster=persist_roster, max_gap_days=MULTI_DAY_MAX_GAP_DAYS,
                    **({"preceding": daily} if market == "guangdong" else {}),
                )
        except ValueError as exc:
            raise ValueError(f"{day} 无法生成相似日预测，整个区间未保存。{exc}") from exc
        if source is not None and source != payload["input"]:
            raise ValueError(f"{day} 结算输入与区间首日不一致，请重新核对资料截止时间")
        source = payload["input"]
        stamp = day.isoformat()
        daily[stamp] = payload
        plan = payload["similar_days"]
        if first is not None and plan.get("guangdong", {}).get("version") != first["similar_days"]["guangdong"]["version"]:
            raise ValueError("广东多日与日前算法版本不一致")
    return daily


def _build_daily(conn, start, end, market, portfolio, cutoff, *, first=None):
    """Use one database snapshot and cutoff, but each delivery day's own roster and weather."""
    from ..modeling.similar_base import WINDOW

    daily = daily_candidates(conn, start, end, market, portfolio, cutoff, persist_roster=True, first=first)
    source = daily[str(start)]["input"]
    days = []
    for stamp, payload in daily.items():
        day = date.fromisoformat(stamp)
        plan = payload["similar_days"]
        days.append({
            "date": stamp, "weekday": day.weekday(), "day_type": payload["day_type"],
            "roster_effective_from": stamp, "roster_version": payload["roster_version"],
            "reference_start": (day - timedelta(days=WINDOW)).isoformat(),
            "load_through": plan["load_through"], "zeroed": plan["zeroed"], "month_absent": len(plan["month_absent"]),
            "stale": bool(plan["segments"][0]["classes"].get("stale")),
            "fallback": plan["segments"][0]["fallback"], "expected_candidate_id": "FC_" + fingerprint(payload),
            **({"algorithm": plan["guangdong"]["version"], "calendar_basis": payload["calendar_basis"],
                "model_fallback": plan["guangdong"].get("fallback")} if "guangdong" in plan else {}),
            **({"january_reference": plan["january_reference"], "calendar_basis": payload["calendar_basis"]}
               if "january_reference" in plan else {}),
            "members": payload["coverage"]["members"], "covered": payload["coverage"]["covered"],
            "observed_mwh": payload["observed_mwh"], "total_mwh": payload["total_mwh"],
            "subtotal_hours": [hour["observed_mwh"] for hour in payload["hours"]],
        })
    header = {
        "horizon": "multi_day", "market": market, "portfolio": portfolio, "scope": "roster",
        "start_date": start.isoformat(), "end_date": end.isoformat(), "cutoff": cutoff.astimezone(timezone.utc).isoformat(),
        "reference_start": days[0]["reference_start"], "reference_end": max(d["load_through"] for d in days),
        "method": candidates.SIMILAR_METHOD, "unit": source["unit"], "input": source,
        "params": {"max_gap_days": MULTI_DAY_MAX_GAP_DAYS},
        "settlement_revision": source["revision"], "summary": summary(days),
    }
    return header, _calendar(days), {"daily": daily}


def _build(conn, horizon, start, end, market, portfolio, scope, cutoff, params):
    source, first, last, source_days, history = sample_history(
        conn, cutoff, params["lookback_days"], market=market,
    )
    groups = _range_groups(conn, market, portfolio, start, end, cutoff)
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    templates = {}
    # The same account may have two different sample windows during this period.
    cohorts = defaultdict(set)
    for group in groups.values():
        for code in group["members"]:
            cohorts[group.get("history_start", {}).get(code, "")].add(code)
    for weekday in sorted({d.weekday() for d in days}):
        refs = [d for d in source_days if d.weekday() == weekday]
        template = {"reference_window_dates": [d.isoformat() for d in refs], "users": {}}
        for bound, members in cohorts.items():
            dates = refs if bound == "" else [d for d in refs if bound and str(d) >= bound]
            models = {code: model_user(code, source["meter_scope"], None, dates, history.get(code, {}), 24,
                                       params["max_days"], params["min_days"]) for code in sorted(members)}
            if bound == "":
                template["users"] = models
            else:
                template.setdefault("by_start", {})[bound or "review"] = models
        templates[str(weekday)] = template

    periods, cached = [], {}
    active = start
    for day in days:
        if day in groups:
            active = day
        weekday = day.weekday()
        key = (active, weekday)
        if key not in cached:
            users = list(_scoped_users(groups[active], templates[str(weekday)], source["meter_scope"]))
            cached[key], _ = curve_totals(users)
        record = {"date": day.isoformat(), "weekday": weekday, "roster_effective_from": active.isoformat(),
                  "roster_version": groups[active]["roster_version"], **cached[key]}
        periods.append(record)

    header = {
        "horizon": horizon, "market": market, "portfolio": portfolio, "scope": scope,
        "start_date": start.isoformat(), "end_date": end.isoformat(), "cutoff": cutoff.astimezone(timezone.utc).isoformat(),
        "reference_start": first.isoformat(), "reference_end": last.isoformat(),
        "method": METHOD, "unit": source["unit"], "params": params, "input": source,
        "settlement_revision": source["revision"], "summary": summary(periods),
    }
    evidence = {"groups": {d.isoformat(): g for d, g in groups.items()}, "templates": templates}
    return header, _calendar(periods), evidence


def _day_model(header, evidence, start, weekday):
    if header["method"] == candidates.SIMILAR_METHOD:
        return evidence["daily"][start]["users"]
    group = evidence["groups"][start]
    template = evidence["templates"][str(weekday)]
    return list(_scoped_users(group, template, header["input"]["meter_scope"]))


def _coverage_gaps(header, calendar, evidence):
    """Daily snapshots have a distinct roster date. Older periods may share a weekday template."""
    affected = {}
    unscoped = []
    weekdays = defaultdict(list)
    for day in calendar["days"]:
        if not day["members"]:
            unscoped.append(day["date"])
        elif day["covered"] < day["members"]:
            weekdays[day["roster_effective_from"], day["weekday"]].append(day["date"])
    adjustments = evidence.get("adjustments", {})
    for (start, weekday), dates in weekdays.items():
        users = _day_model(header, evidence, start, weekday)
        for user in users:
            reason, code = user["gap"], user["user_code"]
            if not reason:
                continue
            missing = [day for day in dates if code not in adjustments.get(day, {})]
            if missing:
                entry = affected.setdefault(code, {"user_code": code, "days": 0, "first": missing[0], "reasons": set()})
                entry["days"] += len(missing)
                entry["first"] = min(missing[0], entry["first"])
                entry["reasons"].add(reason)
    for row in affected.values():
        row["reasons"] = sorted(row["reasons"])
    return {"empty_dates": unscoped, "users": sorted(affected.values(), key=lambda r: (-r["days"], r["user_code"]))}


def _response(record):
    pid, generated_at, header, *calendar = record
    return {"period_id": pid, "generated_at": generated_at.astimezone(timezone.utc).isoformat(),
            **header, **(calendar[0] if calendar else {})}


def _period_id(header, calendar, evidence):
    # The coverage index is derived at publication, after the immutable ID is assigned.
    identity = {k: v for k, v in calendar.items() if k != "coverage_gaps"}
    return "PF_" + fingerprint([header, identity, evidence])


def frozen_daily(conn, period_id):
    """Read the original multi-day control inside the caller's read-only snapshot."""
    row = conn.execute("""
        SELECT header, calendar, evidence FROM forecast.periods WHERE period_id=%s
    """, (period_id,)).fetchone()
    if not row:
        raise candidates.VersionNotFound("多日版本不存在")
    header, calendar, evidence = (row[k] for k in ("header", "calendar", "evidence"))
    if (header["horizon"] != "multi_day" or header["method"] != candidates.SIMILAR_METHOD
            or header.get("parent_period_id") or _period_id(header, calendar, evidence) != period_id
            or ("coverage_gaps" in calendar and calendar["coverage_gaps"] != _coverage_gaps(header, calendar, evidence))):
        raise candidates.ForecastInputsChanged("对照须使用原始多日版本，且内容和缺户记录须与冻结时一致")
    daily = evidence["daily"]
    dates = [d["date"] for d in calendar["days"]]
    if not dates or sorted(daily) != dates or any(
            "FC_" + fingerprint(daily[d["date"]]) != d["expected_candidate_id"] for d in calendar["days"]):
        raise candidates.ForecastInputsChanged("多日版本与逐日明细不符")
    if (header.get("schedule_candidate_id")
            and header["schedule_candidate_id"] != calendar["days"][0]["expected_candidate_id"]):
        raise candidates.ForecastInputsChanged("多日首日与定时日前候选不符")
    return header, daily


def _save(conn, period_id, header, calendar, evidence):
    calendar = {**calendar, "coverage_gaps": _coverage_gaps(header, calendar, evidence)}
    inserted = conn.execute("""
        INSERT INTO forecast.periods (period_id, header, calendar, evidence)
        VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING
    """, (period_id, Jsonb(header), Jsonb(calendar), Jsonb(evidence)))
    if inserted.rowcount:
        record_inputs(conn, "period", period_id, dict(header=header, calendar=calendar, evidence=evidence))
    born = conn.execute("SELECT generated_at FROM forecast.periods WHERE period_id=%s", (period_id,)).fetchone()[0]
    return _response((period_id, born, header, calendar))


def generate(dsn, *, horizon, start_date, end_date, market, portfolio, scope, cutoff,
             method=None, lookback_days=None, max_days=None, min_days=None):
    _validate(horizon, start_date, end_date, market, portfolio, scope, cutoff)
    # Existing clients specify the weekday settings without a method.
    configured = any(v is not None for v in (lookback_days, max_days, min_days))
    if method is None:
        method = candidates.SIMILAR_METHOD if horizon == "multi_day" and not configured else METHOD
    if method == candidates.SIMILAR_METHOD:
        if horizon != "multi_day" or configured:
            raise ValueError("相似日仅用于多日预测，请勿指定同星期回看天数和参考日数")
        if cutoff.astimezone(LOCAL).date() >= start_date:
            raise ValueError("相似日预测的资料截止须早于首个交付日开始")
    elif method == METHOD:
        params = {"lookback_days": 28 if lookback_days is None else lookback_days,
                  "max_days": 4 if max_days is None else max_days, "min_days": 2 if min_days is None else min_days}
        if not 1 <= params["min_days"] <= params["max_days"] <= params["lookback_days"] <= 366:
            raise ValueError("回看天数范围为 1 至 366，最少和最多参考日数应在回看天数内")
    else:
        raise ValueError("未知期间预测方法")

    def build_and_save(conn):
        if method == candidates.SIMILAR_METHOD:
            header, calendar, evidence = _build_daily(conn, start_date, end_date, market, portfolio.strip(), cutoff)
        else:
            header, calendar, evidence = _build(conn, horizon, start_date, end_date, market,
                                                portfolio.strip(), scope, cutoff, params)
        pid = _period_id(header, calendar, evidence)
        return _save(conn, pid, header, calendar, evidence)

    if market == "hainan":
        require_synced(dsn, cutoff=cutoff, through=end_date)
    return publish_snapshot(dsn, market, "periods", build_and_save)


def list_periods(dsn, horizon=None, *, market=None, portfolio=None):
    if horizon is not None and horizon not in HORIZONS:
        raise ValueError("未知预测期限")
    with read_connection(dsn) as conn:
        if not table_exists(conn, "periods"):
            return []
        rows = conn.execute("""
            SELECT period_id, generated_at, header FROM forecast.periods
            WHERE (%(h)s::text IS NULL OR header->>'horizon' = %(h)s)
              AND (%(market)s::text IS NULL OR header->>'market' = %(market)s)
              AND (%(portfolio)s::text IS NULL OR header->>'portfolio' = %(portfolio)s)
            ORDER BY generated_at DESC, period_id
        """, {"h": horizon, "market": market, "portfolio": portfolio}).fetchall()
    return [_response(r) for r in rows]


def read(dsn, period_id):
    with read_connection(dsn) as conn:
        row = conn.execute("""
            SELECT period_id, generated_at, header, calendar FROM forecast.periods WHERE period_id=%s
        """, (period_id,)).fetchone() if table_exists(conn, "periods") else None
        if row and "coverage_gaps" not in row[3]:
            evidence = conn.execute("SELECT evidence FROM forecast.periods WHERE period_id=%s", (period_id,)).fetchone()[0]
            row[3]["coverage_gaps"] = _coverage_gaps(row[2], row[3], evidence)
    if not row:
        raise LookupError("该期间预测版本不存在")
    require_enabled(row[2]["market"])
    return _response(row)


def _adjusted(users, changes):
    # Weekday templates are shared by several dates. Never mutate their user rows.
    result = []
    for user in users:
        change = changes.get(user["user_code"])
        if change:
            user = {**user, "final": change["values"],
                    "adjustment": {k: change[k] for k in ("actor", "reason", "source")}}
        result.append(user)
    return result


def _require_multi_day(header):
    require_enabled(header["market"])
    if header["horizon"] != "multi_day":
        raise ValueError("近期用电复核仅用于日前和多日预测")


def _read_day(dsn, period_id, delivery_date, *, recent=False, include_context=False):
    """Fetch only the selected daily snapshot or its weekday template and active roster."""
    with read_connection(dsn) as conn:
        record = conn.execute("""
            SELECT header, item,
                   CASE WHEN header->>'method' = %(similar)s THEN evidence #> ARRAY['daily', %(day)s]
                        ELSE evidence #> ARRAY['templates', item->>'weekday'] END,
                   CASE WHEN header->>'method' <> %(similar)s
                        THEN evidence #> ARRAY['groups', item->>'roster_effective_from'] END,
                   evidence #> ARRAY['adjustments', %(day)s]
            FROM forecast.periods
            LEFT JOIN LATERAL jsonb_array_elements(calendar->'days') item ON item->>'date' = %(day)s
            WHERE period_id = %(pid)s
        """, {"pid": period_id, "day": delivery_date.isoformat(),
              "similar": candidates.SIMILAR_METHOD}).fetchone() if table_exists(conn, "periods") else None
        if record is None:
            raise LookupError("该期间预测版本不存在")
        header, item, model, group, changes = record
        if recent or include_context:
            _require_multi_day(header)
        else:
            require_enabled(header["market"])
        if item is None:
            raise LookupError("所选交付日不在该预测期间内")
        if include_context:
            # Resolve identities on the frozen delivery roster, even before a new user has a settlement.
            names = {}
            if version := item.get("roster_version"):
                roster = rosters.delivery_roster(conn, header["market"], header["portfolio"],
                                                date.fromisoformat(item["roster_effective_from"]),
                                                datetime.fromisoformat(header["cutoff"]), version)
                names = roster_coverage.reconcile(roster)["names"]
            children = conn.execute("""
                SELECT period_id, generated_at FROM forecast.periods
                WHERE header->>'parent_period_id' = %s ORDER BY generated_at DESC, period_id
            """, (period_id,)).fetchall()
            item = {**item, "market": header["market"], "portfolio": header["portfolio"],
                    "names": names, "parent_period_id": header.get("parent_period_id"),
                    "children": [{"id": key, "generated_at": stamp} for key, stamp in children]}
    if header["method"] == candidates.SIMILAR_METHOD:
        users = model["users"]
        batches = model.get("reference_source", {}).get("origin", {}).get("user_hourly_batches")
        if batches:
            item = {**item, "user_hourly_batches": batches}
    else:
        users = _scoped_users(group, model, header["input"]["meter_scope"])
    return header, item, model["reference_window_dates"], _adjusted(users, changes or {})


def day_detail(dsn, period_id, delivery_date, *, include_context=False):
    header, selected, refs, users = _read_day(dsn, period_id, delivery_date, include_context=include_context)
    values = selected.get("subtotal_hours")
    if values is None:
        _, values = curve_totals(users)
    hours = [{"hour": h, "observed_mwh": val, "total_mwh": val if selected["total_mwh"] is not None else None}
             for h, val in enumerate(values)]
    return {**selected, "period_id": period_id, "settlement_revision": header["settlement_revision"],
            "reference_window_dates": refs, "hours": hours, "users": users}


def day_calculation(dsn, period_id, delivery_date, user_code):
    """Reproduce the underlying daily model even after a trader adjusts this period."""
    from .evidence import calculation

    with read_connection(dsn) as conn:
        row = conn.execute("""
            SELECT header->>'method', evidence->'daily'->%s::text FROM forecast.periods WHERE period_id=%s
        """, (delivery_date.isoformat(), period_id)).fetchone() if table_exists(conn, "periods") else None
    if row is None:
        raise LookupError("该期间预测版本不存在")
    method, candidate = row
    if method != candidates.SIMILAR_METHOD:
        raise ValueError("该版本使用同星期均值，请按冻结参考日核对")
    if not candidate:
        raise LookupError("所选交付日不在该预测期间内")
    return calculation(dsn, {**candidate, "candidate_id": "FC_" + fingerprint(candidate)}, user_code)


def recent_for_day(dsn, period_id, delivery_date):
    header, _, _, users = _read_day(dsn, period_id, delivery_date, recent=True)
    return recent_load.assess(dsn, header, users)


class UserAdjustment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_code: str = Field(min_length=1)
    values: list[str] = Field(min_length=24, max_length=24)
    actor: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    source: str = Field(min_length=1)


def adjust_user(dsn, period_id, delivery_date, *, user_code, values, actor, reason, source):
    if len(values) != 24:
        raise ValueError("确认逐户调整需要完整的 24 段目标电量")
    change = {"values": [input_mwh(v) for v in values], "actor": actor.strip(),
              "reason": reason.strip(), "source": source.strip()}
    if not all(change.values()):
        raise ValueError("请填写确认人、调整理由和依据来源")
    day = delivery_date.isoformat()
    with psycopg.connect(dsn) as conn:
        record = conn.execute("""
            SELECT header, calendar, evidence FROM forecast.periods WHERE period_id=%s
        """, (period_id,)).fetchone() if table_exists(conn, "periods") else None
        if record is None:
            raise LookupError("该期间预测版本不存在")
        header, calendar, evidence = record
        _require_multi_day(header)
        selected = next((d for d in calendar["days"] if d["date"] == day), None)
        if selected is None:
            raise LookupError("所选交付日不在该预测期间内")
        ensure(conn, "forecast.input_receipts")
        users = _day_model(header, evidence, selected["roster_effective_from"], selected["weekday"])
        user = next((u for u in users if u["user_code"] == user_code), None)
        if not user or user["meter_scope"] != header["input"]["meter_scope"]:
            raise ValueError("该用户未在当日冻结范围内，或其计量归属仍待核实")
        changes = evidence.setdefault("adjustments", {}).setdefault(day, {})
        changes[user_code] = change
        totals, hours = curve_totals(_adjusted(users, changes))
        selected.update(totals)
        if "subtotal_hours" in selected:
            selected["subtotal_hours"] = hours
        month = day[:7]
        for row in calendar["months"]:
            if row["month"] == month:
                row.update(summary([d for d in calendar["days"] if d["date"].startswith(month)]))
                break
        header.update(parent_period_id=period_id, summary=summary(calendar["days"]))
        pid = "PF_" + fingerprint([period_id, day, user_code, change])
        return _save(conn, pid, header, calendar, evidence)
