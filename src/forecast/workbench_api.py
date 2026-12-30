"""Forecast decisions made by the trader: the UI and exports read persisted versions."""

from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

from ..http_errors import api_errors
from ..local_db import local_connection
from ..markets.day_types import display_snapshot
from . import candidates, decisions, recent_load

router = APIRouter(prefix="/api")


class ChangeItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["estimate", "user_target", "group_delta"]
    hour: int = Field(strict=True, ge=0)
    user_code: str | None = None
    value: str
    adjustment_key: str | None = None


class DecisionCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(min_length=1)
    expected_revision: int = Field(strict=True, ge=0)
    actor: str = Field(min_length=1)


class EditCommand(DecisionCommand):
    reason: str = Field(min_length=1)
    source: str = Field(min_length=1)
    items: list[ChangeItem] = Field(min_length=1)


class ShutdownCommand(DecisionCommand):
    user_codes: list[str] = Field(min_length=1)
    stopped: bool


class ConfirmCommand(DecisionCommand):
    expected_current: str | None


def _draft_response(state):
    return display_snapshot({**state, "trial_reasons": decisions.trial_reasons(state),
                             "confirmation_issues": decisions.confirmation_issues(state, datetime.now(UTC))})


@router.get("/workbench/{candidate_id}")
def draft(candidate_id: str, view: Literal["draft", "workflow"] = "draft"):
    with api_errors(missing=ValueError):
        return _draft_response(decisions.draft(local_connection(), candidate_id, workflow=view == "workflow"))


@router.post("/workbench/{candidate_id}/edits")
def edit(candidate_id: str, request: EditCommand):
    with api_errors(conflict=decisions.Conflict, invalid=ValueError):
        return _draft_response(decisions.edit(local_connection(), candidate_id, **request.model_dump(exclude_none=True)))


@router.post("/workbench/{candidate_id}/shutdowns")
def shutdown(candidate_id: str, request: ShutdownCommand):
    with api_errors(conflict=decisions.Conflict, invalid=ValueError):
        return _draft_response(decisions.set_shutdown(local_connection(), candidate_id, **request.model_dump()))


@router.get("/workbench/{candidate_id}/recent-load")
def recent_users(candidate_id: str):
    dsn = local_connection()
    with api_errors(missing=candidates.VersionNotFound):
        candidate = candidates.read(dsn, candidate_id)
    return recent_load.assess(dsn, candidate, candidate["users"])


@router.get("/workbench/{candidate_id}/user-history")
def user_history(candidate_id: str, user_code: str, days: int = 15):
    """One user's hourly settlements for the days before this candidate's cutoff."""
    with api_errors(missing=(candidates.VersionNotFound, LookupError), invalid=ValueError):
        dsn = local_connection()
        candidate = candidates.read(dsn, candidate_id)
        return recent_load.history(dsn, candidate, user_code, days=days)


@router.post("/workbench/{candidate_id}/confirm")
def confirm(candidate_id: str, request: ConfirmCommand):
    with api_errors(conflict=decisions.Conflict, invalid=ValueError):
        return display_snapshot(decisions.confirm(local_connection(), candidate_id, require_before_delivery=True,
                                                  **request.model_dump()))


@router.get("/workbench/{candidate_id}/history")
def history(candidate_id: str):
    with api_errors(missing=ValueError):
        return decisions.history(local_connection(), candidate_id)


@router.get("/adoptions/{adoption_id}")
def adoption(adoption_id: str):
    with api_errors(missing=ValueError):
        return display_snapshot(decisions.read_adoption(local_connection(), adoption_id))
