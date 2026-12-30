"""Publish one verified local Hainan input database without archiving private rows on disk."""

from contextlib import ExitStack
from datetime import date
from hashlib import sha256
import re
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from . import daily, daily_archive, daily_forecasts, daily_forward, daily_readiness, migrations, recovery
from .forecast import algorithm_reports, report_notes, schedule
from .modeling import forward_reports
from .modeling.forward_archive import Scope
from .versions import fingerprint


_BUSINESS = "gridline_business"
ERROR_CODES = frozenset({"invalid_pilot_db", "local_primary_required", "portfolio_not_enabled",
                         "pilot_db_exists", "scheduled_candidate_mismatch", "snapshot_mismatch", "snapshot_failed"})


class SnapshotError(ValueError):
    def __init__(self, code):
        self.code = code if code in ERROR_CODES else "snapshot_failed"
        super().__init__(self.code)


# Relation, exported columns, primary key order, source predicate. Explicit columns exclude future
# unrelated additions, generated columns and note authors. Settlement and ledger checks need the
# complete Hainan receipts, including users outside the roster. No positions, adoptions or periods.
_TABLES = (
    ("hn_settlement.archive_files",
     "revision sha256 kind archive_path primary_sheet dates date_from date_to available_at availability_basis "
     "confirmation_status quality checks row_count alternate_paths imported_at", "revision", ""),
    ("hn_settlement.semantics_confirmations",
     "confirmation_id version status confirmation_status imported_at unit measure_type interval_semantics "
     "time_zone_status availability_status statement details supersedes superseded_by", "confirmation_id", ""),
    ("hn_settlement.meter_day_versions",
     "reading_date user_code account meter first_revision next_revision status settlement_batch user_name "
     "meter_name daily_amount amounts source_file source_row",
     "reading_date user_code account meter first_revision", ""),
    ("hn_settlement.archive_day_coverage", "revision reading_date covered_users", "revision reading_date", ""),
    ("hn_settlement.archive_import", "singleton fingerprint manifest imported_at", "singleton", ""),
    ("portfolio.roster_batches",
     "market portfolio batch_id kind baseline_id baseline_date known_at imported_at normalized_source_sha256 document",
     "market portfolio batch_id", "market='hainan' AND portfolio=%(portfolio)s"),
    ("portfolio.roster_versions", "roster_version frozen created_at", "roster_version",
     "frozen->>'market'='hainan' AND frozen->>'portfolio'=%(portfolio)s"),
    ("forecast.candidates", "candidate_id generated_at payload", "candidate_id",
     "candidate_id=ANY(%(candidates)s::text[])"),
    ("forecast.generations", "request_id command_hash candidate_id actor created_at", "request_id",
     "request_id=ANY(%(requests)s::text[])"),
    ("forecast.input_receipts", "kind subject_id revision inputs backend_sha256 recorded_at",
     "kind subject_id revision", "kind='candidate' AND revision=0 AND subject_id=ANY(%(candidates)s::text[])"),
    ("forecast.review_notes", "review_id note updated_at", "review_id", "review_id=ANY(%(notes)s::text[])"),
    ("forecast.sample_changes", "seq id market revision day user_code hour value actor reason previous applied_at",
     "seq", "market='hainan'"),
    ("upstream_data.sync_batches", "id dataset endpoint fetched_at source_filename raw_sha256 content_sha256 "
     "row_count date_from date_to checks payload", "id", "dataset IN ('user_hourly','customer_hourly')"),
    ("upstream_data.user_hourly", "observed_date user_code user_name total_mwh hours_mwh batch_id",
     "observed_date user_code", ""),
)


def _selection(source, portfolio, settings):
    requests, candidates, notes = [], [], []
    # The request owns the slot. Filtering by candidate metadata would turn a broken link into a gap.
    prefix = f"{schedule.VERSION}:hainan:{portfolio}:"
    rows = source.execute("""
        SELECT g.request_id, g.candidate_id, c.payload->>'delivery_date' AS day, c.payload->>'cutoff' AS cutoff,
               c.payload->>'market'='hainan' AND c.payload->>'portfolio'=%s AS in_scope
        FROM forecast.generations g LEFT JOIN forecast.candidates c USING(candidate_id)
        WHERE g.actor=%s AND starts_with(g.request_id, %s)
    """, (portfolio, schedule.ACTOR, prefix))
    for row in rows:
        # A portfolio may contain colons and SQL wildcards. Only the exact current schedule matches.
        try:
            day = date.fromisoformat(row["request_id"][len(prefix):].partition(":")[0])
            cutoff = schedule.delivery_cutoff(day, settings)
        except (ValueError, OverflowError):
            continue
        if row["request_id"] != schedule.request_id("hainan", portfolio, day, cutoff):
            continue
        if not row["in_scope"] or row["day"] != day.isoformat():
            raise SnapshotError("scheduled_candidate_mismatch")
        try:
            daily_forecasts._check_cutoff(row, cutoff)
        except (TypeError, ValueError):
            raise SnapshotError("scheduled_candidate_mismatch") from None
        requests.append(row["request_id"])
        candidates.append(row["candidate_id"])
        notes.append(report_notes.forecast_key(row))
    root = daily.ROOT / ".local/forecast-validation"
    report = forward_reports.published(root, Scope("hainan", portfolio))
    reviews = [r for r in (report or {}).get("rows", []) if r.get("kind") == "daily" and r.get("primary") is True]
    if portfolio == daily.HAINAN_PORTFOLIO:
        for match in daily_forward.noon_rows(daily.ROOT).values():
            if match and match[0].get("user_hourly_batch") is None:
                reviews.append(match[0])
    for row in reviews:
        identifier = row.get("algorithm_ids", {}).get(daily_forward.method(row))
        revision = row.get("revision")
        if (type(revision) is int and revision > 0
                and re.fullmatch(r"AF_hainan_[0-9a-f]{64}", identifier or "")):
            notes.append(algorithm_reports._note_key(identifier, "review", revision))
    return dict(portfolio=portfolio, requests=requests, candidates=candidates, notes=notes)


def _fields(names):
    return sql.SQL(", ").join(map(sql.Identifier, names.split()))


def _stream(conn, spec, *, selection=None, sink=None):
    name, columns, key, condition = spec
    # Re-read the *entire* destination, so unexpected rows cannot pass through the source filter.
    where = sql.SQL("WHERE " + condition) if selection and condition else sql.SQL("")
    query = sql.SQL("COPY (SELECT {} FROM {} {} ORDER BY {}) TO STDOUT (FORMAT BINARY)").format(
        _fields(columns), sql.Identifier(*name.split(".")), where, _fields(key))
    digest = sha256()
    with conn.cursor() as cursor:
        with cursor.copy(query, selection if "%(" in condition else None) as rows:
            for block in rows:
                digest.update(block)
                if sink is not None:
                    sink.write(block)
        return dict(rows=cursor.rowcount, sha256=digest.hexdigest())


def _copy(source, target, spec, selection):
    name, columns, _, _ = spec
    query = sql.SQL("COPY {} ({}) FROM STDIN (FORMAT BINARY)").format(sql.Identifier(*name.split(".")),
                                                                      _fields(columns))
    with target.cursor() as cursor:
        with cursor.copy(query) as sink:
            receipt = _stream(source, spec, selection=selection, sink=sink)
        if cursor.rowcount != receipt["rows"]:
            raise SnapshotError("snapshot_mismatch")
    return receipt


def _snapshot(dsn, pilot_db, portfolio, settings):
    # An interrupted CREATE/COPY never leaves a name the daily pilot will accept.
    staging = "gridline_snapshot_" + uuid4().hex
    with ExitStack() as cleanup:
        with daily.read_snapshot(make_conninfo(dsn, options="-c default_transaction_read_only=on"),
                                 "hn_settlement") as source:
            daily.check_local_database(source, _BUSINESS)
            if source.execute("SELECT 1 FROM pg_catalog.pg_database WHERE datname=%s", (pilot_db,)).fetchone():
                raise SnapshotError("pilot_db_exists")
            stamp = source.execute("SELECT transaction_timestamp() AS stamp").fetchone()["stamp"]
            selection = _selection(source, portfolio, settings)
            target_dsn = cleanup.enter_context(recovery.fresh_database(dsn, staging, keep=True))
            migrations.migrate(target_dsn)
            with psycopg.connect(target_dsn) as target:
                daily.check_local_database(target, staging)
                receipts = {spec[0]: _copy(source, target, spec, selection) for spec in _TABLES}
        with daily.read_snapshot(target_dsn, "hn_settlement") as target:
            daily.check_local_database(target, staging)
            for spec in _TABLES:
                if _stream(target, spec) != receipts[spec[0]]:
                    raise SnapshotError("snapshot_mismatch")
        summary = dict(snapshot_at=stamp.isoformat(), rows={name: item["rows"] for name, item in receipts.items()},
                       sha256=fingerprint(receipts), shared_inputs=["settlement_files", "forward_archive", "weather"])
        # RENAME is also the atomic no-replace guard if a concurrent snapshot won the race.
        with psycopg.connect(make_conninfo(dsn, dbname="postgres"), autocommit=True) as admin:
            daily.check_local_database(admin, "postgres")
            admin.execute(sql.SQL("ALTER DATABASE {} RENAME TO {}").format(sql.Identifier(staging),
                                                                            sql.Identifier(pilot_db)))
        return summary


def create(pilot_db, portfolio):
    """Return aggregate receipts only. PostgreSQL COPY diagnostics can contain complete private rows."""
    try:
        if not daily_archive.valid_pilot_db(pilot_db):
            raise SnapshotError("invalid_pilot_db")
        if not daily.primary.local_business():
            raise SnapshotError("local_primary_required")
        daily.check_write_paths(daily.ROOT)
        try:
            settings = schedule.load_settings(daily.ROOT)
        except (ValueError, OSError):
            raise SnapshotError("portfolio_not_enabled") from None
        if portfolio not in settings["portfolios"].get("hainan", ()):
            raise SnapshotError("portfolio_not_enabled")
        dsn = daily_readiness.connection(None)
        daily.check_local_endpoint(dsn, _BUSINESS)
        return _snapshot(dsn, pilot_db, portfolio, settings)
    except SnapshotError:
        raise
    except daily.DeliveryError:
        raise SnapshotError("local_primary_required") from None
    except psycopg.errors.DuplicateDatabase:
        raise SnapshotError("pilot_db_exists") from None
    except Exception:
        raise SnapshotError("snapshot_failed") from None
