"""核查实绩及修订。overview 概览，detail 全部用户，hour 分时，meters 原始记录，user 单户。"""

from datetime import date as Date, datetime, timedelta
import json
from typing import Literal, get_args
import argparse

from pydantic import BaseModel, Field

from .. import primary
from ..cli import Once, Parser, UsageError
from ..local_db import ROOT, local_connection, read_snapshot
from ..modeling.forward_reports import next_delivery
from . import LOCAL, market_store
from .monitor import MeterFilter, get_day, get_meters, get_user
from .registry import ENABLED_MARKETS, Market, registered, settlement_schema, weather_directory


def weather_status(market):
    path = weather_directory(market).parent / "sync-state.json"
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    now = datetime.now(LOCAL)
    result = {"observation_age_days": None, "forecast_age_hours": None}
    for key, parse in [("observations", Date.fromisoformat), ("forecasts", datetime.fromisoformat)]:
        try:
            value = parse(state[key])
            if isinstance(value, datetime) and value.utcoffset() is None:
                raise ValueError
            result[key] = value.isoformat()
            if key == "observations":
                result["observation_age_days"] = (now.date() - value).days
            else:
                result["forecast_age_hours"] = int((now - value).total_seconds() // 3600)
        except (KeyError, ValueError, TypeError):
            result[key] = None
    return result


def _scheduled_load(market, now):
    """Only display a scheduled receipt and its matching archived period. Never run a forecast."""
    from ..forecast import periods, schedule

    settings = schedule.configured_settings(ROOT)
    portfolios = settings.get("portfolios", {}).get(market, ())
    if not portfolios:
        return []
    today = now.astimezone(LOCAL).date()
    day = today + timedelta(days=int(now >= schedule.cutoff_at(settings, today)))
    cutoff = schedule.delivery_cutoff(day, settings)
    dsn = local_connection()
    summaries = []
    for portfolio in portfolios:
        item = {"portfolio": portfolio, "date": day, "cutoff": cutoff}
        summaries.append(item)
        with read_snapshot(dsn, "forecast") as conn:
            if not schedule.has_receipts(conn):
                continue
            candidate = schedule.saved_candidate(conn, portfolio, day, cutoff, latest=False, market=market)
            if not candidate:
                continue
            row = conn.execute("""
                SELECT generated_at, payload->>'total_mwh' AS total_mwh, payload->'coverage' AS coverage
                FROM forecast.candidates WHERE candidate_id=%s AND payload->>'market'=%s
                  AND payload->>'portfolio'=%s AND payload->>'delivery_date'=%s
                  AND (payload->>'cutoff')::timestamptz=%s AND payload->>'unit'='MWh'
            """, (candidate, market, portfolio, str(day), cutoff)).fetchone()
            if not row:
                raise ValueError("定时预测回执与版本不一致")
            item.update(candidate_id=candidate, **row)
            end = day + timedelta(days=6)
            if market == "guangdong" and not settings.get("guangdong_hour_blend_from"):
                continue
            try:
                ids = schedule.linked_periods(conn, ROOT, market, portfolio, day, end, cutoff, candidate)
            except (OSError, ValueError, LookupError, TypeError):
                item["period_issue"] = "七日预测归档无法核实"
                continue
        try:
            if len(ids) != 1:
                item["period_issue"] = "七日预测待归档" if not ids else "七日预测有多份归档，待核对"
                continue
            period = periods.read(dsn, ids[0])
            if market == "guangdong" and period["days"][0]["expected_candidate_id"] != candidate:
                raise ValueError("广东多日首日与日前不符")
            if (period["market"] != market or period["portfolio"] != portfolio or period["unit"] != "MWh"
                    or period["horizon"] != "multi_day" or period["start_date"] != str(day)
                    or period["end_date"] != str(end) or datetime.fromisoformat(period["cutoff"]) != cutoff
                    or [d["date"] for d in period["days"]] != [str(day + timedelta(days=i)) for i in range(7)]):
                raise ValueError("七日预测与定时归档不一致")
            item.update(period_id=ids[0], days=[{k: d[k] for k in ("date", "total_mwh", "observed_mwh", "covered", "members")}
                                               for d in period["days"]])
        except (OSError, ValueError, LookupError, TypeError):
            item["period_issue"] = "七日预测归档无法核实"
    return summaries


def _overview(market, selected_date, revision, *, actuals_at=None, compact=False):
    settlement_schema(market)
    spec = registered(market)
    state = {"weather": weather_status(market) if spec.weather else None}
    receipt = primary.replication_status()
    if receipt:
        state["sync"] = {"received_at": receipt["received_at"], "failed": receipt["failed"]}
        if market == "hainan" and isinstance(ledger := receipt.get("hainan_ledger"), dict):
            state["sync"]["ledger"] = {key: ledger.get(key) for key in ("checked_at", "status", "through", "summary_through")}
    # Looking at an older business day must not make today's scheduled jobs disappear.
    if spec.forward and revision is None:
        now = datetime.now(LOCAL)
        state["forward"] = next_delivery(ROOT, market, now.date())
        try:
            state["scheduled"] = _scheduled_load(market, now)
        except (OSError, ValueError, LookupError):
            state["forecast_issue"] = "定时预测或归档无法核实，请核查生成回执。"
    try:
        day = get_day(local_connection(), selected_date, revision, market=market, actuals_at=actuals_at,
                      summary_only=compact)
    except ValueError as error:
        return {"market": market, **state, "settlement_issue": "settlement_unavailable" if compact else str(error)}
    if compact:
        fields = ("market", "date", "day_type", "revision", "available_at", "availability_basis", "meter_scope",
                  "unit", "unit_status", "interval_semantics", "interval_status", "trial", "actuals_at",
                  "latest_received_date", "latest_observed_date", "latest_file_date", "user_hourly_batch",
                  "summary", "hours")
        return {key: day[key] for key in fields if key in day} | state
    return {key: value for key, value in day.items() if key != "users"} | state | {
        "user_codes": sorted(row["user_code"] for row in day["users"])}


class Query(BaseModel):
    date: Date | None = None
    actuals_at: datetime | None = None
    revision: int | None = Field(default=None, ge=1, le=2147483647)
    market: Market = ENABLED_MARKETS[0]
    view: Literal["overview", "detail", "hour", "meters", "user"] = "overview"
    hour: int | None = Field(default=None, ge=0, le=23)
    include_unflagged: bool = False
    flag: MeterFilter = "flagged"
    q: str = Field(default="", max_length=256)
    offset: int = Field(default=0, ge=0)
    limit: int | None = Field(default=None, ge=1, le=100)
    user_code: str | None = None
    profile: bool = False
    account: str | None = None
    meter: str | None = None


def _meters(query):
    fields = market_store(query.market).MONITOR_ID_FIELDS
    supplied = query.model_dump(include={"user_code", "account", "meter"}, exclude_none=True)
    if supplied and (supplied.keys() != set(fields) or not all(supplied.values())):
        raise ValueError("核查该市场的一条原始记录须提供 " + "、".join(fields))
    identity = tuple(supplied[k] for k in fields) if supplied else None
    return get_meters(local_connection(), query.date, query.revision, market=query.market, flag=query.flag,
                      q=query.q, offset=query.offset, limit=query.limit or 10, identity=identity)


def _hour(query):
    if query.hour is None:
        raise ValueError("请提供要核查的小时")
    if query.offset and query.limit is None:
        raise ValueError("分时核查分页时须同时提供 limit")
    return get_day(local_connection(), query.date, query.revision, market=query.market, hour=query.hour,
                   include_unflagged=query.include_unflagged, offset=query.offset, limit=query.limit,
                   actuals_at=query.actuals_at)


def inspect(query, *, compact=False):
    market, day, revision = query.market, query.date, query.revision
    if query.view == "overview":
        return _overview(market, day, revision, actuals_at=query.actuals_at, compact=compact)
    if query.view == "meters":
        return _meters(query)
    if query.view == "hour":
        return _hour(query)
    if query.view == "user":
        if not query.user_code:
            raise ValueError("请指定用户编码")
        return get_user(local_connection(), query.user_code, day, revision, market=market, profile=query.profile,
                        actuals_at=query.actuals_at)
    return get_day(local_connection(), day, revision, market=market, actuals_at=query.actuals_at)


def execute(argv=None, *, compact=False):
    parser = Parser(prog="gridline monitor", description=__doc__, allow_abbrev=False,
                    argument_default=argparse.SUPPRESS)
    parser.add_argument("--market", action=Once, choices=ENABLED_MARKETS, required=True)
    parser.add_argument("--date", action=Once, type=Date.fromisoformat)
    parser.add_argument("--revision", action=Once, type=int)
    parser.add_argument("--actuals-at", action=Once, type=datetime.fromisoformat, help="海南逐户实绩截止，须带时区")
    parser.add_argument("--view", action=Once, choices=get_args(Query.model_fields["view"].annotation))
    parser.add_argument("--hour", action=Once, type=int, help="分时查询，0 到 23")
    parser.add_argument("--include-unflagged", action="store_true")
    parser.add_argument("--flag", action=Once, choices=get_args(MeterFilter))
    parser.add_argument("--q", action=Once)
    parser.add_argument("--offset", action=Once, type=int)
    parser.add_argument("--limit", action=Once, type=int)
    parser.add_argument("--user-code", action=Once)
    parser.add_argument("--account", action=Once)
    parser.add_argument("--meter", action=Once)
    parser.add_argument("--profile", action="store_true", help="单户附带近 25 日逐时曲线")
    try:
        query = Query(**vars(parser.parse_args(argv)))
        fields = query.model_fields_set - {"market", "date", "revision", "view"}
        allowed = {"hour": {"hour", "include_unflagged", "offset", "limit"},
                   "user": {"user_code", "profile"}}.get(query.view, set())
        if query.view == "meters":
            identity = set(market_store(query.market).MONITOR_ID_FIELDS)
            if fields & identity:
                if fields != identity:
                    raise UsageError("incomplete_or_conflicting_meter_identity")
                allowed = identity
            else:
                allowed = {"flag", "q", "offset", "limit"}
        elif query.market == "hainan":
            allowed.add("actuals_at")
        if fields - allowed:
            raise UsageError("unsupported_view_options")
        if query.view == "user" and not (query.user_code or "").strip():
            raise UsageError("user_code_required")
        if query.view == "hour" and (query.hour is None or (query.offset and query.limit is None)):
            raise UsageError("invalid_hour_or_pagination")
        if query.actuals_at and (query.actuals_at.utcoffset() is None or query.actuals_at > datetime.now(LOCAL)):
            raise UsageError("invalid_actuals_cutoff")
    except ValueError as exc:
        reason = str(exc) if isinstance(exc, UsageError) else "invalid_arguments"
        return 64, dict(schema_version=1, command="monitor", status="invalid_arguments", errors=[reason])
    return 0, inspect(query, compact=compact)


def main():
    code, data = execute()
    print(json.dumps(data, ensure_ascii=False, allow_nan=False, default=str))
    return code
