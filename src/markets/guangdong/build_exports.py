"""Build the Guangdong settlement exports for an append-only receipt, in staging."""

import csv
import gzip
import hashlib
import json
from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zipfile import ZipFile
import xml.etree.ElementTree as ET

from .. import HOURS, LOCAL

MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    with open(path, "rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def decompressed_sha(path):
    with gzip.open(path, "rb") as data:
        return hashlib.file_digest(data, "sha256").hexdigest()


def read_gz_csv(path, fields):
    with gzip.open(path, "rt", encoding="utf-8", newline="") as source:
        reader = csv.DictReader(source)
        if reader.fieldnames != list(fields):
            raise ValueError(f"{path.name} 字段与清单不符：{reader.fieldnames}")
        return list(reader)


def write_gz_csv(path, fields, rows):
    tmp = path.with_name(path.name + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8", newline="") as target:
        writer = csv.DictWriter(target, fieldnames=list(fields), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    tmp.replace(path)


def parse_workbook(path):
    """Return (sheet, rows) with raw value text preserved cell by cell."""
    with ZipFile(path) as book:
        sheets = ET.fromstring(book.read("xl/workbook.xml")).findall(f".//{MAIN}sheet")
        if len(sheets) != 1:
            raise ValueError("工作簿须恰好一个数据表")
        worksheet = ET.fromstring(book.read("xl/worksheets/sheet1.xml"))
    rows = worksheet.findall(f"./{MAIN}sheetData/{MAIN}row")
    if len(rows) < 2:
        raise ValueError(f"{path.name} 缺少结算数据行")
    header = {
        cell.findtext(f"./{MAIN}is/{MAIN}t"): cell.attrib["r"].rstrip("0123456789")
        for cell in rows[0]
    }
    needed = {"电力用户编码", "电力用户名称", "日期", *HOURS}
    if not needed <= header.keys():
        raise ValueError(f"工作簿缺少必要列：{sorted(needed - header.keys())}")
    if sum(c.findtext(f"./{MAIN}is/{MAIN}t") in needed for c in rows[0]) != len(needed):
        raise ValueError(f"{path.name} 必要列重复")
    out, seen = [], set()
    for row in rows[1:]:
        cells = {cell.attrib["r"].rstrip("0123456789"): cell for cell in row}
        try:
            user, name, raw_date = (cells[header[key]].findtext(f"./{MAIN}is/{MAIN}t")
                                    for key in ("电力用户编码", "电力用户名称", "日期"))
            if not raw_date or len(raw_date) != 8 or not raw_date.isdecimal():
                raise ValueError
            day = datetime.strptime(raw_date, "%Y%m%d").date()
        except (KeyError, ValueError, TypeError) as error:
            raise ValueError(f"{path.name} 第 {row.attrib['r']} 行缺少用户信息或日期无效") from error
        if not user or not user.strip():
            raise ValueError(f"{path.name} 第 {row.attrib['r']} 行缺少电力用户编码")
        if (day, user) in seen:
            raise ValueError(f"{path.name} 第 {row.attrib['r']} 行存在重复户日")
        seen.add((day, user))
        values = []
        for hour in HOURS:
            cell = cells.get(header[hour])
            text = cell.findtext(f"./{MAIN}v") if cell is not None else None
            try:
                value = Decimal(text) if text and cell.get("t", "n") == "n" else None
            except InvalidOperation:
                value = None
            if value is None or not value.is_finite():
                raise ValueError(f"{path.name} 第 {row.attrib['r']} 行 {hour} 缺值或电量无效")
            values.append(text)
        out.append({"row": int(row.attrib["r"]), "user": user, "name": name, "date": day, "values": values})
    return sheets[0].attrib["name"], out


def str_time(moment):
    return moment.strftime("%Y-%m-%d %H:%M:%S.%f+00")


def _effective(rows):
    result = {}
    for row in rows:
        if not row["next_revision"]:
            key = (row["reading_date"], row["electricity_user_code"])
            if key in result:
                raise ValueError("当前视图出现重复户日")
            result[key] = row
    return result


def _extend_semantics(semantics, first, last, ingested):
    applied = [row for row in semantics if row["status"] == "APPLIED"]
    if len(applied) != 1:
        raise ValueError("执行口径必须恰好一条 APPLIED 记录")
    old = applied[0]
    scope = f"ALL_CURRENT_SOURCE_WORKBOOKS_{first}_TO_{last}"
    # Replacing hours inside the current window changes the data revision only.
    if old["scope"] == scope:
        return
    version = f"{old['version'].split('+')[0]}+{last}"
    details = {**json.loads(old["details"]), "scope": scope, "version": version}
    cid = "C_" + sha256_bytes(json.dumps(details, sort_keys=True).encode())[:24]
    if any(row["confirmation_id"] == cid for row in semantics):
        # A previous publication may have shrunk the scope to an earlier file's end date.
        cid = "C_" + sha256_bytes(f"{cid}|{old['confirmation_id']}|{ingested}".encode())[:24]
    old.update(status="SUPERSEDED", superseded_by=cid)
    semantics.append({**old, "confirmation_id": cid, "scope": scope, "status": "APPLIED",
                      "details": json.dumps(details, ensure_ascii=False), "imported_at": str_time(ingested),
                      "version": version, "supersedes": old["confirmation_id"], "superseded_by": ""})


def update(root, workbook, *, retained_path=None):
    root = Path(root).resolve()
    retention = json.loads((root / "资料保留清单.json").read_text(encoding="utf-8"))
    exports = json.loads((root / "数据库导出清单.json").read_text(encoding="utf-8"))
    by_path = {entry["文件"]: entry for entry in exports["数据表"]}

    def load(name):
        folder = "users" if name == "user_profiles" else "settlements"
        entry = by_path[f"{folder}/database/{name}.csv.gz"]
        rows = read_gz_csv(root / entry["文件"], entry["字段"])
        tables[name] = (entry, rows)
        return rows

    tables = {}
    batches = load("settlement_batches")
    snapshots = load("archive_snapshots")
    sources = load("source_files")
    semantics = load("semantics_confirmations")
    curves = load("settlement_curve_versions")
    days = load("settlement_day_versions")
    profiles = load("user_profiles")

    revision = max(int(row["revision"]) for row in batches)
    previous_sid = next(row["snapshot_id"] for row in batches if int(row["revision"]) == revision)
    previous_snapshot = next(row for row in snapshots if row["snapshot_id"] == previous_sid)
    previous = json.loads(previous_snapshot["summary"])

    workbook = Path(workbook).resolve()
    origin = retained_path or workbook
    workbook_sha = sha256_file(workbook)
    known_shas = {row["sha256"] for row in sources}
    if workbook_sha in known_shas:
        raise ValueError("该工作簿已登记，无需新增修订")
    _, rows = parse_workbook(workbook)
    dates = {row["date"] for row in rows}
    reading_date = max(dates)
    date_from = date.fromisoformat(previous_snapshot["date_from"])
    if min(dates) < date_from:
        raise ValueError(f"原件含早于档案起点的日期，请核对修订：{workbook.name}")

    new_revision = revision + 1
    now = datetime.now(timezone.utc)
    seed = f"{previous_sid}|{workbook_sha}|{new_revision}|{now.isoformat()}"
    new_sid = "S_" + sha256_bytes(seed.encode())[:24]

    # ---- source_files ----
    prev_sources = [row for row in sources if row["snapshot_id"] == previous_sid]
    if not prev_sources:
        raise ValueError("上一修订缺少 source_files 登记")
    new_source_rows = [{**row, "snapshot_id": new_sid} for row in prev_sources]
    source_details = json.dumps(
        {
            "sha256": workbook_sha,
            "source_id": workbook_sha,
            "source_file": workbook.name,
            "source_path": str(origin),
            "raw_data_rows": len(rows),
            "distinct_users": len({row["user"] for row in rows}),
            "last_record_date": reading_date.isoformat(),
            "first_record_date": min(dates).isoformat(),
            "intervals_per_day": 24,
            "filename_date_note": "",
        },
        ensure_ascii=False,
    )
    new_source_rows.append(
        {
            "snapshot_id": new_sid,
            "source_file": workbook.name,
            "sha256": workbook_sha,
            "details": source_details,
        }
    )

    # ---- curves and day versions ----
    # A later workbook may re-issue an archived date. Compare it cell by cell with
    # the currently effective row: changed users get a new version whose interval
    # closes the old one, unchanged rows keep their existing evidence, and omitted
    # rows are not treated as withdrawals. Dates beyond the archive are appended.
    open_curves, open_days = _effective(curves), _effective(days)
    new_curves = []
    new_days = []
    corrected = 0
    unchanged = 0
    for row in rows:
        values = [Decimal(text) for text in row["values"]]
        key = (row["date"].isoformat(), row["user"])
        prior = open_curves.get(key)
        prior_day = open_days.get(key)
        if prior is not None:
            if prior_day is None:
                raise ValueError(f"修订缺少对应的户日记录：{key}")
            prior_values = [Decimal(text) for text in prior["amounts"].strip("{}").split(",")]
            if prior_values == values and prior_day["record_status"] == "VALID":
                unchanged += 1
                continue
            prior["next_revision"] = str(new_revision)
        # An invalid receipt can have a day record but no usable curve.
        if prior_day is not None:
            prior_day["next_revision"] = str(new_revision)
            corrected += 1
        value_sum = sum(values, Decimal(0))
        negatives = [value for value in values if value < 0]
        refs = json.dumps(
            [{"source_id": workbook_sha, "file": workbook.name, "row": row["row"]}],
            ensure_ascii=False,
        )
        details = json.dumps(
            {
                "date": row["date"].isoformat(),
                "all_zero": 1 if all(value == 0 for value in values) else 0,
                "record_status": "VALID",
                "value_sum_raw": str(value_sum),
                "variant_count": 1,
                "max_hour_value": str(max(values)),
                "min_hour_value": str(min(values)),
                "negative_points": len(negatives),
                "source_refs_json": refs,
                "source_row_count": 1,
                "negative_value_sum": str(sum(negatives, Decimal(0))),
                "electricity_user_code": row["user"],
            },
            ensure_ascii=False,
        )
        version = {"electricity_user_code": row["user"], "reading_date": row["date"].isoformat(),
                   "first_revision": str(new_revision), "next_revision": ""}
        new_curves.append({**version, "amounts": "{" + ",".join(row["values"]) + "}"})
        new_days.append({**version, "record_status": "VALID", "value_sum_raw": str(value_sum), "details": details})

    # ---- summary + user profiles from the resulting complete view ----
    current = [row for row in curves if not row["next_revision"]] + new_curves
    open_days.update(_effective(new_days))
    view_last_date = date.fromisoformat(max(day for day, _ in open_days))
    per_user = defaultdict(lambda: {"dates": set(), "valid": 0, "sum": Decimal(0), "neg": 0,
                                    "neg_sum": Decimal(0), "max": None, "min": None})
    for day, user in open_days:
        per_user[user]["dates"].add(day)
    total = Decimal(0)
    all_zero_days = 0
    for row in current:
        values = [Decimal(text) for text in row["amounts"].strip("{}").split(",")]
        user = row["electricity_user_code"]
        stats = per_user[user]
        daily = sum(values, Decimal(0))
        if open_days[(row["reading_date"], user)]["record_status"] == "VALID":
            stats["valid"] += 1
            stats["sum"] += daily
        for value in values:
            if value < 0:
                stats["neg"] += 1
                stats["neg_sum"] += value
            if stats["max"] is None or value > stats["max"]:
                stats["max"] = value
            if stats["min"] is None or value < stats["min"]:
                stats["min"] = value
        total += daily
        if all(value == 0 for value in values):
            all_zero_days += 1

    roster = [row for row in profiles if row["snapshot_id"] == previous_sid]
    if not roster:
        raise ValueError("上一修订缺少用户档案")
    known_users = {row["electricity_user_code"] for row in roster}
    for user in sorted(set(per_user) - known_users):
        roster.append(
            {"electricity_user_code": user, "company_name": "", "attributes": "{}"}
        )
    calendar_days = (view_last_date - date_from).days + 1
    users_latest = {user for user, stats in per_user.items() if view_last_date.isoformat() in stats["dates"]}
    unique_user_days = len(open_days)
    negative_sum = sum((s["neg_sum"] for s in per_user.values()), Decimal(0))

    summary = dict(previous)
    summary.update(
        {
            "status": "ROLLING_SYNC",
            "date_to": view_last_date.isoformat(),
            "all_users": len(roster),
            "date_from": date_from.isoformat(),
            "snapshot_id": new_sid,
            "generated_at": now.isoformat(),
            "invalid_days": sum(row["record_status"] == "INVALID" for row in open_days.values()),
            "source_files": len(new_source_rows),
            "calendar_days": calendar_days,
            "conflict_days": sum(row["record_status"] == "CONFLICT" for row in open_days.values()),
            "profile_files": len(roster),
            "raw_value_sum": f"{total:.6f}",
            "rejected_rows": 0,
            "input_directory": str(origin.parent),
            "negative_points": sum(s["neg"] for s in per_user.values()),
            "unique_user_days": unique_user_days,
            "raw_user_day_rows": unique_user_days,
            "all_zero_user_days": all_zero_days,
            "hourly_observations": len(current) * len(HOURS),
            "negative_value_sum_raw": f"{negative_sum:.6f}",
            "users_with_negative_points": sum(s["neg"] > 0 for s in per_user.values()),
            "users_observed_every_calendar_day": sum(len(s["dates"]) == calendar_days for s in per_user.values()),
            "users_present_on_latest_data_date": len(users_latest),
            "historical_users_not_on_latest_date": len(roster) - len(users_latest),
            "all_absent_user_days_in_portfolio_window": len(roster) * calendar_days
            - unique_user_days,
        }
    )
    new_snapshot = {
        "snapshot_id": new_sid,
        "generated_at": str_time(now),
        "ingested_at": str_time(now),
        "date_from": date_from.isoformat(),
        "date_to": view_last_date.isoformat(),
        "summary": json.dumps(summary, ensure_ascii=False),
    }
    new_batch = {"snapshot_id": new_sid, "revision": str(new_revision)}

    _extend_semantics(semantics, date_from, view_last_date, now)

    # ---- user profiles (display fields refreshed from the complete view) ----
    names = {row["user"]: row["name"] for row in rows}
    new_profiles = []
    for row in roster:
        user = row["electricity_user_code"]
        stats = per_user[user]
        observed_days = len(stats["dates"])
        first_seen = min(stats["dates"]) if stats["dates"] else row["first_seen"]
        last_seen = max(stats["dates"]) if stats["dates"] else row["last_seen"]
        attributes = json.loads(row["attributes"])
        attributes.update(
            {
                "last_seen": last_seen,
                "observed_days": observed_days,
                "latest_day_present": "YES" if user in users_latest else "NO",
                "as_of_data_date": view_last_date.isoformat(),
                "source_row_count": observed_days,
                "valid_daily_records": stats["valid"],
                "raw_value_sum": str(stats["sum"]),
                "mean_daily_value": str(stats["sum"] / stats["valid"]) if stats["valid"] else "0",
                "max_hour_value": str(stats["max"]) if stats["max"] is not None else "",
                "min_hour_value": str(stats["min"]) if stats["min"] is not None else "",
                "negative_points": stats["neg"],
                "negative_value_sum": str(stats["neg_sum"]),
            }
        )
        new_profiles.append(
            {
                "snapshot_id": new_sid,
                "electricity_user_code": user,
                "company_name": names.get(user, row["company_name"]),
                "first_seen": first_seen,
                "last_seen": last_seen,
                "observed_days": str(observed_days),
                "latest_day_present": "t" if user in users_latest else "f",
                "attributes": json.dumps(attributes, ensure_ascii=False),
            }
        )

    # Write the exact rows used for the export counts and fingerprints.
    batches.append(new_batch)
    snapshots.append(new_snapshot)
    sources.extend(new_source_rows)
    curves.extend(new_curves)
    days.extend(new_days)
    profiles.extend(new_profiles)
    for entry, records in tables.values():
        path = root / entry["文件"]
        write_gz_csv(path, entry["字段"], records)
        entry["行数"] = len(records)
        entry["解压后SHA256"] = decompressed_sha(path)

    retention["current_snapshot"] = new_sid
    retention["checked_at"] = now.astimezone(LOCAL).isoformat(timespec="seconds")
    previous_batch = next(
        row for row in retention["settlement_batches"] if row["revision"] == revision
    )
    retention["settlement_batches"].append(
        {
            "revision": new_revision,
            "snapshot_id": new_sid,
            "ingested_at": now.isoformat(),
            "generated_at": now.isoformat(),
            "date_from": date_from.isoformat(),
            "date_to": view_last_date.isoformat(),
            "inputs": previous_batch["inputs"]
            + [{"filename": workbook.name, "sha256": workbook_sha}],
        }
    )
    retention["settlement_files"].append(
        {
            "registered_sha256": workbook_sha,
            "evidence": "按哈希定位",
            "file": {
                "path": f"settlements/files/{workbook.name}",
                "sha256": workbook_sha,
                "bytes": workbook.stat().st_size,
                "original_workspace_path": "本机接收件",
            },
        }
    )
    (root / "资料保留清单.json").write_text(
        json.dumps(retention, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )
    exports["导出时间"] = retention["checked_at"]
    (root / "数据库导出清单.json").write_text(
        json.dumps(exports, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )

    return {
        "revision": new_revision,
        "snapshot_id": new_sid,
        "reading_date": view_last_date.isoformat(),
        "users": len({r["user"] for r in rows}),
        "user_days": unique_user_days,
        "corrected_user_days": corrected,
        "unchanged_user_days": unchanged,
        "added_user_days": len(new_curves) - corrected,
        "total_mwh": str(total),
        "source_files": len(new_source_rows),
        "profiles": len(new_profiles),
    }
