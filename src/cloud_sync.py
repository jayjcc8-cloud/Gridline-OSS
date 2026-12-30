"""Pull verified collector receipts into the Mac DB. No business tables travel upstream."""

from datetime import UTC, datetime
import json
import logging
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import time

import psycopg
from psycopg.conninfo import conninfo_to_dict

from . import primary
from .local_db import local_connection
from .portfolio import hainan_contracts
from .runtime import ROOT, data_sync_lock, exclusive_lock, runtime

# Keep the original IDs, including gaps. Hash receipt metadata on each server:
# the same forecast run can cover two markets, and ledger curves omit their date.
# Never read historical payloads or decompress weather just to poll for updates.
_HISTORY = {
    "sync_batches": """dataset,endpoint,fetched_at,source_filename,raw_sha256,content_sha256,
                       row_count,date_from,date_to,checks""",
    "sync_checks": "dataset,checked_at,platform_updated_at,status,batch_id",
    "weather_batches": "market,product,source_version,acquired_at,location_sha256,state,row_count,octet_length(rows_gzip)",
}
_CURRENT = {
    "customer_hourly": "observed_date,total,hours,batch_id",
    "market_hourly": "observed_date,prices,energy,batch_id",
    "retail_contracts": "product_year,contract_no,user_code,user_name,status,start_date,end_date,payload,batch_id",
    "user_hourly": "observed_date,user_code,user_name,total_mwh,hours_mwh,batch_id",
}
# Each poll returns one fingerprint per history table. Digest rows before
# concatenation so the aggregate needs just 32 bytes per record.
_RECEIPTS = ", ".join(
    f"""(SELECT sha256(string_agg(
            sha256(convert_to(jsonb_build_array(id,{fields})::text, 'UTF8')),
            ''::bytea ORDER BY id)) FROM {table})"""
    for table, fields in _HISTORY.items()
)
_STATE = f"""
    SELECT {_RECEIPTS},
        (SELECT jsonb_object_agg(batch_id,n) FROM (
             SELECT batch_id,count(*) n FROM customer_hourly GROUP BY batch_id
             UNION ALL SELECT batch_id,count(*) FROM market_hourly GROUP BY batch_id
             UNION ALL SELECT batch_id,count(*) FROM retail_contracts GROUP BY batch_id
             UNION ALL SELECT batch_id,count(*) FROM user_hourly GROUP BY batch_id
        ) active)
"""


def _state(conn):
    *receipts, active = conn.execute(_STATE).fetchone()
    return dict(zip(_HISTORY, receipts, strict=True), active=active or {})


def _receipt_ids(conn, table):
    # Sequence numbers need not commit in order. Only compare IDs on a change.
    return {row[0] for row in conn.execute(f"SELECT id FROM {table}")}


def _copy(source, target, table, ids):
    # Text COPY preserves PostgreSQL numerics, bytea, arrays and receipt timestamps exactly.
    cols = _CURRENT.get(table)
    select = cols or "*"
    dest = f"{table} ({cols})" if cols else table
    key = "batch_id" if cols else "id"
    query = f"COPY (SELECT {select} FROM {table} WHERE {key}=ANY(%s::bigint[])) TO STDOUT"
    with source.cursor().copy(query, (list(map(int, ids)),)) as reader, target.cursor().copy(
        f"COPY {dest} FROM STDIN"
    ) as writer:
        for data in reader:
            writer.write(data)


def _ledger_progress(conn, new_batches):
    """Observe the verified local snapshot. Do not date rows already present on the Mac."""
    check = conn.execute("""
        SELECT checked_at, status, (SELECT max(observed_date) FROM user_hourly),
               (SELECT max(observed_date) FROM customer_hourly)
        FROM sync_checks WHERE dataset='user_hourly' ORDER BY id DESC LIMIT 1
    """).fetchone()
    progress = {}
    if check:
        checked, status, through, summary = check
        progress = dict(checked_at=checked.isoformat(), status=status, through=through and through.isoformat(),
                        summary_through=summary and summary.isoformat())
    arrivals = []
    if new_batches:
        arrivals = [dict(date=day.isoformat(), fetched_at=fetched.isoformat()) for day, fetched in conn.execute("""
            SELECT date_from, fetched_at FROM sync_batches
            WHERE dataset='user_hourly' AND id=ANY(%s::bigint[]) ORDER BY fetched_at, id
        """, (list(new_batches),))]
    return dict(hainan_ledger=progress, ledger_arrivals=arrivals)


def _connect_source(remote):
    """Let launchd reopen the paired tunnel within the existing background handshake budget."""
    if not primary.local_business() or os.environ.get("GRIDLINE_BACKGROUND_SYNC") != "1":
        return psycopg.connect(remote)
    params = conninfo_to_dict(remote)
    port = (primary.CONFIG or {}).get("port")
    if (not port or params.get("host") != "127.0.0.1" or params.get("port") != str(port)
            or not params.get("connect_timeout")
            or any(params.get(k) or os.getenv("PG" + k.upper()) for k in ("service", "hostaddr"))
            or params.get("target_session_attrs", os.getenv("PGTARGETSESSIONATTRS")) == "prefer-standby"):
        return psycopg.connect(remote)

    remaining = int(params["connect_timeout"])
    deadline = time.monotonic() + remaining
    delay = 1
    while True:
        try:
            return psycopg.connect(remote, connect_timeout=remaining)
        except psycopg.OperationalError as exc:
            # libpq reports a closed local forward without SQLSTATE. Fail closed
            # on server errors (including authentication) and unknown diagnostics.
            first = str(exc).partition("\n")[0]
            if exc.sqlstate or "FATAL:" in first or not first.endswith((
                ": Connection refused", ": Connection reset by peer", ": server closed the connection unexpectedly"
            )):
                raise
            # libpq treats a timeout below two seconds as two (zero means unlimited).
            if deadline - time.monotonic() < delay + 2:
                raise
            if delay == 1:
                logging.getLogger(__name__).warning("云库建连中断，在本轮连接时限内等待 SSH 隧道恢复")
            time.sleep(delay)
            remaining = int(deadline - time.monotonic())
            if remaining < 2:
                raise
            delay = min(delay * 2, 4)


def replicate(remote, local, *, receipt=None):
    """Compare one committed cloud snapshot, then atomically publish all affected datasets."""
    with psycopg.connect(local) as target, _connect_source(remote) as source:
        target.execute("SET LOCAL search_path TO upstream_data, pg_catalog; SET LOCAL TIME ZONE 'UTC'", prepare=False)
        target.execute("SELECT pg_advisory_xact_lock(hashtext('upstream_data.sync'))")
        source.execute("""
            SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
            SET LOCAL search_path TO upstream_data, pg_catalog;
            SET LOCAL TIME ZONE 'UTC'
        """, prepare=False)
        old, new = _state(target), _state(source)
        additions = dict.fromkeys(_HISTORY, 0)
        new_batches = set()
        for table in _HISTORY:
            if old[table] == new[table]:
                continue
            before, after = _receipt_ids(target, table), _receipt_ids(source, table)
            if not before < after:
                raise ValueError(f"云端 {table} 历史缺失或批次冲突，保留本机版本")
            ids = after - before
            additions[table] = len(ids)
            _copy(source, target, table, ids)
            if table == "sync_batches":
                new_batches = ids
        if old["active"] != new["active"]:
            changed = [int(k) for k, v in new["active"].items() if old["active"].get(k) != v]
            removed = [int(k) for k, v in old["active"].items() if new["active"].get(k) != v]
            groups = target.execute("""
                SELECT id,dataset,date_from,row_count FROM sync_batches WHERE id=ANY(%s::bigint[])
            """, (changed + removed,)).fetchall()
            def key(dataset, day):
                return (dataset, day if dataset == "user_hourly" else None)
            replacements = {key(d, day) for k, d, day, _ in groups if k in changed}
            if any(key(d, day) not in replacements for k, d, day, _ in groups if k in removed):
                raise ValueError("云端当前批次缺失，保留本机版本")
            for table in _CURRENT:
                ids = [k for k, d, _, n in groups if k in changed
                       and (d == table or (table == "market_hourly" and d == "market_price_volume")
                            or (table == "retail_contracts" and d.startswith("retail_contracts_")))]
                if ids:
                    target.execute(f"DELETE FROM {table} WHERE batch_id=ANY(%s::bigint[])", (removed,))
                    _copy(source, target, table, ids)
            if any(n != new["active"][str(k)] for k, _, _, n in groups if k in changed):
                raise ValueError("云端数据行数与批次不符")
        if old != new:
            # A new receipt and a conflict on a pre-existing ID can arrive together.
            received = _state(target)
            for table in _HISTORY:
                if received[table] != new[table]:
                    raise ValueError(f"云端 {table} 历史缺失或批次冲突，保留本机版本")
            if received["active"] != new["active"]:
                raise ValueError("接收的有效数据行数不符")
        # Reconcile even on an unchanged poll (initial installation or an active
        # receipt restored without a new ID). Only the Mac owns business records.
        roster = hainan_contracts.synchronize(target)
        if receipt is not None:
            receipt["hainan_roster"] = roster
            receipt.update(_ledger_progress(target, new_batches))
        # Sequence advances survive a transaction rollback. Wait for all checks.
        for table, count in additions.items():
            if count:
                target.execute(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'),max(id)) FROM {table}")
        return additions


STATUS = primary.DIRECTORY / "replication.json"


def status():
    return primary.replication_status(STATUS)


def save_status(result):
    with NamedTemporaryFile(mode="w", dir=STATUS.parent, delete=False) as f:
        json.dump(result, f)
    Path(f.name).replace(STATUS)


def pull():
    if not primary.local_business():
        raise RuntimeError("尚未切换至本机业务库")
    with exclusive_lock(primary.DIRECTORY / "receive.lock"):
        previous = status()
        receipt = {}
        try:
            result = replicate(primary.connection(), local_connection(), receipt=receipt)
        except Exception as exc:
            save_status({**previous, "failed": True})
            raise RuntimeError("云端接收失败，已保留本机数据，请检查隧道和接收日志") from exc
        # Only the return from replicate proves that the local transaction committed.
        received = datetime.now(UTC).isoformat()
        past = previous.get("ledger_arrivals", [])
        recent = [{**row, "received_at": received} for row in receipt["ledger_arrivals"]]
        receipt["ledger_arrivals"] = ((past if isinstance(past, list) else []) + recent)[-7:]
        save_status(dict(receipt, received_at=received, failed=False))
        roster = receipt["hainan_roster"]
        # A pending contract may have no journal entry. Keep its warning on
        # every receipt and log it on transition, without logging customer data.
        if roster.get("warning") and roster != previous.get("hainan_roster"):
            logging.getLogger(__name__).warning(roster["warning"])
        return result


def main():
    runtime.require_automation(ROOT)
    from .forecast.schedule import configured_settings, sync_markets
    from .markets import weather_publish
    from .markets.registry import MARKETS

    print(pull(), flush=True)
    # Heavy cloud reads are complete before taking the local settlement/file lock.
    failures = []
    with data_sync_lock(ROOT):
        for market in sync_markets(configured_settings(ROOT)):
            if MARKETS[market].weather:
                for product in ("observations", "forecasts"):
                    try:
                        weather_publish.refresh(ROOT, market, product, relay=local_connection())
                    except Exception as exc:
                        exc.add_note(f"{market} {product}")
                        failures.append(exc)
    if failures:
        raise ExceptionGroup("部分气象产品发布失败", failures)


if __name__ == "__main__":
    main()
