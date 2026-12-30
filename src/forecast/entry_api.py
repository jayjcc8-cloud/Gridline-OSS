"""Local HTTP adapter for forecast entrypoints."""

from datetime import date
from typing import Literal
from fastapi import APIRouter, HTTPException
import psycopg
from ..markets.registry import Market, require_enabled
from ..http_errors import api_errors
from ..markets.day_types import display_snapshot
from ..local_db import local_connection
from ..markets import market_store
from ..portfolio import rosters
from . import candidates, decisions, review
from .entrypoints import RosterForecastRequest

router = APIRouter(prefix="/api")


@router.post("/forecasts", summary="按交付日有效代理名单生成日前预测")
def generate_forecast(request: RosterForecastRequest):
    with api_errors(conflict=candidates.ForecastInputsChanged, invalid=ValueError):
        return candidates.generate(local_connection(), **request.model_dump())


@router.get("/forecasts")
def list_forecasts(market: Market, portfolio: str | None = None,
                   delivery_date: date | None = None, view: Literal["list", "catalog", "review_catalog", "archive"] = "list"):
    """按市场、组合和交付日读取候选。档案附采用记录，日报目录附结算修订。"""
    dsn = local_connection()
    # A confirmation can refer to a newly generated candidate. Read the receipts first
    # so that the following immutable candidate list contains every referenced version.
    adoptions = decisions.list_adoptions(dsn, market, portfolio, delivery_date) if view == "archive" else None
    versions = candidates.list_candidates(dsn, market, portfolio, delivery_date)
    if adoptions is not None:
        return {"candidates": versions, "adoptions": adoptions}
    if view == "list":
        return versions
    revisions = market_store(market).get_catalog(dsn)["revisions"]
    result = {"market": market, "candidates": versions, "settlement_revisions": revisions,
              "default_candidate_id": versions[0]["candidate_id"] if versions else None}
    if view == "review_catalog":
        revision = next((r["revision"] for r in revisions if r["available_for_reports"]), None)
        result["default_review_candidate_id"] = review.default_review_candidate(
            dsn, versions, revision, market=market, actual_scope="portfolio" if portfolio else "file")
    return result


@router.get("/forecasts/{candidate_id}")
def get_forecast(candidate_id: str):
    try:
        return display_snapshot(candidates.read(local_connection(), candidate_id))
    except (ValueError, LookupError) as error:
        raise HTTPException(status_code=404, detail="未找到指定的候选版本") from error


@router.get("/rosters/{roster_version}")
def get_roster(roster_version: str):
    try:
        with psycopg.connect(local_connection()) as conn:
            roster = rosters.read_version(conn, roster_version)
            require_enabled(roster["market"])
            return roster
    except (ValueError, LookupError) as error:
        raise HTTPException(status_code=404, detail="未找到指定的名单版本") from error
