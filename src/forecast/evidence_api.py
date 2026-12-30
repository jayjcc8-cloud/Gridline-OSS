"""Local HTTP adapter for forecast evidence."""

from datetime import date
from typing import Annotated
from fastapi import APIRouter, HTTPException, Query
from ..http_errors import api_errors
from ..local_db import local_connection
from ..markets import market_store
from ..markets.registry import registered
from . import candidates
from .evidence import sample_library, calculation

router = APIRouter(prefix="/api/forecasts")


def _read_candidate(dsn, candidate_id):
    with api_errors(missing=ValueError):
        candidate = candidates.read(dsn, candidate_id)
    market_store(candidate["market"])
    allowed = {candidates.SIMILAR_METHOD, candidates.METHOD, "selected_days_mean_v1", candidates.MANUAL_REFERENCE_METHOD}
    if registered(candidate["market"]).province_weather:
        allowed.add(candidates.PROVINCE_WEATHER_METHOD)
    if candidate["method"] not in allowed:
        raise HTTPException(422, detail="该市场或方法尚未接入可复核的样本计算")
    return candidate


@router.get("/{candidate_id}/samples")
def get_samples(candidate_id: str, selected: Annotated[date | None, Query(alias="date")] = None):
    candidate = _read_candidate(local_connection(), candidate_id)
    with api_errors(missing=LookupError, conflict=ValueError):
        return sample_library(candidate, selected.isoformat() if selected else None)


@router.get("/{candidate_id}/calculation")
def get_calculation(candidate_id: str, user_code: str):
    dsn = local_connection()
    candidate = _read_candidate(dsn, candidate_id)
    with api_errors(missing=LookupError, conflict=ValueError):
        return calculation(dsn, candidate, user_code)
