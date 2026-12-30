"""Read the verified Guangdong settlement archive through versioned user-day facts."""

import csv
import gzip
import hashlib
import json
from functools import partial
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from ...migrations import ensure
from ...amounts import exact_sum
from ...local_db import ROOT, local_connection
from .. import (
    HOURS,
    LOCAL,
    SettlementRevisionNotFound,
    SettlementSemanticsUnavailable,
    frozen_days,
    interval_reading,
    market_store,
    read_snapshot,
    settlement_day,
    settlement_interval,
    user_names,
    valid_revision,
)
from ..history import comparable_day_curves, observed_bounds
from ..projections import projection

TABLES = (
    "archive_snapshots", "settlement_batches", "source_files", "settlement_curve_versions",
    "settlement_day_versions", "semantics_confirmations",
)
DATA = ROOT / "private-data/guangdong"
DAY_TABLE = "settlement_day_versions"
USER_COLUMN = "electricity_user_code"
METER_SCOPE = "settlement_user"
MONITOR_GRANULARITY = "settlement_user"
MONITOR_ID_FIELDS = ("user_code",)
MONITOR_HAS_DAILY_TOTAL = False  # value_sum_raw is calculated during import from the hourly values.
MONITOR_FLAGS = ("missing_hours", "daily_check", "invalid", "negative", "zero", "high", "low")


def _under(root, relative):
    path = (root / relative).resolve()
    if not path.is_relative_to(root):
        raise ValueError("资料路径超出广东保留目录")
    return path


def _verify_digest(path, expected):
    with path.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != expected:
            raise ValueError(f"文件指纹与登记不符：{path.name}")


def _workbook_header(path):
    """Read the actual worksheet header even when Excel declares the used range as A1."""
    from openpyxl import load_workbook
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        if len(book.sheetnames) != 1 or not book.worksheets:
            raise ValueError(f"工作簿须重新核实数据表：{path.name}")
        sheet = book.worksheets[0]
        sheet.reset_dimensions()
        header = next((row for row in sheet.rows if any(c.value is not None for c in row)), ())
        columns = {c.value: c.column_letter for c in header if c.value in HOURS}
        if len(columns) != sum(c.value in HOURS for c in header):
            raise ValueError(f"重复小时列表头：{path.name}")
        if columns.keys() != set(HOURS):
            raise ValueError(f"源表缺少小时列表头：{path.name}")
        return sheet.title, [columns[label] for label in HOURS]
    finally:
        book.close()


def _sources(root, export, manifest):
    path = _under(root, export["文件"])
    with gzip.open(path, "rt", encoding="utf-8", newline="") as data:
        registered = {row["sha256"] for row in csv.DictReader(data)}
    records = []
    inspected = {}
    for entry in manifest["settlement_files"]:
        registered_sha = entry["registered_sha256"]
        if registered_sha not in registered:
            continue
        retained = entry["file"]
        key = (retained["path"], retained["sha256"])
        if key not in inspected:
            file = _under(root, retained["path"])
            _verify_digest(file, retained["sha256"])
            inspected[key] = _workbook_header(file)
        sheet, columns = inspected[key]
        record = None
        if registered_sha == retained["sha256"]:
            evidence = "original"
        elif "重建件" in entry["evidence"] and entry.get("reconciled_hourly_rows", 0) > 0:
            evidence = "reconstructed"
            record = manifest["recovery_record"]
            _verify_digest(_under(root, record["path"]), record["sha256"])
        else:
            raise ValueError("来源登记与保留件哈希不符，缺少重建对账依据")
        records.append((registered_sha, retained["path"], retained["sha256"], evidence, sheet,
                        columns, record["path"] if record else None, entry.get("reconciled_hourly_rows")))
    return records


def _verify_csv(root, table, export, connection):
    """Hash the decompressed bytes. With a connection these same bytes go into COPY."""
    path = _under(root, export["文件"])
    digest = hashlib.sha256()
    with gzip.open(path, "rb") as data:
        header = data.readline()
        fields = next(csv.reader([header.decode("utf-8")]))
        if fields != list(export["字段"]):
            raise ValueError(f"导出字段与清单不符：{table}")
        digest.update(header)
        if connection is None:
            for block in iter(lambda: data.read(1024 * 1024), b""):
                digest.update(block)
        else:
            command = sql.SQL("COPY {} ({}) FROM STDIN WITH (FORMAT CSV, HEADER TRUE)").format(
                sql.Identifier(table), sql.SQL(", ").join(map(sql.Identifier, fields))
            )
            with connection.cursor() as cursor:
                with cursor.copy(command) as target:
                    target.write(header)
                    for block in iter(lambda: data.read(1024 * 1024), b""):
                        digest.update(block)
                        target.write(block)
                if cursor.rowcount != export["行数"]:
                    raise ValueError(f"导出行数与清单不符：{table}")
    if digest.hexdigest() != export["解压后SHA256"]:
        raise ValueError(f"解压后 CSV 指纹与清单不符：{table}")


def _check_versions(connection):
    for table in ("settlement_day_versions", "settlement_curve_versions"):
        overlap = sql.SQL("""
            SELECT 1 FROM (
                SELECT next_revision, lead(first_revision) OVER (
                    PARTITION BY reading_date, electricity_user_code ORDER BY first_revision
                ) AS following FROM {}
            ) s WHERE following IS NOT NULL AND (next_revision IS NULL OR next_revision > following)
            LIMIT 1
        """).format(sql.Identifier(table))
        if connection.execute(overlap).fetchone():
            raise ValueError(f"用户日修订有效期重叠：{table}")
    semantics = connection.execute("""
        SELECT unit, measure_type, interval_semantics
        FROM semantics_confirmations WHERE status = 'APPLIED'
    """).fetchall()
    if semantics != [("MWh", "ENERGY", "HOUR_STARTING")]:
        raise ValueError("结算源表的时段或单位口径需要重新核实")


def _import_user_names(connection, root, export):
    previous = connection.execute("SELECT source_sha256 FROM user_name_import").fetchone()
    if previous:
        if previous[0] != export["解压后SHA256"]:
            raise ValueError("用户名称档案已变更，请核对快照版本")
        _verify_csv(root, "user_profiles", export, None)
        return
    # Read the source with the same row count and digest checks as the settlement files.
    # Only the three display fields are retained in the business database.
    fields = sql.SQL(", ").join(sql.SQL("{} text").format(sql.Identifier(field)) for field in export["字段"])
    connection.execute(sql.SQL("CREATE TEMP TABLE user_profiles ({}) ON COMMIT DROP").format(fields))
    _verify_csv(root, "user_profiles", export, connection)
    connection.execute("""
        INSERT INTO settlement_user_names (snapshot_id, user_code, company_name)
        SELECT snapshot_id, electricity_user_code, company_name FROM user_profiles
        WHERE NULLIF(btrim(company_name), '') IS NOT NULL
    """)
    connection.execute("INSERT INTO user_name_import VALUES (true, %s)", (export["解压后SHA256"],))


def _import_profile_releases(connection, root):
    manifest = root / "users/releases/manifest.json"
    if not manifest.is_file():
        return
    exports = {entry["文件"]: entry for entry in json.loads(manifest.read_text(encoding="utf-8"))["数据表"]}
    for table in ("profile_releases", "profile_entries"):
        staged = "incoming_" + table
        target, incoming = sql.Identifier(table), sql.Identifier(staged)
        connection.execute(sql.SQL("CREATE TEMP TABLE {} (LIKE {} INCLUDING INDEXES) ON COMMIT DROP").format(incoming, target))
        _verify_csv(root, staged, exports[f"users/releases/{table}.csv.gz"], connection)
        connection.execute(sql.SQL("INSERT INTO {} SELECT * FROM {} ON CONFLICT DO NOTHING").format(target, incoming))
        changed = connection.execute(sql.SQL("SELECT * FROM {} EXCEPT SELECT * FROM {} LIMIT 1").format(incoming, target)).fetchone()
        if changed:
            raise ValueError("旧库已发布用户档案的内容冲突，请核对发布版本")
    if connection.execute("""
        SELECT r.release_id FROM profile_releases r LEFT JOIN profile_entries e USING (release_id)
        GROUP BY r.release_id HAVING count(e.electricity_user_code) <> r.entry_count LIMIT 1
    """).fetchone():
        raise ValueError("旧库发布的用户档案户数与明细不一致")


def verify_archive(connection, root):
    """Check the retained (including reconstructed) originals and the exact imported exports."""
    manifest = json.loads((root / "资料保留清单.json").read_text(encoding="utf-8"))
    exports = json.loads((root / "数据库导出清单.json").read_text(encoding="utf-8"))["数据表"]
    imported = connection.execute("SELECT exports FROM gd_settlement.archive_import").fetchone()
    latest = connection.execute(
        "SELECT snapshot_id FROM gd_settlement.settlement_batches ORDER BY revision DESC LIMIT 1"
    ).fetchone()
    by_path = {e["文件"]: e for e in exports}
    if not latest or latest[0] != manifest["current_snapshot"] or not imported or imported[0] != {
        name: by_path[f"settlements/database/{name}.csv.gz"] for name in TABLES
    }:
        raise ValueError("广东导出清单与数据库修订不一致")
    for entry in exports:
        _verify_csv(root, entry["文件"], entry, None)
    retained = _sources(root, imported[0]["source_files"], manifest)
    expected = connection.execute("""
        SELECT registered_sha256, retained_file, retained_sha256 FROM gd_settlement.retained_files
    """).fetchall()
    if sorted(expected) != sorted(row[:3] for row in retained):
        raise ValueError("广东原件与数据库登记不一致")
    for entry in manifest.get("additional_retained_input_files", []):
        _verify_digest(_under(root, entry["path"]), entry["sha256"])
    return len(retained)


def load_archive(dsn, directory):
    return import_exports(dsn, directory)


def import_exports(dsn: str, data_dir: Path) -> dict:
    """Publish the frozen historical archive once. Changed history needs a new revision path."""
    root = Path(data_dir).resolve()
    manifest = json.loads((root / "资料保留清单.json").read_text(encoding="utf-8"))
    all_exports = json.loads((root / "数据库导出清单.json").read_text(encoding="utf-8"))["数据表"]
    by_path = {entry["文件"]: entry for entry in all_exports}
    exports = {name: by_path[f"settlements/database/{name}.csv.gz"] for name in TABLES}
    sources = _sources(root, exports["source_files"], manifest)
    payload = json.dumps([exports, sorted(sources)], sort_keys=True).encode()
    fingerprint = hashlib.sha256(payload).hexdigest()
    with psycopg.connect(dsn) as connection:
        connection.execute("SELECT pg_advisory_xact_lock(hashtext('gd_settlement.archive_import'))")
        ensure(connection, "gd_settlement.archive_import", required=(
            "gd_settlement.user_name_import", "gd_settlement.profile_releases", "gd_settlement.profile_entries",
        ))
        connection.execute("SET LOCAL search_path TO gd_settlement, pg_catalog")
        previous = connection.execute("SELECT fingerprint FROM archive_import").fetchone()
        if previous and previous[0] != fingerprint:
            raise ValueError("本库已有其他历史底稿，请先核对修订依据")
        for table, export in exports.items():
            _verify_csv(root, table, export, None if previous else connection)
        if not previous:
            with connection.cursor() as cursor:
                cursor.executemany("INSERT INTO retained_files VALUES (%s,%s,%s,%s,%s,%s,%s,%s)", sources)
            _check_versions(connection)
            connection.execute(
                "INSERT INTO archive_import (singleton,fingerprint,exports) VALUES (true,%s,%s)",
                (fingerprint, Jsonb(exports)),
            )
        if labels := by_path.get("users/database/user_profiles.csv.gz"):
            _import_user_names(connection, root, labels)
        _import_profile_releases(connection, root)
        return {"status": "unchanged" if previous else "imported",
                "revisions": exports["settlement_batches"]["行数"], "registered_files": len(sources)}


_read = partial(read_snapshot, market="guangdong")
get_day = partial(settlement_day, "guangdong")
get_interval = partial(settlement_interval, "guangdong")
get_user_names = partial(user_names, "guangdong")
frozen_reference_days = partial(frozen_days, "guangdong")

def report_revision(dsn, market: str, revision: int | None) -> int:
    if market != "guangdong":
        raise ValueError("当前仅广东已接通日报所需的分时结算实绩")
    if revision is not None and not valid_revision(revision):
        raise ValueError("结算修订号必须是有效的正整数")
    with _read(dsn) as connection:
        result = connection.execute("""
            SELECT revision FROM settlement_batches JOIN archive_snapshots USING (snapshot_id)
            WHERE ingested_at <= CURRENT_TIMESTAMP AND (%s::int IS NULL OR revision = %s::int)
            ORDER BY revision DESC LIMIT 1
        """, (revision, revision)).fetchone()
    if result is None:
        raise SettlementRevisionNotFound("所选结算修订不存在或尚未到件")
    return result["revision"]


def get_catalog(dsn: str) -> dict:
    with _read(dsn) as connection:
        return catalog_in_snapshot(connection)


def catalog_in_snapshot(connection):
    records = connection.execute("""
        SELECT revision, snapshot_id, ingested_at AS available_at,
               COALESCE(ingested_at <= CURRENT_TIMESTAMP, false) AS available_for_reports,
               EXISTS (SELECT 1 FROM semantics_confirmations WHERE status = 'APPLIED') AS available_for_monitor,
               date_from, date_to
        FROM settlement_batches JOIN archive_snapshots USING (snapshot_id) ORDER BY revision DESC
    """).fetchall()
    revisions = [{**r, **{key: r[key].isoformat() if r[key] else None
                          for key in ("available_at", "date_from", "date_to")},
                  "availability_basis": "旧库入库代理"} for r in records]
    return {"revisions": revisions, "latest_date": revisions[0]["date_to"] if revisions else None}


def _names(conn, snapshot, revision, codes):
    rows = conn.execute("""
        SELECT user_code, company_name FROM settlement_user_names
        WHERE snapshot_id = %s AND (%s::text[] IS NULL OR user_code = ANY(%s))
    """, (snapshot["snapshot_id"], codes, codes))
    return {row["user_code"]: row["company_name"] for row in rows}


def semantics_at(cursor, cutoff):
    row = cursor.execute("""
        SELECT confirmation_id AS semantics_id, version AS semantics_version, imported_at,
               unit, measure_type, interval_semantics, time_zone_status
        FROM semantics_confirmations
        WHERE imported_at <= %s AND status IN ('APPLIED', 'SUPERSEDED')
        ORDER BY imported_at DESC, confirmation_id DESC LIMIT 1
    """, (cutoff,)).fetchone()
    if not row or (row["unit"], row["measure_type"], row["interval_semantics"]) != ("MWh", "ENERGY", "HOUR_STARTING"):
        raise SettlementSemanticsUnavailable("截止时缺少已确认的广东小时起始时段与 MWh 口径")
    return row


def replay_source(connection, cutoff, revision, *, original=None):
    return original if original is not None else _snapshot(connection, revision)


def frozen_source_id(connection, snapshot, cutoff):
    frozen = snapshot.get("input") or {}
    if not connection.execute("SELECT to_regclass('gd_settlement.settlement_batches') AS name").fetchone()["name"]:
        return None
    row = connection.execute("""
        SELECT snapshot_id FROM settlement_batches JOIN archive_snapshots USING (snapshot_id)
        WHERE revision = %s AND ingested_at <= %s
    """, (snapshot["settlement_revision"], cutoff)).fetchone()
    if not row or frozen.get("snapshot_id") not in (None, row["snapshot_id"]):
        return None
    if frozen.get("semantics_id") or frozen.get("semantics_version"):
        try:
            semantics = semantics_at(connection, cutoff)
        except ValueError:
            return None
        if frozen.get("meter_scope") not in (None, METER_SCOPE) or any(
            frozen.get(key) not in (None, semantics[key]) for key in ("semantics_id", "semantics_version", "unit", "interval_semantics")
        ):
            return None
    return row["snapshot_id"]


def official_semantics(source):
    # semantics_at validates the source before the candidate can be generated.
    return source.get("meter_scope") == METER_SCOPE


RECEIPT_TIMES = """
    SELECT ingested_at AS t FROM gd_settlement.archive_snapshots
    JOIN gd_settlement.settlement_batches USING (snapshot_id)
    WHERE ingested_at BETWEEN %s AND %s
    UNION SELECT imported_at FROM gd_settlement.semantics_confirmations
    WHERE imported_at BETWEEN %s AND %s
"""


def imported_source(connection, cutoff):
    # The retained Guangdong archive supplies only the original ingestion proxy.
    return cutoff_source(connection, cutoff)


def cutoff_source(connection, cutoff):
    """Resolve the settlement and interval semantics available at a timezone-aware cutoff."""
    if cutoff.utcoffset() is None:
        raise ValueError("资料截止时间须带时区")
    with connection.cursor(row_factory=dict_row) as cursor:
        cursor.execute("SET LOCAL search_path TO gd_settlement, pg_catalog")
        snapshot = cursor.execute("""
            SELECT revision, snapshot_id, ingested_at, date_from, date_to
            FROM settlement_batches JOIN archive_snapshots USING (snapshot_id)
            WHERE ingested_at <= %s ORDER BY revision DESC LIMIT 1
        """, (cutoff,)).fetchone()
        if snapshot is None:
            raise SettlementRevisionNotFound("资料截止时尚无可用的广东结算版本")
        semantics = semantics_at(cursor, cutoff)
    return {
        "revision": snapshot["revision"], "snapshot_id": snapshot["snapshot_id"],
        "available_at": snapshot["ingested_at"].isoformat(),
        "availability_basis": "旧库入库代理",
        "semantics_id": semantics["semantics_id"], "semantics_version": semantics["semantics_version"],
        "semantics_available_at": semantics["imported_at"].isoformat(),
        "source_timezone_status": semantics["time_zone_status"],
        "display_timezone": LOCAL.key, "unit": semantics["unit"], "meter_scope": METER_SCOPE,
        "date_from": snapshot["date_from"], "date_to": snapshot["date_to"],
    }


def _snapshot(connection, revision):
    result = connection.execute("""
        SELECT snapshot_id, ingested_at AS available_at, interval_semantics,
               unit, version AS semantics_version, time_zone_status AS source_timezone_status
        FROM settlement_batches JOIN archive_snapshots USING (snapshot_id)
        CROSS JOIN semantics_confirmations WHERE revision = %s AND status = 'APPLIED'
    """, (revision,)).fetchone()
    if not result:
        raise SettlementRevisionNotFound("未知结算修订号")
    when = result["available_at"]
    return {**result, "meter_scope": METER_SCOPE, "available_at": when.isoformat() if when else None,
            "availability_basis": "旧库入库代理", "display_timezone": "Asia/Shanghai"}


def monitor_source(conn, revision, *, include_received_dates=False):
    if revision is None:
        revision = conn.execute("SELECT max(revision) AS revision FROM settlement_batches").fetchone()["revision"]
    if revision is None:
        raise ValueError("尚无已入库的广东结算版本")
    return projection(conn, ("gd_monitor_source", revision, include_received_dates),
                      lambda: _monitor_source(conn, revision, include_received_dates))


def _monitor_source(conn, revision, include_received_dates):
    snapshot = _snapshot(conn, revision)
    bounds = conn.execute(
        "SELECT date_from, date_to FROM archive_snapshots WHERE snapshot_id = %s", (snapshot["snapshot_id"],)
    ).fetchone()
    # The end of the declared archive range can be later than the latest usable measurement.
    latest = conn.execute("""
        SELECT d.reading_date
        FROM settlement_day_versions d JOIN settlement_curve_versions c
          ON (c.reading_date, c.electricity_user_code) = (d.reading_date, d.electricity_user_code)
        WHERE d.reading_date BETWEEN %(begin)s AND %(end)s AND d.record_status = 'VALID'
          AND d.first_revision <= %(r)s AND (d.next_revision IS NULL OR d.next_revision > %(r)s)
          AND c.first_revision <= %(r)s AND (c.next_revision IS NULL OR c.next_revision > %(r)s)
          AND EXISTS (SELECT FROM unnest(c.amounts) v WHERE v > '-Infinity'::numeric AND v < 'Infinity'::numeric)
        ORDER BY d.reading_date DESC LIMIT 1
    """, {"r": revision, "begin": bounds["date_from"], "end": bounds["date_to"]}).fetchone()
    latest_date = latest["reading_date"] if latest else None
    source = {**snapshot, **bounds, "revision": revision}
    if include_received_dates:
        rows = conn.execute("""
            SELECT DISTINCT reading_date FROM settlement_day_versions
            WHERE first_revision <= %s AND (next_revision IS NULL OR next_revision > %s)
            ORDER BY reading_date DESC
        """, (revision, revision))
        source["received_dates"] = [row["reading_date"] for row in rows]
    return source, latest_date, bounds["date_to"]


def get_retained_file(dsn: str, retained_sha256: str) -> str | None:
    with _read(dsn) as connection:
        row = connection.execute("""
            SELECT retained_file FROM retained_files WHERE retained_sha256 = %s
            ORDER BY retained_file COLLATE "C" LIMIT 1
        """, (retained_sha256,)).fetchone()
    return row["retained_file"] if row else None


def retained_workbook(fingerprint):
    from ..settlement_files import RetainedWorkbook

    relative = get_retained_file(local_connection(), fingerprint)
    if relative is None:
        raise FileNotFoundError("此指纹没有已登记的结算保留件")
    path = (DATA / relative).resolve()
    missing = "结算保留件未定位"
    if not path.is_relative_to((DATA / "settlements/files").resolve()) or not path.is_file():
        raise FileNotFoundError(missing)
    return RetainedWorkbook(path, missing, "本地文件已变化，请重新核对指纹")


_DAY_FILTER = sql.SQL("""
    WHERE d.reading_date BETWEEN %(start)s AND %(day)s
      AND d.first_revision <= %(r)s AND (d.next_revision IS NULL OR d.next_revision > %(r)s)
      AND (%(codes)s::text[] IS NULL OR d.electricity_user_code = ANY(%(codes)s))
""")


_VERSIONED_DAYS_AND_CURVES = sql.SQL("""
    FROM settlement_day_versions d LEFT JOIN settlement_curve_versions c
      ON c.electricity_user_code = d.electricity_user_code AND c.reading_date = d.reading_date
     AND c.first_revision <= %(r)s AND (c.next_revision IS NULL OR c.next_revision > %(r)s)
""") + _DAY_FILTER


_COMPLETE_CURVE = sql.SQL("""
    d.record_status = 'VALID' AND cardinality(c.amounts) = 24 AND array_position(c.amounts, NULL) IS NULL
    AND NOT (c.amounts && ARRAY['NaN','Infinity','-Infinity']::numeric[])
""")


def reference_day_counts(connection, revision, first, last, before, user_codes, *, include_received=False):
    # Filtering the aggregate keeps incomplete days in the denominator and avoids a
    # severe join cardinality underestimate for the array completeness predicates.
    query = sql.SQL("""
        SELECT d.reading_date, count(*) FILTER (WHERE {}) AS covered_users, count(*) AS received_users
        {}
          AND d.reading_date < %(before)s
        GROUP BY d.reading_date ORDER BY d.reading_date DESC
    """).format(_COMPLETE_CURVE, _VERSIONED_DAYS_AND_CURVES)
    rows = connection.execute(query, {"r": revision, "start": first, "day": last,
                                     "before": before, "codes": user_codes}).fetchall()
    return rows if include_received else [{"reading_date": r["reading_date"], "covered_users": r["covered_users"]}
                                          for r in rows if r["covered_users"]]


def portfolio_weight_history(connection, source, before, user_codes):
    """Only the newest observed and newest complete days contribute to the weight and its gap evidence."""
    # Most incomplete rosters can be ruled out from the day records alone.
    # Inspect the 24 amounts only for dates where every member arrived.
    query = sql.SQL("""
        WITH days AS MATERIALIZED (
            SELECT d.reading_date, count(*) AS received
            FROM settlement_day_versions d {} AND d.reading_date < %(before)s
            GROUP BY d.reading_date
        )
        SELECT max(reading_date) AS latest, (
            SELECT candidate.reading_date FROM (
                SELECT reading_date FROM days WHERE received = cardinality(%(codes)s::text[])
                ORDER BY reading_date DESC
            ) candidate
            WHERE (SELECT count(*) FILTER (
                WHERE {} AND (SELECT sum(val) FROM unnest(c.amounts) AS v(val)) >= 0
            ) {} AND d.reading_date = candidate.reading_date) = cardinality(%(codes)s::text[])
            ORDER BY candidate.reading_date DESC LIMIT 1
        ) AS complete FROM days
    """).format(_DAY_FILTER, _COMPLETE_CURVE, _VERSIONED_DAYS_AND_CURVES)
    with connection.cursor(row_factory=dict_row) as cursor:
        bounds = cursor.execute(query, {"r": source["revision"], "start": source["date_from"], "day": source["date_to"],
                                        "before": before, "codes": user_codes}).fetchone()
    dates = sorted(set(bounds.values()) - {None})
    history = {}
    if dates:
        for row in _user_days(connection, dates[-1], source["revision"], user_codes=user_codes, start_date=dates[0], dates=dates):
            history.setdefault(row["user_code"], {})[row["reading_date"]] = row
    return history


def _user_days(connection, delivery_date, revision, hour=None, user_code=None, *,
               start_date=None, user_codes=None, dates=None, after=None, limit=None):
    # Day quality/provenance can change independently of the curve.
    values = sql.SQL("c.amounts") if hour is None else sql.SQL("""
        c.amounts[%(index)s] AS amount,
        (d.details ->> 'source_refs_json')::jsonb AS sources
    """)
    query = sql.SQL("""
        SELECT d.reading_date, d.electricity_user_code AS user_code, d.record_status, {}
        {}
          AND (%(dates)s::date[] IS NULL OR d.reading_date = ANY(%(dates)s))
          AND (%(user)s::text IS NULL OR d.electricity_user_code = %(user)s)
          AND (%(after_day)s::date IS NULL OR (d.reading_date, d.electricity_user_code COLLATE "C")
               > (%(after_day)s::date, %(after_code)s::text COLLATE "C"))
        ORDER BY d.reading_date, d.electricity_user_code COLLATE "C"
        LIMIT %(limit)s
    """).format(values, _VERSIONED_DAYS_AND_CURVES)
    start = start_date or delivery_date
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(query, {
            "day": delivery_date, "start": max(start, after[0]) if after else start,
            "r": revision, "user": user_code, "codes": user_codes, "dates": dates, "limit": limit,
            "after_day": after[0] if after else None, "after_code": after[1] if after else None,
            "index": hour + 1 if hour is not None else None,
        }).fetchall()


def _reference_snapshot_id(conn, revision):
    batch = conn.execute("SELECT snapshot_id FROM settlement_batches WHERE revision = %s", (revision,)).fetchone()
    return batch["snapshot_id"] if batch else None


def _source(ref, files, hour):
    original = files.get((ref.get("source_id"), ref.get("file")))
    evidence = (original or {}).get("evidence") or "unlocated"
    registered_row = ref.get("row")
    result = {"file": ref.get("file"), "source_id": ref.get("source_id"),
              "recorded_row": registered_row, "column": HOURS[hour],
              "row": registered_row if evidence == "original" else None, "evidence": evidence,
              "registered_sha256": original["sha256"] if original else None}
    for key in ("sheet", "retained_file", "retained_sha256", "recovery_record", "reconciled_hourly_rows"):
        result[key] = original.get(key) if original else None
    columns = original.get("hour_columns") if original else None
    result["excel_column"] = columns[hour] if columns else None
    return result


def _interval_rows(connection, snapshot, delivery_date, revision, hour, user_code):
    facts = _user_days(connection, delivery_date, revision, hour, user_code=user_code)
    file_rows = connection.execute("""
        SELECT f.details ->> 'source_id' AS source_id, f.source_file, f.sha256,
               r.retained_file, r.retained_sha256, r.evidence, r.sheet, r.hour_columns,
               r.recovery_record, r.reconciled_hourly_rows
        FROM source_files f LEFT JOIN retained_files r ON r.registered_sha256 = f.sha256
        WHERE f.snapshot_id = %s
    """, (snapshot["snapshot_id"],))
    files = {(f["source_id"], f["source_file"]): f for f in file_rows}
    return [interval_reading(fact, fact["amount"], [_source(ref, files, hour) for ref in fact["sources"] or []])
            for fact in facts]


def monitor_readings(conn, context, dates, reference_count, identity=None):
    revision = context["revision"]
    rows = _user_days(conn, context["date"], revision, user_code=identity[0] if identity else None)
    codes = [r["user_code"] for r in rows]
    names = _names(conn, context, revision, codes) if codes else {}
    refs = comparable_day_curves(market_store(context["market"]), conn, revision, codes, dates, reference_count)
    for row in rows:
        code = row["user_code"]
        row.update(user_name=names.get(code), status=row["record_status"],
                   reference_totals=[exact_sum(curve) for _, curve in refs[code]])
        if identity:
            row["reference_curves"] = refs[code]
    return rows


def monitor_evidence(conn, context, row):
    # The day provenance can contain several conflicting or reconstructed source rows.
    interval = _interval_rows(conn, context, context["date"], context["revision"], 0, row["user_code"])
    sources = [{k: src[k] for k in ("file", "row", "recorded_row", "sheet", "evidence")}
               | {"sha256": src["registered_sha256"]} for src in interval[0]["sources"]]
    return row["reference_curves"], sources


def published_profile_release(connection, cutoff, revision, release_id=None):
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute("""
            SELECT p.release_id, p.published_at, p.entry_count FROM gd_settlement.profile_releases p
            JOIN gd_settlement.settlement_batches b USING (snapshot_id)
            WHERE p.published_at <= %s AND b.revision <= %s AND (%s::text IS NULL OR p.release_id = %s)
            ORDER BY p.published_at DESC, p.release_id DESC LIMIT 1
        """, (cutoff, revision, release_id, release_id)).fetchone()


def latest_sample_rows(connection, source, before):
    with connection.cursor(row_factory=dict_row) as cursor:
        day = observed_bounds(cursor, "guangdong", before, source["revision"])["last"]
        return day, _user_days(connection, day, source["revision"]) if day else []
