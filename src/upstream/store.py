"""Transactional, content-addressed snapshots and current-state reads."""

from datetime import UTC, datetime

import psycopg
from psycopg.types.json import Jsonb

from ..local_db import read_connection
from ..markets.projections import projection
from .datasets import CONTRACT_YEARS, SPEC_BY_KEY


# Restoring a historical receipt changes the child tables, never sync_batches.
# All four parsers reject empty snapshots, so their batch IDs identify the active receipts.
_CURRENT_BATCHES = """
    SELECT batch_id FROM customer_hourly
    UNION SELECT batch_id FROM market_hourly
    UNION SELECT batch_id FROM retail_contracts
"""


def _replace_current(conn, dataset, payload, batch_id):
    if dataset == "customer_hourly":
        conn.execute("DELETE FROM customer_hourly")
        with conn.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO customer_hourly(observed_date,total,hours,batch_id) VALUES (%s,%s,%s,%s)",
                [(row["date"], row["total"], row["hours"], batch_id) for row in payload],
            )
    elif dataset == "market_price_volume":
        conn.execute("DELETE FROM market_hourly")
        with conn.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO market_hourly(observed_date,prices,energy,batch_id) VALUES (%s,%s,%s,%s)",
                [(row["date"], row["prices"], row["energy"], batch_id) for row in payload],
            )
    elif dataset in CONTRACT_YEARS:
        year = CONTRACT_YEARS[dataset]
        conn.execute("DELETE FROM retail_contracts WHERE product_year=%s", (year,))
        with conn.cursor() as cursor:
            cursor.executemany("""
                INSERT INTO retail_contracts(
                    product_year,contract_no,user_code,user_name,status,start_date,end_date,payload,batch_id
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """, [
                (year, row["contract_no"], row.get("user_code"), row.get("user_name"), row.get("status"),
                 row.get("start_date"), row.get("end_date"), Jsonb(row), batch_id)
                for row in payload
            ])
    else:
        raise ValueError(f"未知上游数据集：{dataset}")


def insert_batch(conn, batch, fetched_at):
    return conn.execute("""
        INSERT INTO sync_batches(
            dataset, endpoint, fetched_at, source_filename, raw_sha256, content_sha256,
            row_count, date_from, date_to, checks, payload
        ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
    """, (
        batch.dataset, batch.endpoint, fetched_at, batch.filename, batch.raw_sha256,
        batch.content_sha256, batch.row_count, batch.date_from, batch.date_to,
        Jsonb(batch.checks), Jsonb(batch.payload),
    )).fetchone()[0]


def commit_batch(dsn, batch, *, fetched_at=None):
    """Keep a new content hash atomically; repeated content is a no-op."""
    fetched_at = fetched_at or datetime.now(UTC)
    with psycopg.connect(dsn) as conn:
        conn.execute("SET LOCAL search_path TO upstream_data, pg_catalog")
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('upstream_data.sync'))")
        previous = conn.execute(
            f"SELECT id, content_sha256 FROM sync_batches WHERE dataset=%s AND id IN ({_CURRENT_BATCHES})",
            (batch.dataset,),
        ).fetchone()
        if previous and previous[1] == batch.content_sha256:
            return {"dataset": batch.dataset, "status": "unchanged", "batch_id": previous[0],
                    "rows": batch.row_count, "content_sha256": batch.content_sha256}
        batch_id = insert_batch(conn, batch, fetched_at)
        _replace_current(conn, batch.dataset, batch.payload, batch_id)
    return {
        "dataset": batch.dataset, "status": "updated" if previous else "created",
        "batch_id": batch_id, "rows": batch.row_count, "content_sha256": batch.content_sha256,
    }


def restore_batch(dsn, dataset, batch_id):
    """Make a verified historical batch current again without rewriting history."""
    if dataset not in SPEC_BY_KEY:
        raise ValueError(f"未知上游数据集：{dataset}")
    with psycopg.connect(dsn) as conn:
        conn.execute("SET LOCAL search_path TO upstream_data, pg_catalog")
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('upstream_data.sync'))")
        row = conn.execute(
            "SELECT payload FROM sync_batches WHERE id=%s AND dataset=%s", (batch_id, dataset)
        ).fetchone()
        if not row:
            raise ValueError("指定批次不属于该上游数据集")
        _replace_current(conn, dataset, row[0], batch_id)
    return {"dataset": dataset, "status": "restored", "batch_id": batch_id, "rows": len(row[0])}


def record_checks(dsn, results, updated_at):
    with psycopg.connect(dsn) as conn, conn.cursor() as cursor:
        cursor.executemany("""
            INSERT INTO upstream_data.sync_checks(dataset, platform_updated_at, status, batch_id)
            VALUES (%s, %s, %s, %s)
        """, [(r["dataset"], updated_at, r["status"], r.get("batch_id")) for r in results])


def _iso(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


def snapshot(dsn, *, details=True):
    """Return the current normalized snapshot. Missing schema means not synced yet."""
    with read_connection(dsn) as conn:
        conn.execute("""
            SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY;
            SET LOCAL search_path TO upstream_data, pg_catalog
        """, prepare=False)
        ready, checks_present, ledger_present = conn.execute("""
            SELECT to_regclass('upstream_data.sync_batches'), to_regclass('upstream_data.sync_checks'),
                   to_regclass('upstream_data.user_hourly')
        """).fetchone()
        if not ready:
            if not details:
                return {"datasets": [], "user_hourly": None, "ledger_check": None}
            return {"datasets": [], "customer_hourly": [], "market_hourly": [],
                    "retail_contracts": {"2026": [], "2027": []}}
        batch_rows = conn.execute(f"""
            SELECT id,dataset,endpoint,fetched_at,source_filename,raw_sha256,
                   content_sha256,row_count,date_from,date_to,checks
            FROM sync_batches WHERE dataset=ANY(%s) AND id IN ({_CURRENT_BATCHES}) ORDER BY dataset
        """, (list(SPEC_BY_KEY),)).fetchall()
        datasets = [{
            "batch_id": row[0], "key": row[1], "name": SPEC_BY_KEY[row[1]].name, "endpoint": row[2], "fetched_at": _iso(row[3]),
            "source_filename": row[4], "raw_sha256": row[5], "content_sha256": row[6],
            "rows": row[7], "date_from": _iso(row[8]), "date_to": _iso(row[9]), "checks": row[10],
        } for row in batch_rows]
        checks = {}
        if checks_present:
            checks = {key: dict(checked_at=_iso(stamp), platform_updated_at=_iso(updated),
                                status=status, batch_id=batch_id)
                      for key, stamp, updated, status, batch_id in conn.execute("""
                SELECT DISTINCT ON (dataset) dataset, checked_at, platform_updated_at, status, batch_id
                FROM sync_checks ORDER BY dataset, id DESC
            """)}
            for dataset in datasets:
                dataset["last_check"] = checks.get(dataset["key"])
        # Check timestamps change even when the immutable source batches do not.
        key = ("upstream", tuple((r["key"], r["batch_id"], r["content_sha256"]) for r in datasets))
        values = projection(conn, key, lambda: _current_rows(conn), frozen=True, max_bytes=1024 * 1024) if details else {}
        ledger = None
        if ledger_present:
            batch = conn.execute("""
                SELECT b.id,b.date_to,b.checks->>'total_mwh',b.content_sha256
                FROM sync_batches b WHERE b.id=(
                    SELECT batch_id FROM user_hourly ORDER BY observed_date DESC LIMIT 1
                )
            """).fetchone()
            if batch:
                ledger = dict(batch_id=batch[0], date=_iso(batch[1]), total=float(batch[2]))
                if details:
                    ledger["rows"] = projection(conn, ("user_hourly", batch[0], batch[3]), lambda: [
                        dict(user_code=code, user_name=name, total=float(total), hours=list(map(float, hours)))
                        for code, name, total, hours in conn.execute("""
                            SELECT user_code,user_name,total_mwh,hours_mwh FROM user_hourly
                            WHERE observed_date=%s AND batch_id=%s ORDER BY total_mwh DESC,user_code
                        """, (batch[1], batch[0]))
                    ], frozen=True, max_bytes=1024 * 1024)
    return {"datasets": datasets, **values, "user_hourly": ledger, "ledger_check": checks.get("user_hourly")}


def _current_rows(conn):
    customer = [{
        "date": _iso(row[0]), "total": float(row[1]), "hours": [float(value) for value in row[2]],
    } for row in conn.execute(
        "SELECT observed_date,total,hours FROM customer_hourly ORDER BY observed_date"
    ).fetchall()]
    market = [{
        "date": _iso(row[0]), "prices": [float(value) for value in row[1]],
        "energy": [float(value) for value in row[2]],
    } for row in conn.execute(
        "SELECT observed_date,prices,energy FROM market_hourly ORDER BY observed_date"
    ).fetchall()]
    contracts = {"2026": [], "2027": []}
    for year, payload in conn.execute("""
        SELECT product_year,payload FROM retail_contracts
        ORDER BY product_year,COALESCE(start_date, DATE '9999-12-31'),contract_no
    """).fetchall():
        contracts[str(year)].append(payload)
    return {"customer_hourly": customer, "market_hourly": market, "retail_contracts": contracts}
