"""Read published aggregates only. The board must never open raw batches or run models."""

import json
import re
from datetime import timedelta

from ..markets.registry import registered
from .forward_archive import Scope


def _read(path, market):
    if path.is_symlink():
        raise ValueError("前瞻报告不能是符号链接")
    report = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(report, dict) or report.get("market") != market or not report.get("portfolio"):
        raise ValueError("前瞻报告与市场不符")
    if not isinstance(report.get("rows"), list) or not all(isinstance(row, dict) for row in report["rows"]):
        raise ValueError("前瞻报告缺少批次")
    if any(not isinstance(row.get("algorithm_ids", {}), dict) for row in report["rows"]):
        raise ValueError("前瞻报告算法编号格式错误")
    scope = Scope(market, report["portfolio"])
    if path != scope.report(path.parent) and path.name != f"{market}.json":
        raise ValueError("前瞻报告与业务盘不符")
    names = report.get("names", {})
    if not isinstance(names, dict):
        raise ValueError("前瞻报告算法名称格式错误")
    if "workbench" in names:
        names["workbench"] = "分时多日加权"
    return report


def published(root, scope):
    """Never conceal a broken partition by falling back to a stale aggregate."""
    path = scope.report(root)
    if path.exists():
        return _read(path, scope.market)
    path = root / f"{scope.market}.json"
    if path.is_file():
        report = _read(path, scope.market)
        if report["portfolio"] == scope.portfolio:
            return report
    return None


def report_paths(root, market):
    if not registered(market).forward:
        return
    for path in sorted(root.glob(f"{market}-*.json")):
        if (path.is_file() and not path.is_symlink()
                and re.fullmatch(r"[0-9a-f]{64}", path.stem.removeprefix(f"{market}-"))):
            yield path
    legacy = root / f"{market}.json"
    if legacy.is_file() and not legacy.is_symlink():
        yield legacy


def reports(root, market):
    """Return readable portfolios and flag unavailable ones without hiding siblings."""
    valid, errors = [], []
    for path in report_paths(root, market):
        try:
            report = _read(path, market)
            if path.name == f"{market}.json" and Scope(market, report["portfolio"]).report(root).exists():
                continue
            valid.append(report)
        except (OSError, ValueError, TypeError, KeyError) as error:
            errors.append(error)
    return valid, errors


def report_ids(row):
    """One daily entry per algorithm. Keep every frozen id available for audit and old links."""
    ids = row["algorithm_ids"]
    if "workbench" in ids and "pool" in ids:
        return {key: value for key, value in ids.items() if key != "pool"}
    return ids


def _status(report, day):
    status = dict(day=day, portfolio=report["portfolio"], checked_at=report["checked_at"])
    for row in report["rows"]:
        if row["kind"] == "daily" and row["primary"] and row["day"] == day:
            status["batch"] = {k: row[k] for k in (
                "through", "input_revision", "frozen_at", "roster", "common", "coverage"
            )}
            break
    return status


def next_delivery(root, market, today):
    """Preserve the original single-report response for existing clients."""
    day = str(today + timedelta(days=1))
    valid, errors = reports(root / ".local/forecast-validation", market)
    statuses = []
    for report in valid:
        try:
            statuses.append(_status(report, day))
        except (KeyError, TypeError) as error:
            errors.append(error)
    if errors:
        statuses.append({"day": day, "error": "前瞻报告暂不可读，请检查同步任务"})
    if len(statuses) > 1:
        return {"portfolios": statuses}
    return statuses[0] if statuses else None
