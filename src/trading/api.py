"""Query and register versioned net positions."""

from datetime import date

from fastapi import APIRouter

from .. import local_db
from ..http_errors import api_errors
from ..markets.registry import Market
from ..portfolio.scope import Portfolio
from . import positions

router = APIRouter(prefix="/api/operations")


@router.get("/positions")
def plan(market: Market, portfolio: Portfolio, day: date, latest_only: bool = False, include_schedule: bool = False):
    with api_errors(invalid=ValueError):
        return positions.plan(local_db.local_connection(), market, portfolio, day, latest_only=latest_only,
                              include_schedule=include_schedule)


@router.post("/positions")
def register(command: positions.Position):
    with api_errors(invalid=ValueError, conflict=positions.Changed):
        return positions.save(local_db.local_connection(), **command.model_dump())
