"""Manage dated portfolio rosters and their confirmation tokens."""

from datetime import date, datetime

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

from .. import local_db
from ..http_errors import api_errors
from ..markets import LOCAL, read_snapshot
from ..markets.registry import Market
from . import management
from .scope import Portfolio

router = APIRouter(prefix="/api/operations")


class Packet(BaseModel):
    model_config = ConfigDict(extra="forbid")
    market: Market
    portfolio: Portfolio
    target: date
    packet: str = Field(min_length=1, max_length=5_000_000)


class ApprovedPacket(Packet):
    token: str = Field(pattern="^[0-9a-f]{64}$")


@router.get("/rosters")
def roster(market: Market, portfolio: Portfolio, day: date, target: date):
    with (
        api_errors(invalid=ValueError),
        read_snapshot(local_db.local_connection(), market) as conn,
    ):
        return management.overview(conn, market, portfolio, day, target, datetime.now(LOCAL))


@router.post("/rosters/preview")
def preview(command: Packet):
    with api_errors(invalid=ValueError, conflict=management.PreviewChanged):
        return management.import_packet(local_db.local_connection(), **command.model_dump())


@router.post("/rosters/confirm")
def confirm(command: ApprovedPacket):
    with api_errors(invalid=ValueError, conflict=management.PreviewChanged):
        return management.import_packet(
            local_db.local_connection(),
            **command.model_dump(exclude={"token"}),
            expected=command.token,
        )
