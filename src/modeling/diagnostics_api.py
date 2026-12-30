"""Read-only comparisons. Diagnostic switches never become candidate parameters."""

from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Query
from pydantic import AwareDatetime

from .. import local_db
from ..http_errors import api_errors
from ..http_responses import table_response
from ..markets import read_snapshot
from ..markets.registry import Market
from ..markets.files_api import Revision
from ..portfolio.scope import Portfolio
from . import diagnostics

router = APIRouter(prefix="/api/operations")


@router.get("/similar-days")
def recommend_days(market: Market, portfolio: Portfolio, day: date, cutoff: AwareDatetime,
                   personalized: bool = False, marginal: bool = False, collective: bool = False,
                   stability: bool = False, robust: bool = False, representative: bool = False,
                   local_distortion: bool = False, bias_direction: bool = False,
                   synthetic_reference: bool = False, reference_correction: bool = False,
                   correction_need: bool = False, graded_correction: bool = False,
                   correction_revision: bool = False, response_check: bool = False, weather_errors: bool = False,
                   profile_ranking: bool = False, classified_ranking: bool = False, offset_check: bool = False,
                   amplitude: bool = False, period_risk: bool = False, downside: bool = False,
                   extrapolate: bool = False, remainder: bool = False, spillover: bool = False,
                   confidence: bool = False, common_bias: bool = False, redistribute: bool = False,
                   multifactor: bool = False):
    with api_errors(invalid=ValueError):
        data = diagnostics.recommend_days(**locals())
    response = table_response(data)
    if "detail" in data:
        response.status_code = 422
    return response


@router.get("/load-patterns")
def load_patterns(market: Market, portfolio: Portfolio, day: date, cutoff: AwareDatetime, processed: bool = False):
    with api_errors(invalid=ValueError):
        data = diagnostics.load_patterns(market, portfolio, day, cutoff, processed=processed)
    return table_response(data)


@router.get("/benchmarks")
def backtest(
    market: Market,
    portfolio: Portfolio,
    day: date,
    revision: Revision,
    days: Annotated[int, Query(ge=1, le=14)] = 7,
    comparison: Literal["weekday", "manual", "rolling"] = "weekday",
    processed: bool = False,
):
    from . import benchmarks, selection_replay

    with (
        api_errors(invalid=ValueError),
        read_snapshot(local_db.local_connection(), market) as conn,
    ):
        if comparison != "weekday":
            return table_response(selection_replay.evaluate(conn, market, portfolio, day, days, revision,
                                                            mode=comparison, processed=processed))
        if processed:
            raise ValueError("请选择逐户选日回放以比较预处理效果")
        return benchmarks.evaluate(conn, market, portfolio, day, days, revision)
