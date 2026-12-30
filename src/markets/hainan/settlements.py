"""Read-only access to versioned Hainan settlement workbooks and their native hourly cells."""

from datetime import date
from functools import lru_cache
import json
from pathlib import Path

from ...local_db import ROOT, local_connection
from ..settlement_files import RetainedWorkbook
from . import workbook
from .workbook import HOURS, ID_FIELDS as ID_FIELDS


ARCHIVE = ROOT / "private-data/hainan/settlements"
MISSING_FILE = "此海南原件未在归档目录中找到"


def _manifest():
    try:
        with (ARCHIVE / "原件清单.json").open(encoding="utf-8") as source:
            return json.load(source)
    except FileNotFoundError as exc:
        raise FileNotFoundError("海南分时原件清单尚未归档") from exc


def _contains(ranges, day):
    return any(start <= day <= end for start, end in ranges)


def catalog(date: date | None = None, revision: int | None = None):
    manifest = _manifest()
    months = manifest["coverage"]
    latest = max((end for month in months.values() for _, end in month["dates"]["ranges"]), default=None)
    day = date.isoformat() if date else latest
    entries = [e for e in manifest["entries"] if day and _contains(e["dates"], day)]
    fields = ("sha256", "kind", "bytes", "primary_sheet", "dates", "date_count", "confirmation_status", "quality")
    sources = [{**{field: entry[field] for field in fields}, "filename": Path(entry["archive_path"]).name}
               for entry in entries]
    month_key = day[:7] if day else None
    overlap = manifest["overlap"].get(month_key, {})
    pinned = {}
    if revision is not None:
        from .store import source_for_day
        if date is None:
            raise ValueError("固定修订时须指定结算日期")
        pinned["effective_source"] = source_for_day(local_connection(), date, revision)
    return {**pinned, "market": "hainan", "counts": manifest["counts"], "months": months, "latest_date": latest, "date": day,
            "sources": sources, "has_differences": bool(day and _contains(
                overlap.get("dates_with_differences", {}).get("ranges", []), day))}


def _source(fingerprint):
    entry = next((e for e in _manifest()["entries"] if e["sha256"] == fingerprint), None)
    if not entry:
        raise FileNotFoundError("海南清单未登记此原件")
    path = (ARCHIVE / entry["archive_path"]).resolve()
    if not path.is_relative_to(ARCHIVE.resolve()) or path.suffix.lower() not in {".xls", ".xlsx"} or not path.is_file():
        raise FileNotFoundError(MISSING_FILE)
    return entry, path


def _workbook(path):
    return RetainedWorkbook(path, MISSING_FILE, "原件内容与登记指纹不一致，请重新核验归档")


def retained_workbook(fingerprint):
    _, path = _source(fingerprint)
    return _workbook(path)


@lru_cache(maxsize=4)
def _day_rows(path, fingerprint, sheet_name, day, identity):
    content = _workbook(path).read(fingerprint)
    rows = workbook.readings(content, path.suffix.lower(), sheet_name, day=date.fromisoformat(day))
    return [{k: v for k, v in row.items() if k != "reading_date"} for row in rows]


def readings(fingerprint: str, date: date, q: str = "", offset: int = 0, limit: int = 10,
             user_code: str | None = None, source_row: int | None = None):
    entry, path = _source(fingerprint)
    day = date.isoformat()
    if not _contains(entry["dates"], day):
        raise ValueError("该原件未包含所选结算日期")
    try:
        stat = path.stat()
    except FileNotFoundError as error:
        raise FileNotFoundError(MISSING_FILE) from error
    rows = _day_rows(path, fingerprint, entry["primary_sheet"], day, (stat.st_ino, stat.st_ctime_ns, stat.st_size))
    needle = q.strip().casefold()
    matches = [r for r in rows if r["user_code"] == user_code] if user_code else rows
    if source_row is not None:
        matches = [r for r in matches if r["source_row"] == source_row]
    if needle:
        matches = [r for r in matches if any(needle in r[k].casefold()
                   for k in ("user_code", "user_name", "account", "meter", "meter_name"))]
    return {"date": day, "sha256": fingerprint, "sheet": entry["primary_sheet"], "unit": None,
            "hour_labels": HOURS, "date_rows": len(rows), "matching_rows": len(matches),
            "rows": matches[offset:offset + limit]}
