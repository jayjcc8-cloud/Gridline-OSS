"""Inspect samples and submit auditable corrections."""

from datetime import date as Date
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import AwareDatetime, BaseModel, Field

from . import sample_processing
from .http_errors import api_errors
from .http_responses import table_response
from .local_db import local_connection
from .markets.registry import ENABLED_MARKETS, Market
from .markets.files_api import Revision
from .samples import load_sample_page

router = APIRouter()


@router.get("/api/load-samples")
def load_samples(start_date: Date, end_date: Date, cutoff: AwareDatetime, market: Market = ENABLED_MARKETS[0],
                 scope: Literal["observed", "user", "roster"] = "observed", user_code: str | None = None,
                 portfolio: str | None = None, roster_date: Date | None = None,
                 limit: Annotated[int, Query(ge=1, le=1000)] = 100, cursor: str | None = None,
                 expected_version: str | None = None, processed: bool = False, coverage: bool = False,
                 quality: Literal["original", "corrected", "exceptions"] | None = None,
                 roster_version: str | None = None, expected_snapshot: str | None = None):
    with api_errors(invalid=ValueError):
        page = load_sample_page(local_connection(), market=market, scope=scope, start_date=start_date,
                                end_date=end_date, cutoff=cutoff, user_code=user_code, portfolio=portfolio,
                                roster_date=roster_date, limit=limit, cursor=cursor, expected_version=expected_version,
                                processed=processed, coverage=coverage, quality=quality, roster_version=roster_version,
                                expected_snapshot=expected_snapshot)
    return table_response(page)


class SampleChange(BaseModel):
    market: Market
    revision: int = Field(strict=True, ge=1, le=2147483647)
    day: Date
    user_code: str = Field(min_length=1, max_length=256)
    hour: int = Field(strict=True, ge=0, le=23)
    value: str | None = Field(max_length=64)
    actor: str = Field(min_length=1, max_length=120)
    reason: str = Field(min_length=1, max_length=2000)
    expected: UUID | None
    request_id: UUID


@router.get("/api/load-samples/changes")
def sample_cell(market: Market, revision: Revision,
                day: Date, user_code: str, hour: Annotated[int, Query(ge=0, le=23)]):
    with api_errors(missing=ValueError):
        return sample_processing.cell_history(local_connection(), market, revision, day, user_code, hour)


@router.post("/api/load-samples/changes")
def change_sample(command: SampleChange):
    with api_errors(invalid=ValueError, conflict=sample_processing.Changed):
        return sample_processing.save(local_connection(), **command.model_dump())
