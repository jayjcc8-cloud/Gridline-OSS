"""Local HTTP adapter for forecast reference_days."""

from datetime import date
from typing import Annotated, Literal
from ..markets.registry import Market
from fastapi import APIRouter, Body, Query
from pydantic import AwareDatetime
from ..http_errors import api_errors
from ..http_responses import table_response
from ..local_db import local_connection
from . import candidates
from .reference_weather import WeightBasis
from .reference_days import roster_options, roster_preview, available_dates, reference_weather_data, _validate_cutoff

router = APIRouter(prefix="/api/forecasts")


@router.get("/roster-options")
def options(market: Market, delivery_date: date, cutoff: AwareDatetime | None = None, portfolio: str | None = None):
    with api_errors(invalid=ValueError):
        return roster_options(market, delivery_date, cutoff, portfolio)


@router.get("/roster-preview")
def preview_delivery_roster(market: Market, portfolio: Annotated[str, Query(min_length=1)], delivery_date: date,
                            cutoff: AwareDatetime, reference_dates: Annotated[list[date] | None, Query()] = None,
                            view: Literal["roster", "comparison"] = "roster"):
    with api_errors(invalid=ValueError):
        return roster_preview(local_connection(), market=market, portfolio=portfolio, delivery_date=delivery_date,
                              cutoff=cutoff, reference_dates=reference_dates or [], comparison=view == "comparison")


@router.get("/reference-days")
def reference_days(market: Market, portfolio: Annotated[str, Query(min_length=1)], scope: Literal["roster"],
                   delivery_date: date, cutoff: AwareDatetime,
                   year_month: Annotated[str | None, Query(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")] = None,
                   roster_version: Annotated[str | None, Query(min_length=1, max_length=120)] = None):
    with api_errors(invalid=ValueError):
        return available_dates(local_connection(), market=market, portfolio=portfolio, scope=scope,
                               delivery_date=delivery_date, cutoff=cutoff, year_month=year_month,
                               roster_version=roster_version)


@router.get("/sample-fallbacks")
def sample_fallbacks(market: Market, portfolio: Annotated[str, Query(min_length=1)], scope: Literal["roster"],
                     delivery_date: date, cutoff: AwareDatetime,
                     reference_dates: Annotated[list[date], Query(min_length=1)],
                     lookback_days: Annotated[int | None, Query(ge=1)] = None,
                     roster_version: str | None = None):
    with api_errors(invalid=ValueError):
        _validate_cutoff(market, delivery_date, cutoff)
        options = candidates.sample_fallback_options(
            local_connection(), market=market, portfolio=portfolio, scope=scope,
            delivery_date=delivery_date, cutoff=cutoff, reference_dates=reference_dates,
            lookback_days=lookback_days, roster_version=roster_version,
        )
    return table_response(options)


@router.get("/reference-weather")
def reference_weather(market: Market, portfolio: Annotated[str, Query(min_length=1)], scope: Literal["roster"],
                      delivery_date: date, cutoff: AwareDatetime,
                      reference_dates: Annotated[list[date] | None, Query()] = None,
                      weight_basis: WeightBasis | None = None,
                      weight_from_candidate: str | None = None):
    with api_errors(invalid=ValueError):
        return reference_weather_data(
            local_connection(), market=market, portfolio=portfolio, scope=scope, delivery_date=delivery_date,
            cutoff=cutoff, reference_dates=reference_dates or [], weight_basis=weight_basis, weight_from_candidate=weight_from_candidate,
        )


@router.post("/reference-weather")
def preview_shutdown_weather(market: Market, portfolio: Annotated[str, Query(min_length=1)], scope: Literal["roster"],
                             delivery_date: date, cutoff: AwareDatetime, shutdown_users: Annotated[list[str], Body()],
                             reference_dates: Annotated[list[date] | None, Query()] = None,
                             weight_basis: WeightBasis | None = None, weight_from_candidate: str | None = None):
    with api_errors(invalid=ValueError):
        return reference_weather_data(
            local_connection(), market=market, portfolio=portfolio, scope=scope, delivery_date=delivery_date,
            cutoff=cutoff, reference_dates=reference_dates or [], weight_basis=weight_basis,
            weight_from_candidate=weight_from_candidate, shutdown_users=shutdown_users,
        )
