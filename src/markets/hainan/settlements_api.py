"""Read only the original sheets retained by this market."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Query

from ...http_errors import api_errors
from ..files_api import Fingerprint
from . import settlements

router = APIRouter(prefix="/api/markets/hainan/settlements")


@router.get("")
def catalog(date: date | None = None, revision: Annotated[int | None, Query(ge=1, le=2147483647)] = None):
    with api_errors(missing=FileNotFoundError, invalid=ValueError):
        return settlements.catalog(date, revision)


@router.get("/{fingerprint}/readings")
def readings(fingerprint: Fingerprint, date: date, q: Annotated[str, Query(max_length=256)] = "",
             offset: Annotated[int, Query(ge=0)] = 0, limit: Annotated[int, Query(ge=1, le=100)] = 10,
             user_code: Annotated[str | None, Query(min_length=1, max_length=256)] = None,
             source_row: Annotated[int | None, Query(ge=2)] = None):
    with api_errors(missing=FileNotFoundError, invalid=ValueError):
        return settlements.readings(fingerprint, date, q, offset, limit, user_code, source_row)
