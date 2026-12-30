"""Versioned Hainan hourly settlement facts built from the retained workbooks.

The archive has no platform receipt time, unit statement or interval statement.
This module therefore records the import as one explicit *inferred* semantics
version: MWh, ENERGY and HOUR_STARTING, with every availability time and the
time-zone status marked as unconfirmed. Candidate payloads carry those statuses
so a formal business decision cannot silently treat the inference as proof.
"""

from functools import partial
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from ...local_db import ROOT
from ...migrations import ensure
from .. import (HOURS, LOCAL, valid_revision, SettlementRevisionNotFound, SettlementSemanticsUnavailable, frozen_days,
                interval_reading, read_snapshot, settlement_day, settlement_interval, user_names)
from ..projections import projection
from ...amounts import exact_sum
from ...versions import fingerprint
from . import forecast_load, workbook


DAY_TABLE = "meter_day_versions"
USER_COLUMN = "user_code"
METER_SCOPE = "hainan_user_rollup"
MONITOR_GRANULARITY = "meter_point"
MONITOR_ID_FIELDS = ("user_code", "account", "meter")
MONITOR_HAS_DAILY_TOTAL = True
MONITOR_FLAGS = ("missing_hours", "daily_check", "negative", "zero", "high", "low")
ARCHIVE = ROOT / "private-data/hainan/settlements"
KIND_RANK = {"daily-export": 0, "monthly-export": 1, "monthly-workbook": 2, "customer-history": 3}
AVAILABILITY_BASIS = "按清单日期推定的次日10:00，待平台确认"
SEMANTICS_VERSION = "hn-archive-v1-inferred"
SEMANTICS = {
    "version": SEMANTICS_VERSION,
    "unit": "MWh",
    "measure_type": "ENERGY",
    "interval_semantics": "HOUR_STARTING",
    "time_zone_status": "NOT_CONFIRMED",
    "availability_status": "INFERRED_FROM_ARCHIVE",
    "confirmation_status": "INFERRED",
    "statement": "单位、时段端点、时区均按归档数值暂定为 MWh、小时起始、Asia/Shanghai；待平台书面确认。",
}


def _snapshot_id(revision, digest):
    return "HN_S_" + sha256(f"{revision}|{digest}".encode()).hexdigest()


_read = partial(read_snapshot, market="hainan")
get_day = partial(settlement_day, "hainan")
get_interval = partial(settlement_interval, "hainan")
get_user_names = partial(user_names, "hainan")
frozen_reference_days = partial(frozen_days, "hainan")


def _manifest(archive_dir):
    path = Path(archive_dir) / "原件清单.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise ValueError("海南分时原件清单尚未归档") from error


def _days(entry):
    days = []
    for start, end in entry["dates"]:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
        if first > last:
            raise ValueError("海南原件清单的日期范围倒置")
        days.extend(first + timedelta(days=offset) for offset in range((last - first).days + 1))
    return sorted(set(days))


def _plan(archive_dir):
    """One revision per unique workbook, ordered by inferred availability and kind."""
    manifest = _manifest(archive_dir)
    grouped = {}
    for entry in manifest["entries"]:
        grouped.setdefault(entry["sha256"], []).append(entry)
    plan = []
    for digest, entries in grouped.items():
        entries = sorted(entries, key=lambda item: item["archive_path"])
        chosen = entries[0]
        days = _days(chosen)
        if not days:
            raise ValueError(f"来源文件没有结算日期：{chosen['archive_path']}")
        if days[-1] == date.max:
            raise ValueError("海南原件的次日到件时间超出可表示范围")
        explicit_availability = "available_at" in chosen
        batches = chosen.get("selected_batches", {})
        if chosen["kind"] == "portfolio-history" and not explicit_availability:
            raise ValueError("组合历史补件须登记实际到件时间")
        if not isinstance(batches, dict) or (batches and (
                chosen["kind"] != "portfolio-history"
                or not batches.keys() <= {d.isoformat() for d in days}
                or not all(isinstance(v, str) and v.strip() for v in batches.values()))):
            raise ValueError("组合历史补件的指定结算批次无效")
        if explicit_availability:
            available = datetime.fromisoformat(chosen["available_at"])
            if available.utcoffset() is None:
                raise ValueError("海南原件的登记到件时间须带时区")
            availability_basis = chosen.get("availability_basis") or "按清单登记的到件时间"
        else:
            available = datetime.combine(days[-1] + timedelta(days=1), time(10), LOCAL)
            availability_basis = AVAILABILITY_BASIS
        plan.append({
            "sha256": digest,
            "kind": chosen["kind"],
            "archive_path": chosen["archive_path"],
            "primary_sheet": chosen["primary_sheet"],
            "dates": [day.isoformat() for day in days],
            "date_from": days[0],
            "date_to": days[-1],
            "available_at": available,
            "availability_basis": availability_basis,
            "explicit_availability": explicit_availability,
            "confirmation_status": chosen.get("confirmation_status") or {},
            "quality": chosen.get("quality") or {},
            "selected_batches": batches,
            "alternate_paths": [item["archive_path"] for item in entries[1:]],
        })
    if not plan:
        raise ValueError("海南原件清单没有可载入的结算文件")
    plan.sort(key=lambda item: (item["available_at"],
                                KIND_RANK.get(item["kind"], 9), item["archive_path"]))
    for revision, item in enumerate(plan, 1):
        item["revision"] = revision
    return manifest, plan


def _fingerprint(plan):
    files = []
    for item in plan:
        saved = {**{key: item[key] for key in ("revision", "sha256", "kind", "archive_path", "dates", "alternate_paths")},
                 **{key: item[key].isoformat() for key in ("available_at", "date_from", "date_to")}}
        if item["explicit_availability"]:
            saved["availability_basis"] = item["availability_basis"]
        if item.get("selected_batches"):
            saved["selected_batches"] = item["selected_batches"]
        files.append(saved)
    return fingerprint({"semantics": SEMANTICS, "files": files})


def _workbook_bytes(archive_dir, item):
    path = (Path(archive_dir) / item["archive_path"]).resolve()
    if not path.is_relative_to(Path(archive_dir).resolve()) or path.suffix.lower() not in {".xls", ".xlsx"}:
        raise ValueError(f"海南原件路径不合法：{item['archive_path']}")
    try:
        content = path.read_bytes()
    except FileNotFoundError as error:
        raise ValueError(f"海南原件未找到：{item['archive_path']}") from error
    if sha256(content).hexdigest() != item["sha256"]:
        raise ValueError(f"海南原件指纹与清单不符：{item['archive_path']}")

    return content, path.suffix.lower()


def _file_rows(archive_dir, item):
    content, suffix = _workbook_bytes(archive_dir, item)
    allowed = set(item["dates"])
    rows = []
    keys = set()
    incomplete = 0
    mismatched = 0
    selected = item.get("selected_batches", {})
    batches = {}
    excluded = 0
    for record in workbook.readings(content, suffix, item["primary_sheet"], decimal=True):
        day, row_number = record["reading_date"], record["source_row"]
        if day.isoformat() not in allowed:
            raise ValueError(f"原件日期超出清单范围：{item['archive_path']} 第 {row_number} 行 {day}")
        # A declared batch covers a whole day. Never fill withdrawn meters from an earlier batch.
        batch = record["batch"].strip()
        if day.isoformat() in selected and batch != selected[day.isoformat()]:
            excluded += 1
            continue
        if item["kind"] == "portfolio-history" and batches.setdefault(day, batch) != batch:
            raise ValueError(f"组合历史补件 {day} 有多个结算批次，请在清单指定当日批次")
        user, account, meter = (record[k].strip() for k in ("user_code", "account", "meter"))
        if not (user and account and meter):
            raise ValueError(f"原件缺用户或计量点：{item['archive_path']} 第 {row_number} 行")
        key = (day, user, account, meter)
        if key in keys:
            raise ValueError(f"同一原件出现重复计量点：{item['archive_path']} 第 {row_number} 行 {key}")
        keys.add(key)
        amounts, daily = record["hours"], record["daily_raw"]
        if daily is None or None in amounts:
            incomplete += 1
        elif daily != Decimal(exact_sum(amounts)):
            mismatched += 1
        rows.append({"reading_date": day, "user_code": user, "account": account, "meter": meter,
                     "status": record["status"].strip(), "settlement_batch": batch or None,
                     "user_name": record["user_name"].strip() or None, "meter_name": record["meter_name"].strip() or None,
                     "daily_amount": daily, "amounts": amounts, "source_file": item["archive_path"], "source_row": row_number})
    if {row["reading_date"].isoformat() for row in rows} != allowed:
        raise ValueError(f"原件实有日期与清单覆盖范围不符：{item['archive_path']}")
    expected = item["quality"].get("rows")
    if expected is not None and expected != len(rows) + excluded:
        raise ValueError(f"原件行数与清单不符：{item['archive_path']}，清单 {expected}，实际 {len(rows) + excluded}")
    item["checks"] = {
        "rows": len(rows),
        "incomplete_curves": incomplete,
        "daily_sum_mismatches": mismatched,
        "duplicate_keys": 0,
        "dates": sorted(allowed),
    }
    if selected:
        if excluded != item["quality"].get("excluded_batch_rows"):
            raise ValueError("结算批次排除行数与清单不符")
        item["checks"].update(selected_batches=selected, excluded_batch_rows=excluded)
    if item["kind"] == "customer-history" and len({row["user_code"] for row in rows}) != 1:
        raise ValueError(f"客户历史补件应为单个电力用户：{item['archive_path']}")
    return rows


def _merge_portfolio_history(connection, rows, revision):
    """Allow exact restatements of individual supplements, preserving all other user-days."""
    incoming = {}
    for r in rows:
        incoming.setdefault((r["reading_date"], r["user_code"]), {})[r["account"], r["meter"]] = (
            r["daily_amount"], r["amounts"], r["settlement_batch"])
    previous = {}
    for day, user, account, meter, total, hours, batch, kind in connection.execute("""
        SELECT reading_date, user_code, account, meter, daily_amount, amounts, settlement_batch, f.kind
        FROM meter_day_versions m JOIN archive_files f ON f.revision = m.first_revision
        WHERE reading_date = ANY(%s) AND user_code = ANY(%s) AND next_revision IS NULL
    """, (sorted({d for d, _ in incoming}), sorted({u for _, u in incoming}))):
        if (day, user) in incoming:
            if kind != "customer-history":
                raise ValueError(f"组合历史补件与已有实绩重叠：{user} {day}")
            previous.setdefault((day, user), {})[account, meter] = (total, hours, batch)
    for (day, user), meters in previous.items():
        if meters != incoming[day, user]:
            raise ValueError(f"组合历史补件与客户原件不一致：{user} {day}")
        connection.execute("""
            UPDATE meter_day_versions SET next_revision = %s
            WHERE reading_date = %s AND user_code = %s AND next_revision IS NULL
        """, (revision, day, user))


_COMPLETE_METER = """
    daily_amount IS NOT NULL AND daily_amount <> ALL ('{NaN,Infinity,-Infinity}'::numeric[])
    AND cardinality(amounts) = 24 AND array_position(amounts, NULL) IS NULL
    AND NOT amounts && '{NaN,Infinity,-Infinity}'::numeric[]
"""


def _index_coverage(connection):
    # The import lock and the same transaction guard facts and their derived counts.
    revisions = [row[0] for row in connection.execute("""
        SELECT revision FROM archive_files f WHERE NOT EXISTS
            (SELECT 1 FROM archive_day_coverage c WHERE c.revision = f.revision)
    """)]
    if revisions:
        connection.execute(f"""
            INSERT INTO archive_day_coverage (revision, reading_date, covered_users)
            SELECT first_revision, reading_date, count(*) FILTER (WHERE complete) FROM (
                SELECT first_revision, reading_date, user_code, bool_and({_COMPLETE_METER}) AS complete
                FROM meter_day_versions WHERE first_revision = ANY(%s)
                GROUP BY first_revision, reading_date, user_code
            ) users GROUP BY first_revision, reading_date
        """, (revisions,))


def verify_archive(connection, root):
    archive = root / "settlements"
    manifest, plan = _plan(archive)
    saved = connection.execute("SELECT fingerprint, manifest FROM hn_settlement.archive_import").fetchone()
    if saved != (_fingerprint(plan), manifest):
        raise ValueError("海南原件清单与数据库修订不一致")
    expected = connection.execute("""
        SELECT revision, archive_path, sha256 FROM hn_settlement.archive_files ORDER BY revision
    """).fetchall()
    if expected != [(row["revision"], row["archive_path"], row["sha256"]) for row in plan]:
        raise ValueError("海南结算修订与原件登记不一致")
    for entry in manifest["entries"]:
        _workbook_bytes(archive, entry)
    if (root / "weather").exists():
        from .weather_archive import verify_coverage

        verify_coverage(root / "weather")
    return len(plan)


def load_archive(dsn, directory):
    return import_archive(dsn, directory)


def import_archive(dsn, archive_dir=None):
    """Publish the retained Hainan archive once, idempotently."""
    root = Path(archive_dir or ARCHIVE)
    manifest, plan = _plan(root)
    fingerprint = _fingerprint(plan)
    with psycopg.connect(dsn) as connection:
        connection.execute("SELECT pg_advisory_xact_lock(hashtext('hn_settlement.archive_import'))")
        ensure(connection, "hn_settlement.archive_import", required=("hn_settlement.archive_day_coverage",))
        connection.execute("SET LOCAL search_path TO hn_settlement, pg_catalog")
        previous = connection.execute("SELECT fingerprint FROM archive_import").fetchone()
        existing = connection.execute("SELECT count(*) FROM archive_files").fetchone()[0]
        if previous and (existing > len(plan) or _fingerprint(plan[:existing]) != previous[0]):
            raise ValueError("本库已有其他海南归档底稿，请先核对修订依据")
        if not previous:
            semantics_id = "HN_C_" + fingerprint[:16]
            earliest = min(item["available_at"] for item in plan)
            connection.execute("""
                INSERT INTO semantics_confirmations
                    (confirmation_id, version, status, confirmation_status, imported_at, unit, measure_type,
                     interval_semantics, time_zone_status, availability_status, statement, details)
                VALUES (%s,%s,'APPLIED',%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """, (
                semantics_id, SEMANTICS["version"], SEMANTICS["confirmation_status"], earliest,
                SEMANTICS["unit"], SEMANTICS["measure_type"], SEMANTICS["interval_semantics"],
                SEMANTICS["time_zone_status"], SEMANTICS["availability_status"], SEMANTICS["statement"],
                Jsonb({**SEMANTICS, "inferred_at": datetime.now(timezone.utc).isoformat(),
                       "pending": ["unit", "interval_endpoints", "time_zone", "confirm_status_meaning"]}),
            ))

        for item in plan[existing:]:
            rows = _file_rows(root, item)
            connection.execute("""
                INSERT INTO archive_files
                    (revision, sha256, kind, archive_path, primary_sheet, dates, date_from, date_to,
                     available_at, availability_basis, confirmation_status, quality, checks, row_count,
                     alternate_paths)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """, (
                item["revision"], item["sha256"], item["kind"], item["archive_path"],
                item["primary_sheet"], Jsonb(item["dates"]), item["date_from"], item["date_to"],
                item["available_at"], item["availability_basis"], Jsonb(item["confirmation_status"]),
                Jsonb(item["quality"]), Jsonb(item["checks"]), len(rows),
                Jsonb(item["alternate_paths"]),
            ))
            if item["kind"] == "portfolio-history":
                _merge_portfolio_history(connection, rows, item["revision"])
            elif item["kind"] == "customer-history":
                codes = sorted({row["user_code"] for row in rows})
                conflict = connection.execute("""
                    SELECT reading_date, user_code FROM meter_day_versions
                    WHERE user_code = ANY(%s) AND reading_date = ANY(%s::date[])
                    ORDER BY reading_date, user_code LIMIT 1
                """, (codes, sorted({row["reading_date"] for row in rows}))).fetchone()
                if conflict:
                    raise ValueError(
                        f"客户历史补件与已有实绩重叠：{conflict[1]} {conflict[0].isoformat()}"
                    )
            else:
                connection.execute("""
                    UPDATE meter_day_versions SET next_revision = %s
                    WHERE reading_date = ANY(%s::date[]) AND next_revision IS NULL
                """, (item["revision"], item["dates"]))
            with connection.cursor().copy("""
                COPY meter_day_versions (reading_date, user_code, account, meter, status, settlement_batch,
                    user_name, meter_name, daily_amount, amounts, source_file, source_row, first_revision)
                FROM STDIN
            """) as target:
                for row in rows:
                    target.write_row((row["reading_date"], row["user_code"], row["account"], row["meter"],
                                      row["status"], row["settlement_batch"], row["user_name"], row["meter_name"],
                                      row["daily_amount"], row["amounts"], row["source_file"], row["source_row"],
                                      item["revision"]))

        _index_coverage(connection)
        counts = connection.execute("""
            SELECT count(*), coalesce(sum(row_count), 0),
                   (SELECT count(DISTINCT day) FROM archive_files, jsonb_array_elements_text(dates) day)
            FROM archive_files
        """).fetchone()
        result = {"status": "unchanged", "revisions": counts[0], "rows": counts[1], "dates": counts[2]}
        if not previous or previous[0] != fingerprint:
            connection.execute("""
                INSERT INTO archive_import (singleton, fingerprint, manifest) VALUES (true, %s, %s)
                ON CONFLICT (singleton) DO UPDATE SET fingerprint = excluded.fingerprint, manifest = excluded.manifest
            """, (fingerprint, Jsonb(manifest)))
            result.update(status="imported", fingerprint=fingerprint)
        return result


def official_semantics(source):
    supported = source.get("unit") == "MWh" and source.get("interval_semantics") == "HOUR_STARTING"
    return supported and all(source.get(field) == "CONFIRMED" for field in (
        "unit_status", "interval_status", "source_timezone_status", "availability_status",
    ))


def _semantics(cursor, cutoff):
    row = cursor.execute("""
        SELECT confirmation_id, version, status, confirmation_status, imported_at, unit, measure_type,
               interval_semantics, time_zone_status, availability_status, statement, details
        FROM semantics_confirmations
        WHERE imported_at <= %s AND status IN ('APPLIED', 'SUPERSEDED')
        ORDER BY imported_at DESC, confirmation_id DESC LIMIT 1
    """, (cutoff,)).fetchone()
    if row is None:
        raise SettlementSemanticsUnavailable("海南结算缺少口径确认记录")
    return row


def _snapshot(connection, revision, *, cutoff=None):
    cursor = connection.cursor(row_factory=dict_row)
    item = cursor.execute("""
        SELECT af.revision, af.sha256, af.available_at, af.availability_basis,
               (SELECT min(date_from) FROM archive_files WHERE revision <= af.revision) AS date_from,
               (SELECT max(date_to) FROM archive_files WHERE revision <= af.revision) AS date_to
        FROM archive_files af WHERE af.revision = %s
    """, (revision,)).fetchone()
    if item is None:
        raise SettlementRevisionNotFound("未知海南结算修订号")
    semantics = _semantics(cursor, cutoff if cutoff is not None else item["available_at"])
    return {
        "revision": item["revision"],
        "snapshot_id": _snapshot_id(item["revision"], item["sha256"]),
        "available_at": item["available_at"].isoformat(),
        "availability_basis": item["availability_basis"],
        "unit": semantics["unit"],
        "unit_status": semantics["confirmation_status"],
        "meter_scope": METER_SCOPE,
        "semantics_id": semantics["confirmation_id"],
        "semantics_version": semantics["version"],
        "semantics_available_at": semantics["imported_at"].isoformat(),
        "semantics_status": "APPLIED",  # Effective at the requested time, including a since-superseded version.
        "semantics_statement": semantics["statement"],
        "source_timezone_status": semantics["time_zone_status"],
        "display_timezone": LOCAL.key,
        "interval_semantics": semantics["interval_semantics"],
        "interval_status": semantics["confirmation_status"],
        "availability_status": semantics["availability_status"],
        "date_from": item["date_from"].isoformat(),
        "date_to": item["date_to"].isoformat(),
        "semantics_details": semantics["details"],
    }


def replay_source(connection, cutoff, revision, *, original=None):
    return imported_source(connection, cutoff, revision)


def frozen_hourly_curves(connection, batches, cutoff, codes):
    """Read the forecast's pinned user days for a like-for-like load comparison."""
    days = forecast_load.readings(connection, batches, cutoff, codes)
    return {day: {code: row["amounts"] for code, row in rows.items()} for day, rows in days.items()}


def frozen_source_id(connection, snapshot, cutoff):
    frozen = snapshot.get("input") or {}
    if not connection.execute("SELECT to_regclass('hn_settlement.archive_files') AS name").fetchone()["name"]:
        return None
    try:
        source = _snapshot(connection, snapshot["settlement_revision"], cutoff=cutoff)
    except ValueError:
        return None
    if datetime.fromisoformat(source["available_at"]) > cutoff or any(
        frozen.get(key) not in (None, source.get(key))
        for key in ("snapshot_id", "semantics_id", "semantics_version", "meter_scope", "unit", "interval_semantics")
    ):
        return None
    return source["snapshot_id"]


RECEIPT_TIMES = """
    SELECT imported_at AS t FROM hn_settlement.archive_files
    WHERE imported_at BETWEEN %s AND %s
    UNION SELECT imported_at FROM hn_settlement.semantics_confirmations
    WHERE imported_at BETWEEN %s AND %s
"""


def imported_source(connection, cutoff, revision=None):
    """A revision includes its entire prefix. Every workbook must have reached this database."""
    if cutoff.utcoffset() is None:
        raise ValueError("资料截止时间须带时区")
    item = connection.cursor(row_factory=dict_row).execute("""
        SELECT revision, received FROM (
            SELECT revision, max(imported_at) OVER (ORDER BY revision) AS received
            FROM hn_settlement.archive_files
        ) snapshots
        WHERE received <= %s AND (%s::int IS NULL OR revision = %s)
        ORDER BY revision DESC LIMIT 1
    """, (cutoff, revision, revision)).fetchone()
    if item is None:
        if revision is not None:
            raise ValueError("预测截止时海南指定结算修订尚未完整入库")
        return None
    source = _snapshot(connection, item["revision"], cutoff=cutoff)
    return {**source, "available_at": item["received"].isoformat(),
            "availability_basis": "海南结算修订及以前各批次实际入库时间的最大值"}


def cutoff_source(connection, cutoff):
    """The latest revision whose inferred availability is not after the cutoff."""
    if cutoff.utcoffset() is None:
        raise ValueError("资料截止时间须带时区")
    cursor = connection.cursor(row_factory=dict_row)
    item = cursor.execute("""
        SELECT revision FROM archive_files WHERE available_at <= %s
        ORDER BY available_at DESC, revision DESC LIMIT 1
    """, (cutoff,)).fetchone()
    if item is None:
        raise SettlementRevisionNotFound("资料截止时尚无可用的海南结算版本")
    return _snapshot(connection, item["revision"], cutoff=cutoff)


_EFFECTIVE_METERS = """
    FROM meter_day_versions
    WHERE reading_date BETWEEN %(start)s AND %(day)s
      AND first_revision <= %(r)s AND (next_revision IS NULL OR next_revision > %(r)s)
      AND (%(codes)s::text[] IS NULL OR user_code = ANY(%(codes)s))
"""


def monitor_readings(conn, context, reference_dates, reference_count, identity=None):
    """Resolve each point and its most recent comparable days in the same revision."""
    return conn.execute(f"""
        SELECT m.user_code, m.user_name, m.account, m.meter, m.meter_name, 'VALID' AS record_status,
               m.daily_amount, m.amounts, m.status, m.source_file, m.source_row,
               f.sha256 AS source_sha256, f.primary_sheet AS source_sheet,
               refs.dates AS reference_dates, refs.totals AS reference_totals
        FROM meter_day_versions m JOIN archive_files f ON f.revision = m.first_revision
        CROSS JOIN LATERAL (
            SELECT array_agg(reading_date ORDER BY reading_date DESC) AS dates,
                   array_agg(daily_amount ORDER BY reading_date DESC) AS totals
            FROM (
                SELECT reading_date, daily_amount FROM meter_day_versions h
                WHERE (h.user_code, h.account, h.meter) = (m.user_code, m.account, m.meter)
                  AND h.reading_date = ANY(%(dates)s::date[])
                  AND h.first_revision <= %(r)s AND (h.next_revision IS NULL OR h.next_revision > %(r)s)
                  AND {_COMPLETE_METER}
                  AND daily_amount = (SELECT sum(v) FROM unnest(amounts) v)
                ORDER BY reading_date DESC LIMIT %(count)s
            ) eligible
        ) refs
        WHERE m.reading_date = %(day)s
          AND m.first_revision <= %(r)s AND (m.next_revision IS NULL OR m.next_revision > %(r)s)
          AND (%(user)s::text IS NULL OR (m.user_code, m.account, m.meter) = (%(user)s, %(account)s, %(meter)s))
    """, {"day": context["date"], "r": context["revision"], "dates": reference_dates, "count": reference_count,
          **dict(zip(("user", "account", "meter"), identity or (None, None, None), strict=True))}).fetchall()


def monitor_evidence(conn, context, row):
    curves = [(r["reading_date"], r["amounts"]) for r in conn.execute("""
        SELECT reading_date, amounts FROM meter_day_versions
        WHERE (user_code, account, meter) = (%(user_code)s, %(account)s, %(meter)s)
          AND reading_date = ANY(%(reference_dates)s::date[]) AND first_revision <= %(r)s
          AND (next_revision IS NULL OR next_revision > %(r)s)
        ORDER BY reading_date DESC
    """, {**row, "r": context["revision"]})]
    source = {"file": row["source_file"], "row": row["source_row"], "recorded_row": row["source_row"],
              "sheet": row["source_sheet"], "sha256": row["source_sha256"], "evidence": "original"}
    return curves, [source]


def _meter_sum(column):
    # A user-hour is missing if even one contributing meter is missing.
    return f"CASE WHEN count({column}) = count(*) THEN sum({column}) END"


# Group once per user-day. The ordered limit applies to whole users and the cursor
# excludes all meters of the previous user before any of their 24 cells are read.
_HOUR_SUMS = ", ".join(_meter_sum(f"amounts[{i}]") for i in range(1, len(HOURS) + 1))
_SOURCE_FIELDS = ("file", "row", "account", "meter", "user_name", "meter_name", "status", "mwh")
_INTERVAL_SOURCES = """, jsonb_agg(jsonb_build_array(
        source_file, source_row, account, meter, user_name, meter_name, status, CASE WHEN amounts[%(index)s] NOT IN
            ('NaN'::numeric, 'Infinity'::numeric, '-Infinity'::numeric) THEN amounts[%(index)s]::text END
    ) ORDER BY account, meter) AS sources"""
_AGGREGATE = f"""
    SELECT reading_date, user_code COLLATE "C" AS user_code, count(*) AS meter_count,
           {_meter_sum("daily_amount")} AS daily_amount, ARRAY[{_HOUR_SUMS}] AS amounts {{sources}}
    {_EFFECTIVE_METERS}
      AND (%(dates)s::date[] IS NULL OR reading_date = ANY(%(dates)s))
      AND (%(user)s::text IS NULL OR user_code = %(user)s)
      AND (%(after_day)s::date IS NULL OR (reading_date, user_code COLLATE "C") >
                                         (%(after_day)s::date, %(after_code)s::text COLLATE "C"))
    GROUP BY 1, 2 ORDER BY 1, 2 LIMIT %(limit)s
"""


_ACCOUNT_AGGREGATE = f"""
    SELECT reading_date, user_code COLLATE "C" AS user_code, account, count(*) AS meter_count,
           {_meter_sum("daily_amount")} AS daily_amount, ARRAY[{_HOUR_SUMS}] AS amounts
    {_EFFECTIVE_METERS}
      AND (%(dates)s::date[] IS NULL OR reading_date = ANY(%(dates)s))
      AND (%(user)s::text IS NULL OR user_code = %(user)s)
    GROUP BY 1, 2, 3 ORDER BY 1, 2, 3
"""


def _account_days(connection, delivery_date, revision, *, start_date=None, user_codes=None,
                  dates=None, user_code=None):
    """Account-level daily rollup used only where city attribution follows 户号."""
    cursor = connection.cursor(row_factory=dict_row)
    rows = cursor.execute(_ACCOUNT_AGGREGATE, {
        "start": start_date or delivery_date, "day": delivery_date, "r": revision,
        "codes": user_codes, "dates": dates, "user": user_code,
    }).fetchall()
    return _normalize_days(rows)


def _normalize_days(rows, hour=None):
    """Apply the same completeness rules to account and user aggregates."""
    for row in rows:
        if hour is not None:
            row["sources"] = [dict(zip(_SOURCE_FIELDS, source, strict=True)) for source in row["sources"]]
        row["amounts"] = [v if v is not None and v.is_finite() else None for v in row["amounts"]]
        daily = row["daily_amount"]
        complete = daily is not None and daily.is_finite() and None not in row["amounts"]
        row["record_status"] = "VALID" if complete else "PARTIAL"
        if not complete:
            row["daily_amount"] = None
    return rows


def _user_days(connection, delivery_date, revision, hour=None, user_code=None, *,
               start_date=None, user_codes=None, dates=None, after=None, limit=None):
    cursor = connection.cursor(row_factory=dict_row)
    start = start_date or delivery_date
    query = _AGGREGATE.format(sources="" if hour is None else _INTERVAL_SOURCES)
    rows = cursor.execute(query, {
        "start": max(start, after[0]) if after else start, "day": delivery_date, "r": revision,
        "codes": user_codes, "dates": dates, "user": user_code, "after_day": after[0] if after else None,
        "after_code": after[1] if after else None, "limit": limit, "index": hour + 1 if hour is not None else None,
    }).fetchall()
    return _normalize_days(rows, hour)


_USER_COMPLETENESS = f"""
    SELECT reading_date, user_code, bool_and({_COMPLETE_METER}) AS complete
    {_EFFECTIVE_METERS}
      AND reading_date < %(before)s
    GROUP BY reading_date, user_code
"""


def _day_coverage(connection, revision, first, last, before, user_codes, *, include_received=False):
    params = {"start": first, "day": last, "r": revision, "before": before, "codes": user_codes}
    with connection.cursor(row_factory=dict_row) as cursor:
        if not include_received and user_codes is None and cursor.execute(
            "SELECT to_regclass('hn_settlement.archive_day_coverage') AS indexed"
        ).fetchone()["indexed"]:
            return cursor.execute(f"""
                WITH files AS (
                    SELECT c.revision, c.reading_date, c.covered_users, f.kind
                    FROM archive_day_coverage c JOIN archive_files f USING (revision)
                    WHERE c.revision <= %(r)s
                      AND c.reading_date BETWEEN %(start)s AND %(day)s AND c.reading_date < %(before)s
                ), base AS (
                    SELECT DISTINCT ON (reading_date) reading_date, covered_users
                    FROM files WHERE kind <> ALL(%(additive_kinds)s::text[])
                    ORDER BY reading_date, revision DESC
                ), additive_users AS (
                    SELECT m.reading_date, m.user_code, bool_and({_COMPLETE_METER}) AS complete
                    FROM meter_day_versions m JOIN archive_files f ON f.revision = m.first_revision
                    WHERE f.kind = ANY(%(additive_kinds)s::text[]) AND m.first_revision <= %(r)s
                      AND (m.next_revision IS NULL OR m.next_revision > %(r)s)
                      AND m.reading_date BETWEEN %(start)s AND %(day)s AND m.reading_date < %(before)s
                    GROUP BY m.reading_date, m.user_code
                ), additive AS (
                    SELECT reading_date, count(*) FILTER (WHERE complete) AS covered_users
                    FROM additive_users GROUP BY reading_date
                ), dates AS (
                    SELECT reading_date FROM base UNION SELECT reading_date FROM additive
                )
                SELECT dates.reading_date,
                       coalesce(base.covered_users, 0) + coalesce(additive.covered_users, 0) AS covered_users
                FROM dates
                LEFT JOIN base USING (reading_date)
                LEFT JOIN additive USING (reading_date)
                ORDER BY dates.reading_date DESC
            """, {**params, "additive_kinds": sorted(forecast_load.ADDITIVE_KINDS)}).fetchall()
        return cursor.execute(f"""
            SELECT reading_date, count(*) FILTER (WHERE complete) AS covered_users, count(*) AS received_users
            FROM ({_USER_COMPLETENESS}) users GROUP BY reading_date ORDER BY reading_date DESC
        """, params).fetchall()


def reference_day_counts(connection, revision, first, last, before, user_codes, *, include_received=False):
    rows = _day_coverage(connection, revision, first, last, before, user_codes, include_received=include_received)
    return rows if include_received else [{"reading_date": r["reading_date"], "covered_users": r["covered_users"]}
                                          for r in rows if r["covered_users"]]


def complete_curve_users(connection, day, revision):
    with connection.cursor(row_factory=dict_row) as cursor:
        return {row["user_code"] for row in cursor.execute(f"SELECT user_code FROM ({_USER_COMPLETENESS}) users WHERE complete",
                    {"start": day, "day": day, "r": revision, "before": "infinity", "codes": None})}


def _reference_snapshot_id(conn, revision):
    return _snapshot(conn, revision)["snapshot_id"]


def get_catalog(dsn):
    with _read(dsn) as connection:
        return catalog_in_snapshot(connection)


def catalog_in_snapshot(connection):
    exists = connection.execute("SELECT to_regclass('hn_settlement.archive_files') AS name").fetchone()
    if not exists["name"]:
        return {"revisions": [], "latest_date": None}
    cursor = connection.cursor(row_factory=dict_row)
    files = cursor.execute("""
        SELECT f.revision, f.sha256, f.available_at, f.availability_basis, f.date_from, f.date_to,
               max(f.date_to) OVER (ORDER BY f.revision) AS snapshot_date_to,
               f.row_count, f.alternate_paths, s.unit, s.confirmation_status, s.interval_semantics,
               s.time_zone_status, (s.unit IS NOT NULL AND f.available_at <= CURRENT_TIMESTAMP) AS available
        FROM archive_files f LEFT JOIN LATERAL (
            SELECT unit, confirmation_status, interval_semantics, time_zone_status FROM semantics_confirmations
            WHERE imported_at <= f.available_at AND status IN ('APPLIED', 'SUPERSEDED')
            ORDER BY imported_at DESC, confirmation_id DESC LIMIT 1
        ) s ON true ORDER BY f.revision DESC
    """).fetchall()
    revisions = [{
        "revision": item["revision"],
        "snapshot_id": _snapshot_id(item["revision"], item["sha256"]),
        "available_at": item["available_at"].isoformat(),
        "available_for_monitor": item["available"],
        "available_for_reports": item["available"],
        "availability_basis": item["availability_basis"],
        "date_from": item["date_from"].isoformat(),
        "date_to": item["date_to"].isoformat(),
        "snapshot_date_to": item["snapshot_date_to"].isoformat(),
        "row_count": item["row_count"],
        "source_count": 1 + len(item["alternate_paths"] or []),
        "unit": item["unit"],
        "unit_status": item["confirmation_status"],
        "semantics_status": "APPLIED" if item["unit"] is not None else None,
        "interval_semantics": item["interval_semantics"],
        "time_zone_status": item["time_zone_status"],
    } for item in files]
    return {"revisions": revisions, "latest_date": revisions[0]["snapshot_date_to"] if revisions else None}


def name_directory(conn, revision, codes=None):
    """Prefer the most recent named day, retaining unnamed users in the directory."""
    codes = None if codes is None else sorted(set(codes))
    key = ("hn_user_names", revision, codes)
    return projection(conn, key, lambda: conn.execute("""
        WITH latest AS (
            SELECT user_code, COALESCE(max(reading_date) FILTER (WHERE NULLIF(btrim(user_name), '') IS NOT NULL),
                                       max(reading_date)) AS reading_date
            FROM meter_day_versions
            WHERE first_revision <= %(r)s AND (next_revision IS NULL OR next_revision > %(r)s)
              AND (%(codes)s::text[] IS NULL OR user_code = ANY(%(codes)s))
            GROUP BY user_code
        )
        SELECT DISTINCT ON (m.user_code) m.user_code, m.user_name AS company_name
        FROM latest JOIN meter_day_versions m USING (user_code, reading_date)
        WHERE m.first_revision <= %(r)s AND (m.next_revision IS NULL OR m.next_revision > %(r)s)
        ORDER BY m.user_code, (NULLIF(btrim(m.user_name), '') IS NULL), m.account, m.meter
    """, {"r": revision, "codes": codes}).fetchall())


def _names(conn, snapshot, revision, codes):
    return {row["user_code"]: row["company_name"] for row in name_directory(conn, revision, codes)
            if row["company_name"] and row["company_name"].strip(" ")}


def _interval_rows(connection, snapshot, delivery_date, revision, hour, user_code):
    rows = _user_days(connection, delivery_date, revision, hour=hour, user_code=user_code)
    return [interval_reading(row, row["amounts"][hour], row["sources"], meter_count=row["meter_count"])
            for row in rows]


def _arrived_revision(connection, revision):
    row = connection.execute("""
        SELECT revision FROM archive_files
        WHERE available_at <= CURRENT_TIMESTAMP AND (%s::int IS NULL OR revision = %s::int)
        ORDER BY revision DESC LIMIT 1
    """, (revision, revision)).fetchone()
    if row is None:
        raise SettlementRevisionNotFound("所选海南结算修订不存在或尚未到件")
    return row["revision"]


def source_for_day(dsn, day, revision):
    """Prefer the effective portfolio file to an individual customer supplement."""
    with _read(dsn) as connection:
        effective = _arrived_revision(connection, revision)
        row = connection.execute("""
            SELECT f.sha256 FROM meter_day_versions v
            JOIN archive_files f ON f.revision = v.first_revision
            WHERE v.reading_date = %s AND v.first_revision <= %s
              AND (v.next_revision IS NULL OR v.next_revision > %s)
            ORDER BY (f.kind = 'customer-history'), v.first_revision DESC
            LIMIT 1
        """, (day, effective, effective)).fetchone()
    return row["sha256"] if row else None


def report_revision(dsn, market, revision):
    if market != "hainan":
        raise ValueError("当前仅海南市场可读取海南分时实绩")
    if revision is not None and not valid_revision(revision):
        raise ValueError("结算修订号必须是有效的正整数")
    with _read(dsn) as connection:
        return _arrived_revision(connection, revision)


def monitor_batches(connection, revision, cutoff):
    # File-only installations have no platform exports.
    if not connection.execute("SELECT to_regclass('upstream_data.sync_batches') AS name").fetchone()["name"]:
        return {}
    return forecast_load.batches(connection, date.min, cutoff, revision)


def monitor_days(connection, day, revision, *, batches, cutoff, start_date=None, dates=None, user_codes=None):
    """Use a reconciled whole-day export in place of, never on top of, file users."""
    start = start_date or day
    selected = {key: value for key, value in batches.items()
                if start <= (d := date.fromisoformat(key)) <= day and (dates is None or d in dates)}
    rows = _user_days(connection, day, revision, start_date=start, dates=dates, user_codes=user_codes)
    if not selected:
        return rows
    exports = forecast_load.readings(connection, selected, cutoff, user_codes)
    rows = [row for row in rows if row["reading_date"] not in exports]
    rows.extend(row for users in exports.values() for row in users.values())
    return sorted(rows, key=lambda row: (row["reading_date"], row["user_code"]))


def monitor_source(connection, revision, *, include_received_dates=False):
    revision = _arrived_revision(connection, revision)
    return projection(connection, ("hn_monitor_source", revision, include_received_dates),
                      lambda: _monitor_source(connection, revision, include_received_dates))


def _monitor_source(connection, revision, include_received_dates):
    snapshot = _snapshot(connection, revision)
    dates = _day_coverage(connection, revision, snapshot["date_from"], snapshot["date_to"], "infinity", None)
    latest = next((row["reading_date"] for row in dates if row["covered_users"]), None)
    source = {**snapshot, "trial": not official_semantics(snapshot)}
    if include_received_dates:
        source["received_dates"] = [row["reading_date"] for row in dates]
    return source, latest, date.fromisoformat(snapshot["date_to"])
