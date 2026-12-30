"""Audited, hourly overrides for forecasting samples at a fixed settlement revision."""

from decimal import Decimal

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from .amounts import input_mwh
from .migrations import ensure
from .markets import market_store, measured_curve, settlement_schema


class Changed(ValueError):
    pass


def changes(conn, market, revision, first, last, cutoff, codes=None, dates=None):
    with conn.cursor(row_factory=dict_row) as cur:
        if not cur.execute("SELECT to_regclass('forecast.sample_changes') AS name").fetchone()["name"]:
            return []
        return cur.execute("""
            SELECT DISTINCT ON (day, user_code, hour)
                day, user_code, hour, value, id, actor, reason, applied_at
            FROM forecast.sample_changes
            WHERE market=%s AND revision=%s AND day BETWEEN %s AND %s AND applied_at<=%s
              AND (%s::text[] IS NULL OR user_code=ANY(%s))
              AND (%s::date[] IS NULL OR day=ANY(%s))
            ORDER BY day, user_code, hour, seq DESC
        """, (market, revision, first, last, cutoff, codes, codes, dates, dates)).fetchall()


def apply_curve(row, trace):
    """Apply the same sample rule in a live query and a frozen candidate replay."""
    if not trace:
        return row
    if row is None:
        raise ValueError("样本处理依据缺少对应的结算曲线")
    values = measured_curve(row)
    had_missing = None in values
    for change in trace:
        values[change["hour"]] = Decimal(change["value"])
    status = row["record_status"]
    if status == "PARTIAL" and had_missing and None not in values:
        status = "VALID"
    return {**row, "source_record_status": row["record_status"], "record_status": status,
            "amounts": values, "sample_changes": trace}


def overlay(rows, edits):
    by_key = {}
    for edit in edits:
        if edit["value"] is not None:
            trace = by_key.setdefault((edit["day"], edit["user_code"]), [])
            trace.append({"id": str(edit["id"]), "hour": edit["hour"], "value": edit["value"],
                          "actor": edit["actor"], "reason": edit["reason"], "applied_at": edit["applied_at"].isoformat()})
    return [apply_curve(row, by_key.get((row["reading_date"], row["user_code"]))) for row in rows]


def _history(conn, market, revision, day, code, hour):
    return conn.execute("""
        SELECT id, value, actor, reason, applied_at FROM forecast.sample_changes
        WHERE market=%s AND revision=%s AND day=%s AND user_code=%s AND hour=%s ORDER BY seq DESC
    """, (market, revision, day, code, hour)).fetchall()


def _raw_cell(conn, market, revision, day, code, hour):
    if type(hour) is not int or not 0 <= hour < 24:
        raise ValueError("小时应为 0 至 23 的整数")
    store = market_store(market)
    store._snapshot(conn, revision)
    rows = store._user_days(conn, day, revision, user_code=code)
    if not rows or rows[0]["record_status"] not in ("VALID", "PARTIAL"):
        raise ValueError("该户日在此修订没有可处理的结算曲线")
    return measured_curve(rows[0])[hour]


def cell_history(dsn, market, revision, day, code, hour):
    with market_store(market)._read(dsn) as conn:
        raw = _raw_cell(conn, market, revision, day, code, hour)
        exists = conn.execute("SELECT to_regclass('forecast.sample_changes') AS name").fetchone()["name"]
        history = _history(conn, market, revision, day, code, hour) if exists else []
        return {"raw": format(raw, "f") if raw is not None else None, "history": history}


def save(dsn, *, market, revision, day, user_code, hour, value, actor, reason, expected, request_id):
    if type(revision) is not int or revision < 1:
        raise ValueError("修订号应为正整数")
    if type(hour) is not int or not 0 <= hour < 24:
        raise ValueError("小时应为 0 至 23 的整数")
    actor, reason = actor.strip(), reason.strip()
    if not actor or not reason:
        raise ValueError("请填写操作人和处理依据")
    if value is not None:
        value = input_mwh(value.strip())
    key = (market, revision, day, user_code, hour)
    schema = settlement_schema(market)
    with psycopg.connect(dsn) as conn:
        ensure(conn, "forecast.sample_changes")
        conn.execute(sql.SQL("SET LOCAL search_path TO {},pg_catalog").format(sql.Identifier(schema)))
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (repr(key),))
        old = conn.execute("""SELECT market, revision, day, user_code, hour, value, actor, reason, previous
                              FROM forecast.sample_changes WHERE id=%s""", (request_id,)).fetchone()
        if old:
            if old != (*key, value, actor, reason, expected):
                raise Changed("操作标识已用于另一项处理")
            return {"id": request_id}
        has = conn.execute("""SELECT id FROM forecast.sample_changes WHERE market=%s AND revision=%s
                              AND day=%s AND user_code=%s AND hour=%s ORDER BY seq DESC LIMIT 1""", key).fetchone()
        if (has[0] if has else None) != expected:
            raise Changed("该时段的样本已有新处理，请重读后核对")
        conn.row_factory = dict_row
        _raw_cell(conn, *key)
        inserted = conn.execute("""INSERT INTO forecast.sample_changes
            (market, revision, day, user_code, hour, value, actor, reason, previous, id)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (id) DO NOTHING RETURNING id""",
            (*key, value, actor, reason, expected, request_id)).fetchone()
        if not inserted:
            raise Changed("操作标识已用于另一项处理")
    return {"id": request_id}
