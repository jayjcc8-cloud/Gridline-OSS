"""City weights and hourly profiles used by the reference calendar, candidates and daily reports."""

from contextlib import nullcontext
from datetime import date, datetime, timezone
from typing import Literal

from psycopg import sql

from ..markets import LOCAL, cutoff_source, market_store, market_weather_weights, settlement_schema
from ..markets.registry import weather_comparison
from ..markets.projections import projection
from ..markets.weather_archive import UNITS, timestamp
from ..portfolio.rosters import member_scope_issue, read_version, resolve


WeightBasis = Literal["portfolio_actuals", "published_city_consumption", "roster_city_actuals"]


def validate_reference_cutoff(market, delivery_date, cutoff):
    market_store(market)
    if cutoff.utcoffset() is None or cutoff > datetime.now(timezone.utc):
        raise ValueError("资料截止时刻须带时区并且已经到达")
    if cutoff.astimezone(LOCAL).date() >= delivery_date:
        raise ValueError("日前资料截止须早于交付日开始")


def validate_manual_weight(market, basis):
    if basis not in market_weather_weights(market).MANUAL_WEIGHT_OPTIONS:
        raise ValueError(f"该市场的手选参考日不支持城市权重 {basis}")


def default_manual_basis(market, portfolio, scope, pinned=None):
    if pinned is not None:
        return (pinned.get("params") or {}).get("weight_basis") or "portfolio_actuals"
    return market_weather_weights(market).MANUAL_DEFAULTS.get(portfolio.strip(), "portfolio_actuals")


def roster_weight_basis(market, scope, basis):
    return scope == "roster" and basis in market_weather_weights(market).ROSTER_WEIGHT_BASES


def _roster_weights(connection, market, portfolio, delivery_date, cutoff, basis, roster, source, stopped, release=None):
    key = ("roster_weights", market, portfolio.strip(), delivery_date, cutoff.astimezone(timezone.utc).isoformat(),
           basis, roster["roster_version"], source["snapshot_id"], source["revision"], source.get("semantics_id"),
           str(source.get("date_from")), str(source.get("date_to")), release["release_id"] if release else None, stopped)
    return projection(connection, key, lambda: _calculate_weights(connection, market, portfolio, delivery_date, cutoff,
                                                                  basis, roster, source, stopped, release), frozen=True)


def _calculate_weights(connection, market, portfolio, delivery_date, cutoff, basis, roster, source, stopped, release):
    try:
        if not set(roster["members"]).difference(stopped):
            raise ValueError("交付日没有参与天气加权的用户")
        weights = market_weather_weights(market).roster_weights(
            connection, portfolio, delivery_date, cutoff, source, roster, basis=basis, excluded=stopped, release=release,
        )
        result = {"weights": {k: v for k, v in weights.items() if k != "member_amounts"}, "weight_gap": None}
    except ValueError as error:
        result = _gap(market, basis, error)
    if stopped:
        result = {**result, "shutdown_users": list(stopped)}
    return result


def frozen_weights(candidate):
    evidence = candidate.get("reference_weather")
    if evidence is not None:
        return evidence
    selection = candidate.get("weather_selection") or {}
    weights = selection.get("weights")
    if weights:
        return {"weights": {k: v for k, v in weights.items() if k != "member_amounts"},
                "weight_gap": None if weights.get("cities") else selection.get("reason") or "缺少可用城市权重"}
    return None


def _gap(market, basis, error):
    weights = {**market_weather_weights(market).gap_identity(basis), **getattr(error, "evidence", {})}
    return {"weights": weights, "weight_gap": str(error)}


def _roster_inputs(connection, market, portfolio, delivery_date, cutoff, roster, pinned):
    if not pinned:
        source = cutoff_source(market, connection, cutoff)
        return roster or resolve(connection, market, portfolio.strip(), delivery_date, cutoff, persist=False), source
    roster = roster or read_version(connection, pinned["roster_version"])
    source = pinned["input"]
    adapter = market_weather_weights(market)
    if adapter.USES_PROFILE_RELEASES:
        source = adapter.frozen_source(connection, source)
    return roster, source


def reference_weights(connection, market, portfolio, scope, delivery_date, cutoff, weight_basis, *,
                      roster=None, pinned=None, shutdown_users=(), settlement_revision=None):
    stopped = tuple(sorted(set(shutdown_users)))
    dynamic = roster_weight_basis(market, scope, weight_basis)
    if stopped and scope != "roster":
        raise ValueError("停产判断仅适用于交付日代理名单")
    if pinned:
        if (pinned["market"], pinned["portfolio"], pinned["scope"], pinned["delivery_date"],
                datetime.fromisoformat(pinned["cutoff"])) != (market, portfolio.strip(), scope, delivery_date.isoformat(), cutoff):
            raise ValueError("原候选与当前市场、组合、范围、交付日或资料截止不匹配")
        if dynamic and roster and pinned["roster_version"] != roster["roster_version"]:
            raise ValueError("名单已修订，请用新名单重新选日并核对组合权重")
        if dynamic and settlement_revision is not None and pinned["settlement_revision"] != settlement_revision:
            raise ValueError("结算实绩已修订，请用新实绩重新选日并核对组合权重")
        evidence = pinned.get("full_roster_weather") if dynamic and not stopped else None
        evidence = evidence or frozen_weights(pinned)
        basis = (pinned.get("params") or {}).get("weight_basis") or "portfolio_actuals"
        if evidence is not None and basis == weight_basis and (not dynamic or tuple(evidence.get("shutdown_users", ())) == stopped):
            if not evidence.get("weight_gap"):
                known_at = timestamp(evidence["weights"].get("available_at"))
                if known_at is None or known_at > cutoff:
                    return {**evidence, "weight_gap": "原候选的城市权重在资料截止时尚不可用，可切换城市权重后比较。"}
            return evidence
    if dynamic:
        try:
            roster, source = _roster_inputs(connection, market, portfolio, delivery_date, cutoff, roster, pinned)
        except ValueError as error:
            return {**_gap(market, weight_basis, error), **({"shutdown_users": list(stopped)} if stopped else {})}
        if any(code not in roster["members"] or member_scope_issue(roster, code, source["meter_scope"]) for code in stopped):
            raise ValueError("停产户不在可调整的交付日名单中")
        adapter = market_weather_weights(market)
        release = None
        if adapter.USES_PROFILE_RELEASES:
            original = ((pinned.get("full_roster_weather") or frozen_weights(pinned) or {}).get("weights", {})
                        if pinned else {})
            release = adapter.profile_release(connection, cutoff, source["revision"], weight_basis, original)
        if stopped and weight_basis == "portfolio_actuals":
            baseline = (pinned or {}).get("full_roster_weather") or (frozen_weights(pinned) if pinned else None)
            if not baseline or baseline.get("shutdown_users") or baseline["weights"].get("basis") != weight_basis:
                baseline = _roster_weights(connection, market, portfolio, delivery_date, cutoff, weight_basis, roster, source, ())
            observed = baseline["weights"].get("observation_date")
            if observed:
                source = {**source, "date_from": observed, "date_to": observed}
        return _roster_weights(connection, market, portfolio, delivery_date, cutoff, weight_basis, roster, source, stopped, release)
    try:
        weights = market_weather_weights(market).comparison_weights(
            connection, delivery_date, cutoff, weight_basis, roster)
    except ValueError as error:
        return _gap(market, weight_basis, error)
    return {"weights": {k: v for k, v in weights.items() if k != "member_amounts"}, "weight_gap": None}


def draft_weather(connection, candidate, stopped):
    params = candidate.get("params") or {}
    basis = params.get("weight_basis") or "portfolio_actuals"
    if not roster_weight_basis(candidate["market"], candidate["scope"], basis):
        return None
    zeroed = params.get("zeroed_users", [])
    stopped = sorted(set(stopped).union(zeroed))
    original = frozen_weights(candidate)
    if original and original.get("shutdown_users", []) == stopped:
        return original
    if not original and (not stopped or not candidate.get("input", {}).get("snapshot_id")):
        return None
    # Decision sessions use the forecast schema; settlement readers require their
    # market's search path. All following decision writes are schema-qualified.
    connection.execute(sql.SQL("SET LOCAL search_path TO {}, pg_catalog").format(sql.Identifier(settlement_schema(candidate["market"]))))
    result = reference_weights(connection, candidate["market"], candidate["portfolio"], candidate["scope"],
                               date.fromisoformat(candidate["delivery_date"]), datetime.fromisoformat(candidate["cutoff"]),
                               basis, pinned=candidate, shutdown_users=stopped)
    return {**result, "zeroed_users": zeroed} if zeroed else result


def reference_profiles(market, delivery_date, dates, cutoff, evidence, *, allow_late_weights=False):
    """Omit the delivery date when reading only historical grid estimates."""
    comparison = weather_comparison(market)
    gap = evidence["weight_gap"]
    if gap:
        target = comparison.missing_day(delivery_date, gap) if delivery_date is not None else None
        return target, [comparison.missing_day(day, gap) for day in dates]
    return comparison.compare_days(delivery_date, dates, cutoff, evidence["weights"],
                                   allow_late_weights=allow_late_weights)


def reference_comparison(dsn, *, market, portfolio, scope, delivery_date, cutoff, reference_dates,
                         weight_basis=None, load_pinned=None, shutdown_users=None):
    """Validate the request before loading any candidate supplied by the caller."""
    validate_reference_cutoff(market, delivery_date, cutoff)
    if scope != "roster":
        raise ValueError("历史样本试算已移除，请使用交付日代理名单")
    pinned = load_pinned() if load_pinned else None
    if weight_basis is None:
        weight_basis = default_manual_basis(market, portfolio, scope, pinned)
    validate_manual_weight(market, weight_basis)
    dates = list(dict.fromkeys(reference_dates))
    if any(d >= cutoff.astimezone(LOCAL).date() for d in dates):
        raise ValueError("参考日须在资料截止时已经完整结束")
    with (market_store(market)._read(dsn) if roster_weight_basis(market, scope, weight_basis) else nullcontext()) as connection:
        stopped = shutdown_users if shutdown_users is not None else ((pinned or {}).get("params") or {}).get("shutdown_users", [])
        evidence = reference_weights(connection, market, portfolio, scope, delivery_date, cutoff, weight_basis,
                                     pinned=pinned, shutdown_users=stopped)
    target, references = reference_profiles(market, delivery_date, dates, cutoff, evidence)
    return {"delivery_date": delivery_date.isoformat(), "cutoff": cutoff.isoformat(), "weight_basis": weight_basis,
            **evidence, "units": UNITS, "target": target, "references": references}
