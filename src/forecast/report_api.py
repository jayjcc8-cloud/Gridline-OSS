"""Forecast and settlement review daily reports for traders and downstream callers."""

from datetime import date
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Query, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..http_errors import api_errors
from ..http_responses import table_response
from ..local_db import local_connection
from ..markets import SettlementRevisionNotFound, market_store
from ..markets.registry import Market, registered
from . import algorithm_reports, candidates, daily_reports, decisions, report_csv, report_notes, board_reports


router = APIRouter(prefix="/api/reports", tags=["日报"])
_CSV_RESPONSE = {200: {"content": {"text/csv": {"schema": {"type": "string"}}}}}
Identifier = Annotated[str, Field(min_length=1)]


class ReportQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    adoption_id: Identifier | None = None
    candidate_id: Identifier | None = None
    algorithm_id: Identifier | None = None
    market: Market | None = None
    portfolio: Identifier | None = None
    delivery_date: date | None = None
    mode: Literal["official", "trial"] | None = None
    format: Literal["json", "csv"] = "json"
    weather_basis: Literal["published_city_consumption"] | None = None

    @model_validator(mode="after")
    def validate_selection(self):
        ids = [self.adoption_id, self.candidate_id, self.algorithm_id]
        business_key = (self.market, self.portfolio, self.delivery_date)
        if any(ids):
            if sum(map(bool, ids)) != 1 or any(business_key) or self.mode:
                raise ValueError("请单独用一个版本号查询，或按市场、组合和交付日查询")
        elif not all(business_key):
            raise ValueError("按日期查询请同时提供 market、portfolio 和 delivery_date")
        return self

    def selected_adoption(self, dsn):
        if self.adoption_id:
            return self.adoption_id
        if self.mode:
            return decisions.current_adoption(dsn, self.market, self.portfolio, self.delivery_date, self.mode)
        try:
            return decisions.current_adoption(dsn, self.market, self.portfolio, self.delivery_date, "official")
        except candidates.VersionNotFound:
            # Hainan is trial-only until its unit, interval, time zone and roster are
            # confirmed. A business-day report must still read the current trial curve
            # instead of failing at the official-adoption lookup.
            if registered(self.market).trial_report_fallback:
                return decisions.current_adoption(dsn, self.market, self.portfolio, self.delivery_date, "trial")
            raise


class ReviewQuery(ReportQuery):
    actual_scope: Literal["file", "portfolio"] | None = None
    revision: int | None = Field(default=None, ge=1, le=2147483647)
    include_users: bool = Field(default=False, description="在 JSON 中附冻结范围内逐户的 24 段结算实绩")
    view: Literal["full", "focus"] = "full"


def _report_errors():
    return api_errors(missing=(candidates.VersionNotFound, SettlementRevisionNotFound), invalid=ValueError)


def _weight_suffix(basis):
    return {"published_city_consumption": "-公开权重对照"}.get(basis, "")


def _csv(text, filename):
    name = quote(filename, safe="")
    return Response(text.encode("utf-8-sig"), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{name}"})


def _algorithm(dsn, query, kind):
    report = algorithm_reports.daily(dsn, query.algorithm_id, kind, query.weather_basis)
    if query.format == "csv":
        label = "预测日报" if kind == "forecast" else "复盘日报"
        return _csv(algorithm_reports.csv_text(report), f"{label}-{report['delivery_date']}-{query.algorithm_id}.csv")
    return table_response(report)


@router.get("/forecast", summary="输出预测日报", responses=_CSV_RESPONSE)
def forecast(query: Annotated[ReportQuery, Query()]):
    """按采用号或市场、组合、交付日查询。单独提供候选号可查看模型稿，algorithm_id 可查看冻结算法预测。"""
    dsn = local_connection()
    with _report_errors():
        if query.algorithm_id:
            return _algorithm(dsn, query, "forecast")
        suffix = _weight_suffix(query.weather_basis)
        if query.candidate_id:
            if query.format == "csv":
                return _csv(daily_reports.candidate_csv(dsn, query.candidate_id, comparison_basis=query.weather_basis),
                            f"预测日报-模型稿-{query.candidate_id}{suffix}.csv")
            return table_response(daily_reports.candidate_report(dsn, query.candidate_id, comparison_basis=query.weather_basis))
        adoption_id = query.selected_adoption(dsn)
        if query.format == "csv":
            return _csv(daily_reports.adopted_csv(dsn, adoption_id, comparison_basis=query.weather_basis), f"预测日报-{adoption_id}{suffix}.csv")
        return table_response(daily_reports.forecast_report(dsn, adoption_id, comparison_basis=query.weather_basis))


@router.get("/review", summary="输出复盘日报", responses=_CSV_RESPONSE)
def settlement_review(query: Annotated[ReviewQuery, Query()]):
    """算法复盘按同批完整户取最新评分。按业务盘和日期查询默认取本盘冻结名单，按采用或候选号默认取结算文件全量。"""
    dsn = local_connection()
    with _report_errors():
        if query.algorithm_id:
            if query.include_users or query.revision is not None or query.actual_scope is not None:
                raise ValueError("算法复盘使用本批最新评分修订及其同户范围")
            return _algorithm(dsn, query, "review")
        focus = query.view == "focus"
        if (focus and query.include_users) or (query.weather_basis and not focus):
            raise ValueError("逐户分时实绩适用于完整复盘，城市权重气象对照适用于重点用户名单")
        if query.include_users and query.format != "json":
            raise ValueError("逐户分时实绩请使用 JSON 格式")
        scope = query.actual_scope or ("portfolio" if query.portfolio else "file")
        options = dict(include_users=query.include_users, focus=focus, comparison_basis=query.weather_basis,
                       actual_scope=scope)
        if query.candidate_id:
            version = query.candidate_id
            report = daily_reports.candidate_review_report(dsn, version, query.revision, **options)
            label = "候选试算复盘日报"
        else:
            version = query.selected_adoption(dsn)
            report = daily_reports.review_report(dsn, version, query.revision, **options)
            label = "复盘日报"
        if query.format == "csv":
            if focus:
                suffix = ("-本盘" if scope == "portfolio" else "") + _weight_suffix(query.weather_basis)
                return _csv(report_csv.focus_csv_text(report),
                            f"复盘日报-{version}-R{report['settlement_revision']}{suffix}.csv")
            return _csv(report_csv.review_csv_text(report),
                        f"{label}-{version}-R{report['settlement_revision']}-{report['review_id']}.csv")
        return table_response(report)


class ReportNoteCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    candidate_id: Identifier | None = None
    algorithm_id: Identifier | None = None
    adoption_id: Identifier | None = None
    revision: int | None = Field(default=None, ge=1, le=2147483647)
    algorithm_report: Literal["forecast", "review"] | None = None
    actual_scope: Literal["file", "portfolio"] = "file"
    note: str = Field(max_length=4000)
    expected: str = Field(max_length=4000)


@router.post("/note", summary="保存所选版本日报的人工说明")
def save_report_note(command: ReportNoteCommand):
    dsn = local_connection()
    with api_errors(missing=(candidates.VersionNotFound, SettlementRevisionNotFound),
                    conflict=report_notes.NoteChanged, invalid=ValueError):
        if sum(map(bool, (command.candidate_id, command.adoption_id, command.algorithm_id))) != 1:
            raise ValueError("请指定一个候选、采用或算法版本")
        if bool(command.algorithm_id) != bool(command.algorithm_report):
            raise ValueError("算法说明需指定留样版本和日报类型")
        if command.algorithm_id:
            key = algorithm_reports.note_key(command.algorithm_id, command.algorithm_report, command.revision)
            return report_notes.save(dsn, key, command.note, expected=command.expected)
        version = (decisions.read_adoption(dsn, command.adoption_id) if command.adoption_id
                   else candidates.read(dsn, command.candidate_id))
        key = report_notes.forecast_key(version)
        if command.revision is not None:
            store = market_store(version["market"])
            revision = store.report_revision(dsn, version["market"], command.revision)
            with store._read(dsn) as conn:
                snapshot = store._snapshot(conn, revision)
            key = report_notes.review_key(version, revision, snapshot["snapshot_id"], command.actual_scope)
        return report_notes.save(dsn, key, command.note, expected=command.expected)


@router.get("/daily")
def daily(market: Market, kind: board_reports.Kind, date: date | None = None, portfolio: str | None = None):
    with api_errors(missing=LookupError, invalid=ValueError):
        return board_reports.read(market, kind, date, portfolio)


@router.post("/daily")
def edit_daily(command: board_reports.Edit):
    with api_errors(missing=LookupError, conflict=report_notes.NoteChanged, invalid=ValueError):
        return board_reports.edit(command)
