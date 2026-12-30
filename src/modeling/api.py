"""Build, inspect and export frozen day-ahead modeling datasets."""

import csv
from datetime import date, datetime, time, timedelta
from io import StringIO
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict

from ..markets.registry import ENABLED_MARKETS, Market
from ..http_errors import api_errors
from ..http_responses import table_response
from ..local_db import local_connection
from .settlement_clock import received_source
from ..markets import LOCAL, market_store
from . import datasets

router = APIRouter(prefix="/api/model-datasets")


class DatasetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    market: Market = ENABLED_MARKETS[0]
    scope: Literal["observed", "roster"]
    portfolio: str | None = None
    start_date: date
    end_date: date
    backtest_start: date
    label_cutoff: AwareDatetime


def _filters(delivery_date: date | None = None, user_code: str | None = None,
             hour: Annotated[int | None, Query(ge=0, le=23)] = None,
             split: Literal["train", "backtest"] | None = None):
    return dict(delivery_date=delivery_date, user_code=user_code, hour=hour, split=split)


@router.get("/defaults")
def defaults(market: Market = ENABLED_MARKETS[0]):
    now = datetime.now(LOCAL)
    with api_errors(invalid=ValueError):
        module = market_store(market)
        with module._read(local_connection()) as conn:
            source = received_source(market, conn, now)
            _, latest, _ = module.monitor_source(conn, source["revision"])
            if latest is None:
                raise ValueError("还没有可用于回测的实绩")
            end = min(latest, now.date() - timedelta(days=1))
            start = end - timedelta(days=7)
            while start < end:
                try:
                    received_source(market, conn, datasets.day_ahead_origin(start))
                    break
                except ValueError:
                    start += timedelta(days=1)
            if start >= end:
                raise ValueError("当前实绩和历史入库记录尚不足以同时划分训练日与回测日")

    # A stable default lets equivalent requests reuse the same frozen dataset.
    available = [datetime.fromisoformat(source["available_at"])]
    if source.get("semantics_available_at"):
        available.append(datetime.fromisoformat(source["semantics_available_at"]))
    known = max(*available, datetime.combine(end + timedelta(days=1), time.min, LOCAL))
    rounded = known.replace(second=0, microsecond=0)
    if rounded < known:
        rounded += timedelta(minutes=1)
    return dict(start_date=start, end_date=end, backtest_start=end,
                label_cutoff=min(rounded, now).astimezone(LOCAL))


@router.get("")
def versions(market: Market = ENABLED_MARKETS[0]):
    return datasets.list_datasets(local_connection(), market=market)


@router.post("")
def build(request: DatasetRequest):
    with api_errors(invalid=ValueError):
        return datasets.generate(local_connection(), **request.model_dump())


@router.get("/{dataset_id}")
def manifest(dataset_id: str):
    with api_errors(missing=LookupError):
        return datasets.read_dataset(local_connection(), dataset_id)


@router.get("/{dataset_id}/rows")
def rows(dataset_id: str, filters: Annotated[dict, Depends(_filters)],
         limit: Annotated[int, Query(ge=1, le=1000)] = 50, cursor: str | None = None):
    with api_errors(missing=LookupError, invalid=ValueError):
        page = datasets.rows_page(local_connection(), dataset_id, **filters, limit=limit, cursor=cursor)
    return table_response(page)


ROW_COLUMNS = ("date", "user_code", "hour", "weekday", "split", "lag7_mwh", "mean4_mwh",
               "reference_count", "label_mwh", "label_status", "scope_issue")
SOURCE_COLUMNS = ("feature_cutoff", "feature_revision", "label_cutoff", "label_revision", "roster_version")


@router.get("/{dataset_id}/export.csv")
def export_csv(dataset_id: str, filters: Annotated[dict, Depends(_filters)]):
    dsn = local_connection()
    with api_errors(missing=LookupError, invalid=ValueError):
        saved = datasets.read_dataset(dsn, dataset_id)
        page = datasets.rows_page(dsn, dataset_id, **filters, limit=1000)

    def chunks():
        days = {day["date"]: day for day in saved["days"]}
        buf = StringIO()
        writer = csv.writer(buf)
        writer.writerow(("dataset_id", *ROW_COLUMNS, *SOURCE_COLUMNS))
        current = page
        while True:
            for row in current["rows"]:
                day = days[row["date"]]
                writer.writerow((dataset_id, *(row[key] for key in ROW_COLUMNS),
                                 day["feature_cutoff"], day["feature_source"]["revision"],
                                 day["label_cutoff"], day["label_source"]["revision"], day["roster_version"]))
            yield buf.getvalue()
            if not current["next_cursor"]:
                break
            buf.seek(0)
            buf.truncate()
            current = datasets.rows_page(dsn, dataset_id, **filters, limit=1000, cursor=current["next_cursor"])

    return StreamingResponse(chunks(), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": f'attachment; filename="{saved["dataset_id"]}.csv"'})
