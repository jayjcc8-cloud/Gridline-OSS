"""Board HTTP queries. Keep the historical /day views on one public URL."""

from datetime import date as Date, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import Field

from ..http_errors import api_errors
from ..http_responses import table_response
from ..local_db import ROOT, local_connection
from .inspection import Query as InspectionQuery, inspect
from ..runtime import data_sync_lock
from ..update_data import sync_settlements
from . import LOCAL, market_weather_weights, weather_monitor
from .monitor import comparison_window, get_user, profile_windows
from .registry import ENABLED_MARKETS, Market, load_market, weather_directory

router = APIRouter(prefix="/api/monitor")


def _weather_location(market, city):
    names = market_weather_weights(market).CITY_NAMES
    city = city or next(iter(names))
    if city not in names:
        raise ValueError("该地点不属于所选市场")
    directory = weather_directory(market)
    return directory, city, names


def city_weather(market, day=None, city=None, *, mode="history", run=None, metric=None, calendar_source="observation"):
    directory, city, names = _weather_location(market, city)
    return {"market": market, "city": city, "city_name": names[city],
            "cities": [{"id": key, "name": name} for key, name in names.items()],
            **weather_monitor.browse(directory, city, mode, day, run, datetime.now(LOCAL), metric=metric, calendar_source=calendar_source)}


@router.post("/load")
def import_archive(market: Market):
    """Use the CLI's importer on this market only. Never accept a path from the browser."""
    folder = ROOT / "private-data" / market
    try:
        with data_sync_lock(ROOT):
            if not folder.is_dir():
                raise FileNotFoundError
            if folder.resolve() != folder:
                raise ValueError
            result = load_market(market, folder, local_connection())
    except FileNotFoundError as error:
        raise HTTPException(404, detail="未找到完整的本机结算档案，请核对目录、清单与原件。") from error
    except (ValueError, KeyError, TypeError, OSError, RuntimeError) as error:
        raise HTTPException(409, detail="导入未完成，请核对档案格式、来源及与已有修订的一致性。") from error
    return {"market": market, "revisions": result["revisions"]}


@router.post("/refresh")
def refresh_board(market: Market):
    try:
        with data_sync_lock(ROOT):
            sync_settlements(market)
    except (ValueError, OSError, RuntimeError) as error:
        raise HTTPException(409, detail="同步未完成，请检查结算目录、文件格式及是否正在导入。") from error
    return {"market": market, "status": "ok"}


class DayQuery(InspectionQuery):
    """Original URL contract. Each view consumes only its own filters."""

    view: Literal["detail", "overview", "hour", "weather", "weather_extremes", "curves", "meters", "history"] = "detail"
    city: str | None = None
    weather_mode: Literal["history", "forecast"] = "history"
    run: str | None = None
    weather_field: str | None = None
    weather_source: Literal["observation", "forecast"] = "observation"
    start: Date | None = None
    end: Date | None = None
    user_codes: list[str] | None = Field(default=None, max_length=8)


def _weather(query):
    if query.view == "weather":
        if query.weather_field is not None and query.weather_field not in {key for key, _, _ in weather_monitor.MONITOR_FIELDS}:
            raise HTTPException(422, detail="未知的气象指标")
        return city_weather(query.market, query.date, query.city, mode=query.weather_mode, run=query.run,
                            metric=query.weather_field, calendar_source=query.weather_source)
    if query.start is None or query.end is None or query.end < query.start:
        raise HTTPException(422, detail="请提供起止日期，且结束日不早于开始日")
    directory, city, names = _weather_location(query.market, query.city)
    extremes = weather_monitor.extremes(directory, city, query.weather_mode, query.run, query.weather_source,
                                         query.start, query.end, datetime.now(LOCAL))
    return {"market": query.market, "city": city, "city_name": names[city], "weather_mode": query.weather_mode,
            "source": "forecast" if query.weather_mode == "forecast" else query.weather_source, **extremes}


@router.get("/day")
def monitor_day(query: Annotated[DayQuery, Query()]):
    market, day, revision = query.market, query.date, query.revision
    with api_errors(missing=ValueError):
        if query.view in ("weather", "weather_extremes"):
            return _weather(query)
        if query.view == "history":
            if day is None or revision is None:
                raise HTTPException(422, detail="历史对照须指定结算日期和修订")
            return comparison_window(local_connection(), market, day, revision, actuals_at=query.actuals_at)
        if query.view == "curves":
            if not query.user_codes or not all(query.user_codes):
                raise HTTPException(422, detail="请提供要浏览的用户编号")
            return profile_windows(local_connection(), market, day, revision, query.user_codes, actuals_at=query.actuals_at)
        data = inspect(query)
        return table_response(data) if query.view == "detail" else data


@router.get("/user")
def monitor_user(user_code: Annotated[str, Query(min_length=1)],
                 selected_date: Annotated[Date | None, Query(alias="date")] = None,
                 revision: Annotated[int | None, Query(ge=1, le=2147483647)] = None, market: Market = ENABLED_MARKETS[0],
                 profile: bool = False, actuals_at: datetime | None = None):
    with api_errors(missing=ValueError):
        return get_user(local_connection(), user_code, selected_date, revision, market=market, profile=profile, actuals_at=actuals_at)
