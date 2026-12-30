"""Inspect settlement quality and portfolio actuals in a read-only snapshot."""

from datetime import date, datetime
from typing import Annotated

from fastapi import APIRouter, Query

from .. import local_db
from ..http_errors import api_errors
from ..portfolio.scope import Portfolio
from . import LOCAL, quality, read_snapshot
from .registry import Market
from .files_api import Revision

router = APIRouter(prefix="/api/operations")


@router.get("/quality")
def inspect_quality(
    market: Market,
    portfolio: Portfolio,
    day: date,
    revision: Revision,
    days: Annotated[int, Query(ge=1, le=31)] = 1,
    focus: date | None = None,
):
    with (
        api_errors(invalid=ValueError),
        read_snapshot(local_db.local_connection(), market) as conn,
    ):
        return quality.assess(
            conn,
            market,
            portfolio,
            day,
            revision,
            datetime.now(LOCAL),
            days=days,
            focus=focus,
        )


@router.get("/actuals")
def actuals(
    market: Market,
    portfolio: Portfolio,
    day: date,
    revision: Revision,
    days: Annotated[int, Query(ge=1, le=366)] = 30,
):
    with (
        api_errors(invalid=ValueError),
        read_snapshot(local_db.local_connection(), market) as conn,
    ):
        return quality.portfolio_actuals(
            conn,
            market,
            portfolio,
            day,
            revision,
            datetime.now(LOCAL),
            days=days,
        )
