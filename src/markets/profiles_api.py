"""Local HTTP adapter for markets profiles."""

from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Literal
from fastapi import APIRouter, HTTPException, Query
from pydantic import AwareDatetime
from .registry import Market, market_profiles, market_weather_weights, registered
from ..http_errors import api_errors
from ..forecast.reference_weather import reference_weights
from ..local_db import local_connection
from . import LOCAL, cutoff_source, market_store
from .city_weights import WeatherWeightGap
from .projections import projection
from ..portfolio.rosters import NoRosterBaseline, resolve
from .profiles import typical_curves, complete_usage, ranked_profiles
from .monitor import _usage_context, _window_start, PROFILE_DAYS

router = APIRouter(prefix="/api/markets/{market}/profiles")


def directory(connection, market, source, cutoff, as_of, portfolio=None):
    adapter = market_profiles(market)
    release, rows = adapter.directory(connection, source, cutoff)
    if registered(market).roster_profiles:
        portfolio = portfolio or adapter.PORTFOLIO
    if not portfolio:
        return release, rows
    try:
        roster = resolve(connection, market, portfolio, as_of, cutoff, persist=False)
    except NoRosterBaseline:
        return release, rows
    profiles = adapter.active_profiles(roster) if registered(market).roster_profiles else {}
    names = {row["user_code"] for row in rows}
    baseline = next(s for s in roster["sources"] if s["batch_id"] == roster["baseline_id"])
    release = {"release_id": roster["baseline_id"], "published_at": baseline["known_at"],
               "entry_count": len(roster["members"]), "portfolio": roster["portfolio"]}
    members = set(roster["members"])
    for code in sorted(members - names):
        rows.append({"user_code": code, "company_name": next(iter(profiles.get(code, {}).get("source_names", [])), code)})
    for row in rows:
        row["listed"] = row["user_code"] in members
        row.update(profiles.get(row["user_code"], {}))
    return release, rows


def _validate_cutoff(cutoff):
    if cutoff > datetime.now(timezone.utc):
        raise ValueError("资料截止时刻尚未到达")


def _profile_source(conn, market, cutoff, revision):
    source = cutoff_source(market, conn, cutoff)
    if revision is not None and revision != source["revision"]:
        source, _, _ = market_store(market).monitor_source(conn, revision)
        if not source["available_at"] or datetime.fromisoformat(source["available_at"]) > cutoff:
            raise ValueError("所选结算修订在资料截止时尚不可用")
    return source


@router.get("")
def profile_list(market: Market, cutoff: AwareDatetime | None = None, roster_date: date | None = None,
                 actuals_at: AwareDatetime | None = None,
                 order: Literal["day_mwh", "mean_mwh"] | None = None, end_date: date | None = None,
                 revision: Annotated[int | None, Query(ge=1, le=2147483647)] = None, portfolio: str | None = None):
    cutoff = cutoff or datetime.now(timezone.utc)
    with api_errors(invalid=ValueError):
        _validate_cutoff(cutoff)
        store = market_store(market)
        with store._read(local_connection()) as conn:
            source = _profile_source(conn, market, cutoff, revision)
            release, rows = directory(conn, market, source, cutoff, roster_date or cutoff.astimezone(LOCAL).date(), portfolio)
            ranking = {}
            if order:
                rev = source["revision"]
                context, _, _, read_days, batches = _usage_context(store, conn, market, end_date, rev, actuals_at)
                end = context["date"]
                first = end if order == "day_mwh" else _window_start(end, PROFILE_DAYS)
                usage = projection(conn, ("profile_usage", market, first, end, rev, batches),
                                   lambda: complete_usage(read_days(conn, end, rev, start_date=first)))
                rows = ranked_profiles(rows, usage)
                ranking = {"window_end": end, "order": order}
            return {"market": market, "cutoff": cutoff, "revision": source["revision"], "release": release,
                    "unit": source["unit"], "unit_status": source.get("unit_status"), "users": rows, **ranking}


@router.get("/weights")
def profile_weights(market: Market, cutoff: AwareDatetime | None = None, roster_date: date | None = None,
                    portfolio: str | None = None):
    cutoff = cutoff or datetime.now(timezone.utc)
    try:
        _validate_cutoff(cutoff)
        with market_store(market)._read(local_connection()) as conn:
            weather_weights = market_weather_weights(market)
            if weather_weights.USES_PROFILE_RELEASES and roster_date is not None:
                result = reference_weights(conn, market, portfolio or weather_weights.RETAIL_PORTFOLIO, "roster",
                                           roster_date, cutoff, "roster_city_actuals")
                return {"weights": result["weights"], "gap": result["weight_gap"]}
            source = cutoff_source(market, conn, cutoff)
            if registered(market).roster_profiles:
                profile_roster = market_profiles(market)
                weights = profile_roster.roster_weights(conn, portfolio or profile_roster.PORTFOLIO,
                                                        roster_date or cutoff.astimezone(LOCAL).date(), cutoff, source)
            else:
                weights = weather_weights.profile_sample_weights(conn, cutoff, cutoff.astimezone(LOCAL).date(), source)
            return {"weights": weights, "gap": None}
    except WeatherWeightGap as error:
        return {"weights": error.evidence, "gap": str(error)}
    except ValueError as error:
        raise HTTPException(422, detail=str(error)) from error


@router.get("/curves")
def profile_curves(market: Market, user_code: Annotated[str, Query(min_length=1)],
                   actuals_at: AwareDatetime | None = None,
                   cutoff: AwareDatetime | None = None, window_days: Annotated[int | None, Query(ge=1, le=3660)] = None,
                   revision: Annotated[int | None, Query(ge=1, le=2147483647)] = None, end_date: date | None = None):
    cutoff = cutoff or datetime.now(timezone.utc)
    store = market_store(market)
    with api_errors(invalid=ValueError):
        _validate_cutoff(cutoff)
        with store._read(local_connection()) as conn:
            source = _profile_source(conn, market, cutoff, revision)
            context, _, _, read_days, _ = _usage_context(store, conn, market, end_date, source["revision"], actuals_at)
            upper = date.fromisoformat(str(source["date_to"]))
            if context.get("actuals_at") and context["latest_received_date"]:
                upper = max(upper, context["latest_received_date"])
            end = min(upper, cutoff.astimezone(LOCAL).date() - timedelta(days=1), end_date or date.max)
            start = date.fromisoformat(str(source["date_from"]))
            start = min(start, end)
            if window_days:
                start = end - timedelta(days=min(window_days - 1, (end - start).days))
            rows = read_days(conn, end, source["revision"], user_codes=[user_code], start_date=start)
            return {"user_code": user_code, "revision": source["revision"], "start": start, "end": end,
                    **typical_curves(rows, cutoff)}
