"""Read the team data platform snapshot and refresh it from the local workbench."""

from fastapi import APIRouter, HTTPException

from ..local_db import local_connection
from ..markets.registry import Market, registered
from ..runtime import ROOT, data_sync_lock
from ..update_data import sync_upstream
from .store import snapshot

router = APIRouter()


@router.get("/api/upstream")
def upstream_data(market: Market):
    if not registered(market).upstream:
        raise HTTPException(422, detail="该市场未接入团队数据平台")
    return {"market": market, **snapshot(local_connection())}


@router.post("/api/upstream/refresh")
def refresh_upstream(market: Market):
    if not registered(market).upstream:
        raise HTTPException(422, detail="该市场未接入团队数据平台")
    summary = None
    sync_error = None
    try:
        with data_sync_lock(ROOT):
            summary = sync_upstream()
    except (RuntimeError, OSError, ValueError):
        sync_error = "请核对本机授权、网络与同步记录。保留上次成功接收的资料。"
    return {
        "market": market,
        **snapshot(local_connection()),
        "sync_summary": summary,
        "sync_error": sync_error,
    }
