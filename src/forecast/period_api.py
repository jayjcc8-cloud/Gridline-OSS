"""HTTP entry points for multi-day, calendar-month and calendar-year load forecasts."""

import calendar
from datetime import date, datetime, timedelta
from typing import Literal

from fastapi import APIRouter
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from ..markets.registry import ENABLED_MARKETS, Market
from ..http_errors import api_errors
from ..local_db import local_connection
from ..markets import LOCAL, cutoff_source, market_store
from ..modeling.settlement_clock import received_source
from . import candidates, periods

router = APIRouter(prefix="/api/period-forecasts")
Horizon = Literal["multi_day", "monthly", "annual"]


class RosterPeriodRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    horizon: Horizon
    start_date: date
    end_date: date
    market: Market = ENABLED_MARKETS[0]
    portfolio: str = Field(min_length=1)
    cutoff: AwareDatetime
    method: str | None = None
    lookback_days: int | None = None
    max_days: int | None = None
    min_days: int | None = None
    scope: Literal["roster"] = "roster"


@router.get("/defaults")
def defaults(horizon: Horizon, market: Market = ENABLED_MARKETS[0]):
    now = datetime.now(LOCAL).replace(microsecond=0)
    today = now.date()
    if horizon == "multi_day":
        first = today + timedelta(days=1)
        last = first + timedelta(days=6)
    elif horizon == "monthly":
        first = (today.replace(day=28) + timedelta(days=4)).replace(day=1)
        last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
    else:
        first = date(today.year+1, 1, 1)
        last = date(first.year, 12, 31)
    with api_errors(invalid=ValueError):
        module = market_store(market)
        with module._read(local_connection()) as conn:
            resolver = received_source if horizon == "multi_day" else cutoff_source
            source = resolver(market, conn, now)
            _, latest, _ = module.monitor_source(conn, source["revision"])
    return {"start_date": first, "end_date": last, "cutoff": now.isoformat(),
            "method": candidates.SIMILAR_METHOD if horizon == "multi_day" else periods.METHOD,
            **({"max_gap_days": periods.MULTI_DAY_MAX_GAP_DAYS} if horizon == "multi_day" else {}),
            "lookback_days": 28, "max_days": 4, "min_days": 2,
            "latest_reading_date": latest, "latest_available_at": source["available_at"]}


@router.get("")
def versions(horizon: Horizon | None = None, market: Market = ENABLED_MARKETS[0],
             portfolio: str | None = None):
    return periods.list_periods(local_connection(), horizon, market=market, portfolio=portfolio)


@router.post("", summary="按各交付日有效代理名单生成期间预测")
def generate(request: RosterPeriodRequest):
    with api_errors(invalid=ValueError):
        return periods.generate(local_connection(), **request.model_dump())


@router.get("/{period_id}")
def version(period_id: str):
    with api_errors(missing=LookupError):
        return periods.read(local_connection(), period_id)


@router.get("/{period_id}/days/{delivery_date}")
def day(period_id: str, delivery_date: date):
    with api_errors(missing=LookupError):
        return periods.day_detail(local_connection(), period_id, delivery_date)


@router.get("/{period_id}/days/{delivery_date}/recent-load")
def recent_users(period_id: str, delivery_date: date):
    with api_errors(missing=LookupError, invalid=ValueError):
        return periods.recent_for_day(local_connection(), period_id, delivery_date)


@router.get("/{period_id}/days/{delivery_date}/calculation")
def day_calculation(period_id: str, delivery_date: date, user_code: str):
    with api_errors(missing=LookupError, invalid=ValueError):
        return periods.day_calculation(local_connection(), period_id, delivery_date, user_code)


@router.post("/{period_id}/days/{delivery_date}/adjustments")
def adjust(period_id: str, delivery_date: date, request: periods.UserAdjustment):
    with api_errors(missing=LookupError, invalid=ValueError):
        return periods.adjust_user(local_connection(), period_id, delivery_date, **request.model_dump())
