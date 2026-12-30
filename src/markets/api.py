"""Market directory, settlement queries and retained sources."""

from datetime import date as Date
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query

from ..http_errors import api_errors
from ..local_db import local_connection
from . import SettlementRevisionNotFound, market_store
from .registry import ENABLED_MARKETS, Market, market_directory, source_store
from .files_api import download, Fingerprint, RangeDirectory, Revision

router = APIRouter()


@router.get("/api/markets/{market}/user-names")
def user_names(market: Market, revision: Revision):
    with api_errors(missing=ValueError):
        return market_store(market).get_user_names(local_connection(), revision)


@router.get("/api/markets")
def markets():
    return market_directory()


@router.get("/api/catalog")
def catalog(market: Market = ENABLED_MARKETS[0]):
    with api_errors(invalid=ValueError):
        return market_store(market).get_catalog(local_connection())


@router.get("/api/day")
def day(date: Date, revision: Revision, market: Market = ENABLED_MARKETS[0]):
    try:
        return market_store(market).get_day(local_connection(), date, revision)
    except SettlementRevisionNotFound as error:
        raise HTTPException(status_code=404, detail="查询的资料修订不存在") from error


@router.get("/api/interval")
def interval(date: Date, revision: Revision, hour: Annotated[int, Query(ge=0, le=23)],
             market: Market = ENABLED_MARKETS[0],
             user_code: Annotated[str | None, Query(min_length=1, max_length=256)] = None):
    try:
        return market_store(market).get_interval(local_connection(), date, revision, hour, user_code=user_code)
    except SettlementRevisionNotFound as error:
        raise HTTPException(status_code=404, detail="查询的资料修订不存在") from error
    except ValueError as error:
        raise HTTPException(422, detail=str(error)) from error


@router.get("/api/source/{sha256}")
def retained_source(sha256: Fingerprint, directory: RangeDirectory, market: Market = ENABLED_MARKETS[0]):
    with api_errors(missing=FileNotFoundError, invalid=ValueError):
        workbook = source_store(market).retained_workbook(sha256)
    return download(workbook, sha256, directory)
