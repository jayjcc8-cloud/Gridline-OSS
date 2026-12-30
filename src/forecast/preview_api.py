"""Read-only previews and adoption performance for a portfolio."""

from datetime import date, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Query
from pydantic import AwareDatetime

from .. import local_db
from ..http_errors import api_errors
from ..markets import read_snapshot
from ..markets.registry import Market
from ..markets.files_api import Revision
from ..portfolio.scope import Portfolio
from . import candidates, review

router = APIRouter(prefix="/api/operations")


@router.get("/similar-preview")
def preview_similar(market: Market, portfolio: Portfolio, delivery_date: date, cutoff: AwareDatetime):
    with api_errors(invalid=ValueError), read_snapshot(local_db.local_connection(), market) as conn:
        return candidates.preview_similar(conn, market, portfolio, delivery_date, cutoff)


@router.get("/weekday-preview")
def preview_weekday(
    market: Market,
    portfolio: Portfolio,
    delivery_date: date,
    cutoff: AwareDatetime,
    max_days: int,
):
    with (
        api_errors(invalid=ValueError),
        read_snapshot(local_db.local_connection(), market) as conn,
    ):
        return candidates.preview_weekday(conn, market, portfolio, delivery_date, cutoff, max_days)


@router.get("/performance")
def performance(
    market: Market,
    portfolio: Portfolio,
    day: date,
    revision: Revision,
    mode: Literal["trial", "official"],
    days: Annotated[int, Query(ge=1, le=31)] = 30,
):
    with (
        api_errors(invalid=ValueError),
        read_snapshot(local_db.local_connection(), market) as conn,
    ):
        start = day - timedelta(days=min(days - 1, (day - date.min).days))
        return review.performance(conn, market, portfolio, start, day, mode, revision)
