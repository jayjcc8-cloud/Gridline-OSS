"""Bounded reuse of settlement projections, respecting PostgreSQL transaction visibility."""

from collections import OrderedDict
from hashlib import sha256
from pickle import dumps, loads
from threading import Lock

from psycopg.rows import tuple_row


_cache = OrderedDict()
_lock = Lock()


def projection(conn, key, calculate, *, frozen=False, max_bytes=256 * 1024):
    """Only immutable, fully versioned inputs may be reused across different snapshots."""
    with conn.cursor(row_factory=tuple_row) as cur:
        snapshot, read_only, started, db, role, schema = cur.execute("""
            SELECT pg_current_snapshot()::text, current_setting('transaction_read_only') = 'on'
                   AND current_setting('transaction_isolation') IN ('repeatable read','serializable'),
                   pg_postmaster_start_time() AT TIME ZONE 'UTC',
                   (SELECT oid FROM pg_database WHERE datname = current_database()), current_user, current_schema()
        """).fetchone()
        if not read_only and not frozen:
            return calculate()
        stamp = None if frozen else snapshot
        identity = sha256(dumps((conn.info.host, conn.info.port, started, db, role, schema, stamp, key))).digest()
        if read_only:
            with _lock:
                entry = _cache.get(identity)
                if entry is not None:
                    _cache.move_to_end(identity)
            if entry is not None:
                producer, saved = entry
                # A writer can compute frozen weights while saving a candidate. Its
                # result is reusable only after that transaction commits and is visible.
                if producer is None or cur.execute("""
                    SELECT pg_visible_in_snapshot(%s::xid8, pg_current_snapshot())
                           AND pg_xact_status(%s::xid8) = 'committed'
                """, (producer, producer)).fetchone()[0]:
                    return loads(saved)
        result = calculate()
        saved = dumps(result)
        if len(saved) <= max_bytes:
            producer = None if read_only else cur.execute("SELECT pg_current_xact_id()").fetchone()[0]
            with _lock:
                _cache[identity] = producer, saved
                if len(_cache) > 64:
                    _cache.popitem(last=False)
        return result
