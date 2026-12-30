"""Read-only Hainan V4 research aggregates for the daily reports.

This module only reads published reports. It must not import model builders or
open frozen batches: the reporting process has no access to raw customer curves.
"""

import json
import re
from decimal import Decimal
from pathlib import Path

MARKET = "hainan"
PORTFOLIO = "海南零售"
NAMES = {
    "workbench": "V1 工作台",
    "priority": "V2 重点户",
    "priority_site_g": "V3 重点户＋样本户G",
    "layered": "V4 综合分层",
    "layered_no_state": "V4 简化版",
    "weekend_state": "海南分层选日",
}
REPORT_KINDS = ("daily", "day_ahead", "preview")
SNAPSHOTS = "report-snapshots"
_ALGORITHM_ID = re.compile(r"AF_hainan_[0-9a-f]{64}")
_VERSION = re.compile(r"[A-Za-z0-9_.-]+")


def event_summary(row):
    """Only the published headline and portfolio notes may leave the forecasting process."""
    brief = row.get("event_review")
    if brief is None:
        return None
    if (not isinstance(brief, dict) or not isinstance(brief.get("title"), str)
            or not isinstance(brief.get("lines"), list) or not all(isinstance(s, str) for s in brief["lines"])):
        return {"title": "事件复核不可用", "lines": ["请核对本批复核摘要。"]}
    return {key: brief[key] for key in ("title", "lines")}


def _read(path, version):
    if not path.is_file() or path.is_symlink() or path.parent.is_symlink():
        raise ValueError("V4 研究汇总不能是符号链接")
    data = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("version"), str)
        or data["version"] != version
        or not isinstance(data.get("rows"), list)
    ):
        raise ValueError("V4 研究汇总格式错误")
    if data.get("market", MARKET) != MARKET or data.get("portfolio", PORTFOLIO) != PORTFOLIO:
        raise ValueError("V4 研究汇总归属不符")
    rows = []
    for item in data["rows"]:
        if not isinstance(item, dict) or item.get("kind") not in REPORT_KINDS:
            continue
        ids = item.get("algorithm_ids")
        if not isinstance(ids, dict):
            raise ValueError("V4 研究算法编号格式错误")
        if (not all(isinstance(item.get(key), str) and item[key] for key in ("day", "cutoff", "frozen_at"))
                or not isinstance(item.get("lead"), int)):
            raise ValueError("V4 研究批次时间或提前量格式错误")
        available = {key: value for key, value in ids.items() if key in NAMES}
        if not {"layered", "weekend_state"}.intersection(available):
            # Early pilots and nightly batches predate V4 and stay out of its report.
            continue
        if any(not isinstance(value, str) or not _ALGORITHM_ID.fullmatch(value)
               for value in available.values()):
            raise ValueError("V4 研究算法编号格式错误")
        row = dict(item, algorithm_ids=available, primary=False)
        rows.append(row)
    return {
        "version": data["version"],
        "checked_at": data.get("checked_at"),
        "market": MARKET,
        "portfolio": PORTFOLIO,
        "names": dict(NAMES),
        "source": "v4",
        "rows": rows,
    }


def archives(root):
    """Return readable versions without hiding a corrupt published report."""
    home = Path(root)
    if not home.is_dir():
        return []
    result = []
    for folder in sorted(home.iterdir()):
        if folder.is_symlink() or not folder.is_dir() or not _VERSION.fullmatch(folder.name):
            continue
        path = folder / "report.json"
        if path.exists() or path.is_symlink():
            result.append(_read(path, folder.name))
        snapshots = folder / SNAPSHOTS
        if snapshots.is_symlink():
            raise ValueError("V4 日报快照不能是符号链接")
        if snapshots.is_dir():
            for path in sorted(snapshots.glob("*.json")):
                result.append(_read(path, folder.name))
    return result


def catalog(root):
    """Only the projection needed to browse batches, never hourly customer sums."""
    readable = archives(root)
    result = []
    names = dict(NAMES)
    for archive in readable:
        names = archive["names"]
        for row in archive["rows"]:
            result.append({
                key: row[key]
                for key in ("day", "kind", "primary", "lead", "cutoff", "frozen_at", "algorithm_ids")
            })
            result[-1]["source"] = "v4"
            if "weekend_state" in row["algorithm_ids"]:
                score = row["scores"].get("weekend_state", {})
                energy = Decimal(score.get("user_energy", 0))
                result[-1]["validation"] = {
                    "through": row["through"], "total": row["totals"]["weekend_state"],
                    "common": row["common"], "covered": row.get("covered"), "status": row["status"],
                    "wape": score.get("wape"),
                    "user_wape": str(100 * Decimal(score["gross"]) / energy) if energy else None,
                }
    # The latest cutoff for each delivery day supplies the primary report row.
    preferred = {}
    for row in result:
        key = (row["cutoff"], row["frozen_at"])
        if row["day"] not in preferred or key > preferred[row["day"]]:
            preferred[row["day"]] = key
    for row in result:
        row["primary"] = (row["cutoff"], row["frozen_at"]) == preferred[row["day"]]
    result.sort(key=lambda row: (row["day"], row["cutoff"]), reverse=True)
    # Like the standard algorithm report, "latest" opens the next upcoming
    # delivery day. The remaining primary rows stay available in the picker.
    checked = max((str(archive.get("checked_at") or "")[:10] for archive in readable), default="")
    upcoming = sorted((row for row in result if row["primary"] and row["day"] > checked), key=lambda row: row["day"])
    default = upcoming[0] if upcoming else next((row for row in result if row["primary"]), None)
    if default is not None:
        result.remove(default)
        result.insert(0, default)
    return {"names": names, "rows": result}


def lookup(root, identifier):
    """Resolve one published V4-family algorithm identifier across readable versions."""
    if not _ALGORITHM_ID.fullmatch(identifier):
        return None
    found = None
    for archive in archives(root):
        for row in archive["rows"]:
            for method, value in row["algorithm_ids"].items():
                if value != identifier:
                    continue
                if found is not None:
                    raise ValueError("V4 研究算法编号重复")
                found = archive, row, method
    return found
