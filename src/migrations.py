"""Ordered, transactional PostgreSQL upgrades. Append a step instead of editing an applied file."""

import json
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg.rows import tuple_row
from psycopg.types.json import Jsonb

from .versions import fingerprint

_BASE = {
    "gd_settlement.archive_import": "markets/guangdong/schema.sql",
    "hn_settlement.archive_import": "markets/hainan/schema.sql",
    "portfolio.roster_batches": "portfolio/schema.sql",
    "modeling.datasets": "modeling/schema.sql",
    "trading.position_versions": "trading/positions.sql",
    "forecast.candidates": "forecast/candidates.sql",
    "forecast.generations": "forecast/generations.sql",
    "forecast.periods": "forecast/periods.sql",
    "forecast.adoptions": "forecast/decisions.sql",
    "forecast.sample_changes": "forecast/sample_changes.sql",
    "forecast.review_notes": "forecast/review_notes.sql",
    "forecast.adoption_reviews": "forecast/adoption_reviews.sql",
}
_RECEIPTS = {"forecast.input_receipts": "forecast/input_receipts.sql"}
_UPSTREAM = ("upstream/schema.sql",)
_UPSTREAM_REPLAY = ("upstream/replay_versions.sql",)
_STEPS = (tuple(_BASE.values()), tuple(_RECEIPTS.values()), _UPSTREAM, _UPSTREAM_REPLAY, ("upstream/collection.sql",),
          ("upstream/checks.sql",), ("upstream/user_hourly.sql",))
_FILES = _BASE | _RECEIPTS | {"upstream_data.sync_batches": _UPSTREAM[0]}
_SCHEMAS = sorted({table.split(".")[0] for table in _FILES})
_LOCK = "SELECT pg_advisory_xact_lock(hashtext('gridline.schema'))"


def _read(path):
    return (Path(__file__).parent / path).read_text(encoding="utf8")


def ensure(conn, table, *, required=()):
    """Support direct writers on unversioned archives. Never repair managed schema drift silently."""
    with conn.cursor(row_factory=tuple_row) as cur:
        for locked in (False, True):
            if locked:
                cur.execute(_LOCK)
            missing, managed = cur.execute("""
                SELECT ARRAY(SELECT name FROM unnest(%s::text[]) name WHERE to_regclass(name) IS NULL),
                       to_regclass('public.gridline_migrations')
            """, ([table, *required],)).fetchone()
            if not missing:
                return
            if managed:
                raise ValueError(f"缺少 {missing}，请检查迁移版本")
        cur.execute(_read(_FILES[table]), prepare=False)


def _structure(conn, prefix=""):
    """Include defaults, constraints and indexes, ignoring physical OIDs and row contents."""
    conn.execute("SET LOCAL search_path TO pg_catalog")
    rows = conn.execute("""
        SELECT n.nspname, t.relname,
            (SELECT jsonb_agg(jsonb_build_array(a.attname, format_type(a.atttypid,a.atttypmod),
                      a.attnotnull, a.attidentity, pg_get_expr(d.adbin,d.adrelid)) ORDER BY a.attnum)
             FROM pg_attribute a LEFT JOIN pg_attrdef d ON d.adrelid=t.oid AND d.adnum=a.attnum
             WHERE a.attrelid=t.oid AND a.attnum>0 AND NOT a.attisdropped),
            ARRAY(SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid=t.oid ORDER BY 1),
            ARRAY(SELECT pg_get_indexdef(indexrelid) FROM pg_index WHERE indrelid=t.oid AND indisvalid ORDER BY 1)
        FROM pg_class t JOIN pg_namespace n ON n.oid=t.relnamespace
        WHERE t.relkind IN ('r','p') AND n.nspname=ANY(%s)
    """, ([prefix + name for name in _SCHEMAS],)).fetchall()
    return {f"{schema.removeprefix(prefix)}.{table}": fingerprint(json.dumps(parts).replace(prefix, ""))
            for schema, table, *parts in rows}


def _expected(conn, steps):
    # CREATE IF NOT EXISTS alone would silently accept malformed legacy tables.
    # Replay the same scripts under disposable names without touching business rows.
    prefix = "probe_" + uuid4().hex[:12] + "_"
    with conn.transaction(force_rollback=True):
        for step in steps:
            for statement in step:
                for schema in _SCHEMAS:
                    for pattern in ("SCHEMA IF NOT EXISTS " + schema, "search_path TO " + schema, schema + "."):
                        statement = statement.replace(pattern, pattern.replace(schema, prefix + schema))
                conn.execute(statement, prepare=False)
        return _structure(conn, prefix)


def migrate(dsn, *, check=False):
    steps = [[_read(path) for path in paths] for paths in _STEPS]
    hashes = [fingerprint(step) for step in steps]
    with psycopg.connect(dsn) as conn:
        if check:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            if not conn.execute("SELECT to_regclass('public.gridline_migrations')").fetchone()[0]:
                raise ValueError("尚未迁移，请运行 migrate")
        else:
            conn.execute(_LOCK)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS public.gridline_migrations (
                    version integer PRIMARY KEY, checksum text NOT NULL, structure jsonb NOT NULL,
                    applied_at timestamptz NOT NULL DEFAULT clock_timestamp()
                )
            """)
        applied = conn.execute("""
            SELECT version, checksum, structure FROM public.gridline_migrations ORDER BY version
        """).fetchall()
        if [(v, sha) for v, sha, _ in applied] != list(enumerate(hashes, 1))[:len(applied)]:
            raise ValueError("数据库迁移历史与代码不符，请核对版本和 SQL 指纹")
        if check and len(applied) < len(steps):
            raise ValueError("存在待执行的数据库迁移")
        expected = applied[-1][2] if applied else {}
        for version in range(len(applied) + 1, len(steps) + 1):
            for statement in steps[version - 1]:
                conn.execute(statement, prepare=False)
            expected = _expected(conn, steps[:version])
            conn.execute("INSERT INTO public.gridline_migrations(version, checksum, structure) VALUES (%s,%s,%s)",
                         (version, hashes[version - 1], Jsonb(expected)))
        actual = _structure(conn)
        changed = sorted(name for name in expected if expected[name] != actual.get(name))
        if changed:
            raise ValueError(f"数据库结构与迁移定义不符 {changed}")
        return len(steps)
