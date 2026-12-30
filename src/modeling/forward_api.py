"""Portfolio-scoped, aggregate-only projection of the validation archive."""

from fastapi import APIRouter, HTTPException

from ..http_responses import table_response
from ..local_db import ROOT
from ..markets.registry import Market
from ..portfolio.scope import Portfolio
from . import forward_reports, hainan_forward_reports
from .forward_archive import Scope

router = APIRouter(prefix="/api/operations")


@router.get("/forward-validation")
def forward_validation(market: Market, portfolio: Portfolio, catalog: bool = False):
    """Read only the published aggregate. Never run training or settlement sync from the browser."""
    try:
        report = forward_reports.published(ROOT / ".local/forecast-validation", Scope(market, portfolio))
    except (ValueError, OSError) as error:
        raise HTTPException(503, "前瞻报告暂不可读，请检查同步任务后重试") from error
    if catalog:
        names = dict(report.get("names", {})) if report else {}
        rows = []
        if report:
            fields = ("day", "kind", "primary", "cutoff", "frozen_at")
            for row in report["rows"]:
                if not row.get("algorithm_ids"):
                    continue
                ids = forward_reports.report_ids(row)
                entry = {key: row[key] for key in fields}
                entry["algorithm_ids"] = ids
                if row["kind"] == "advance":
                    entry["lead"] = row["lead"]
                if "pool" in row["algorithm_ids"] and "pool" not in ids:
                    entry["research_id"] = row["algorithm_ids"]["pool"]
                rows.append(entry)
        if market == hainan_forward_reports.MARKET and portfolio == hainan_forward_reports.PORTFOLIO:
            # V4 is one of the algorithm choices in the normal algorithm report.
            # Namespace its method keys so its V1–V4 family cannot collide with
            # the standard workbench names already present in the same catalog.
            try:
                research = hainan_forward_reports.catalog(ROOT / ".local/hainan-forward")
            except (ValueError, OSError, KeyError, TypeError) as error:
                raise HTTPException(503, "海南 V4 研究汇总暂不可读，请检查研究任务后重试") from error
            names.update({f"v4.{key}": name for key, name in research["names"].items()})
            for row in research["rows"]:
                rows.append(dict(row, algorithm_ids={
                    f"v4.{key}": value for key, value in row["algorithm_ids"].items()
                }))
        return table_response({"names": names, "rows": rows})
    if report:
        for row in report["rows"]:
            if row.get("algorithm_ids"):
                row["report_methods"] = list(forward_reports.report_ids(row))
            row.pop("hourly", None)
            for score in row.get("scores", {}).values():
                score.pop("hours", None)
        return table_response(report)
    return table_response({"rows": [], "notes": ["当前业务盘尚无前瞻验证记录"]})
