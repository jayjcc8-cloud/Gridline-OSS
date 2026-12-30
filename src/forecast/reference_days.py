"""Dates a trader can select at a given day-ahead settlement cutoff."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import partial

from ..amounts import exact_sum
from ..local_db import local_connection
from ..markets import LOCAL, cutoff_source, market_store, market_weather_weights, settlement_day_totals
from ..markets.day_types import known_day_type
from ..markets.history import comparable_history, forecast_history, history_limits
from ..markets.projections import projection
from ..samples import coverage_by_day
from ..sample_processing import changes
from ..portfolio.rosters import delivery_roster, known_portfolios, member_scope_issue, resolve
from . import candidates, schedule
from .roster_coverage import reconcile
from .reference_weather import reference_comparison, validate_reference_cutoff as _validate_cutoff


def roster_options(market: str, delivery_date: date, cutoff: datetime | None = None, portfolio: str | None = None):
    basis = "explicit"
    if cutoff is None:
        now = datetime.now(LOCAL).replace(microsecond=0)
        if delivery_date == date.min:
            raise ValueError("交付日须有前一日的资料截止")
        if delivery_date > now.date():
            cutoff, basis = now, "live"
        else:
            cutoff = schedule.planned_cutoff(delivery_date, schedule.configured_settings(), market, portfolio)
            if cutoff is None:
                market_store(market)
                return {"portfolios": [], "weight_options": {}, "cutoff": None, "cutoff_basis": "manual"}
            basis = "schedule"
    _validate_cutoff(market, delivery_date, cutoff)
    with market_store(market)._read(local_connection()) as conn:
        return {"cutoff": cutoff.isoformat(), "cutoff_basis": basis,
                "portfolios": known_portfolios(conn, market, delivery_date, cutoff),
                "weight_options": market_weather_weights(market).MANUAL_WEIGHT_OPTIONS}


def roster_preview(dsn, *, market, portfolio, delivery_date, cutoff, reference_dates, comparison=False):
    _validate_cutoff(market, delivery_date, cutoff)
    dates = sorted(set(reference_dates))
    if comparison and not dates:
        raise ValueError("负荷对照需要至少一个参考日")
    with market_store(market)._read(dsn) as conn:
        roster = resolve(conn, market, portfolio.strip(), delivery_date, cutoff, persist=False)
        if not reference_dates:
            return reconcile(roster)
        source, intervals, days, history = forecast_history(
            conn, delivery_date, cutoff, None, dates, market=market,
            user_codes=roster["members"] if comparison else None,
        )
    history = comparable_history(history, history_limits(roster))
    coverage = reconcile(roster, days, history, revision=source["revision"],
                         meter_scope=source["meter_scope"], period_count=len(intervals))
    if not comparison:
        return coverage
    common = [code for code in roster["members"] if code not in coverage["gaps"]]
    compared = []
    for day, coverage_day in zip(days, coverage["days"], strict=True):
        rows = [history[code][day] for code in common]
        totals = settlement_day_totals(rows)
        compared.append({"date": day.isoformat(), "day_type": known_day_type(day, cutoff),
                         "covered": coverage_day["covered"], "daily_mwh": totals["total_mwh"],
                         "hours": [h["mwh"] for h in totals["hours"]],
                         "corrected_cells": sum(len(row.get("sample_changes", ())) for row in rows)})
    mean_hours = [format(Decimal(exact_sum(column)) / len(days), "f") if common else None
                  for column in zip(*(item["hours"] for item in compared), strict=True)]
    return {"members": len(roster["members"]), "common_users": len(common), "days": compared, "mean_hours": mean_hours,
            "settlement_revision": source["revision"], "unit": source["unit"],
            "target_day_type": known_day_type(delivery_date, cutoff)}


def _calendar(conn, store, market, portfolio, delivery_date, cutoff, roster_version):
    source = cutoff_source(market, conn, cutoff)
    roster = delivery_roster(conn, market, portfolio, delivery_date, cutoff, roster_version)
    codes = [u for u in roster["members"] if not member_scope_issue(roster, u, source["meter_scope"])]
    revision = source["revision"]
    if not codes or not source["date_from"] or not source["date_to"]:
        return revision, []
    first = date.fromisoformat(str(source["date_from"]))
    last = min(date.fromisoformat(str(source["date_to"])), cutoff.astimezone(LOCAL).date() - timedelta(days=1))
    if first > last:
        return revision, []
    edits = changes(conn, market, revision, first, last, cutoff, codes)
    limits = history_limits(roster)
    # Keep the aggregate SQL path. Only split the range at a change of eligible accounts.
    bounds = sorted({first, last + timedelta(days=1), *(d for d in limits.values() if d and first < d <= last)})
    counts = {}
    for start, stop in zip(bounds, bounds[1:]):
        active = [u for u in codes if u not in limits or limits[u] and limits[u] <= start]
        if active:
            selected = [e for e in edits if start <= e["day"] < stop and e["user_code"] in active]
            counts.update(coverage_by_day(store, conn, revision, start, stop - timedelta(days=1), active, {}, selected))
    return revision, [(day, total) for day, entry in sorted(counts.items(), reverse=True)
                      if (total := entry["original"] + entry["corrected"])]


def available_dates(dsn, *, market, portfolio, scope, delivery_date, cutoff, year_month=None, roster_version=None):
    _validate_cutoff(market, delivery_date, cutoff)
    if scope != "roster":
        raise ValueError("历史样本试算已移除，请使用交付日代理名单")
    store = market_store(market)
    key = ("reference_days", market, portfolio.strip(), delivery_date, cutoff, roster_version)
    with store._read(dsn) as conn:
        revision, rows = projection(conn, key, lambda: _calendar(
            conn, store, market, portfolio, delivery_date, cutoff, roster_version))
    months = list(dict.fromkeys(day.isoformat()[:7] for day, _ in rows))
    month = year_month or (months[0] if months else None)
    return {"revision": revision, "year_month": month, "months": months,
            "days": [{"date": day.isoformat(), "covered_users": count, "day_type": known_day_type(day, cutoff)}
                     for day, count in rows if day.isoformat()[:7] == month]}


def reference_weather_data(dsn, *, market, portfolio, scope, delivery_date, cutoff, reference_dates,
                           weight_basis=None, weight_from_candidate=None, shutdown_users=None):
    load = partial(candidates.read, dsn, weight_from_candidate) if weight_from_candidate else None
    return reference_comparison(dsn, market=market, portfolio=portfolio, scope=scope, delivery_date=delivery_date,
                                cutoff=cutoff, reference_dates=reference_dates, weight_basis=weight_basis,
                                load_pinned=load, shutdown_users=shutdown_users)
