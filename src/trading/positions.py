"""Versioned end-of-day net positions and read-only matching to official hourly demand."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated
from uuid import UUID

import psycopg
from pydantic import BaseModel, ConfigDict, Field

from ..migrations import ensure
from ..amounts import exact_sum, input_mwh
from ..forecast.storage import table_exists
from ..local_db import read_connection
from ..markets import interval_bounds
from ..markets.registry import Market
from ..portfolio.scope import Portfolio
from ..portfolio.rosters import known_portfolios


class Position(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    market: Market
    portfolio: Portfolio
    day: date
    expected_revision: int = Field(strict=True, ge=0, lt=2147483647)
    adoption_id: str | None
    request_id: UUID
    actor: str = Field(min_length=1, max_length=120, pattern=r"^[^\x00]+$")
    source: str = Field(min_length=1, max_length=500, pattern=r"^[^\x00]+$")
    values: list[Annotated[str, Field(max_length=48)]] = Field(min_length=24, max_length=24)


class Changed(ValueError):
    pass


def _official(conn, key):
    if not table_exists(conn, "adoptions"):
        return None
    row = conn.execute(
        """
        SELECT adoption_id, snapshot->>'unit', snapshot->'hours'
        FROM forecast.adoptions WHERE market=%s AND portfolio=%s AND delivery_date=%s AND mode='official'
        ORDER BY sequence DESC LIMIT 1
    """,
        key,
    ).fetchone()
    if not row:
        return None
    identifier, unit, hours = row
    if unit != "MWh" or len(hours) != 24:
        raise ValueError("正式采用版本需要完整的 24 段 MWh 曲线")
    for index, point in enumerate(hours):
        expected = interval_bounds(key[2], index)
        if (
            point["hour"] != index
            or point.get("adopted_mwh") is None
            or any(
                datetime.fromisoformat(point[field]) != datetime.fromisoformat(expected[field])
                for field in ("interval_start", "interval_end")
            )
        ):
            raise ValueError("正式采用版本的时段或电量无法对齐")
    return {"id": identifier, "values": [p["adopted_mwh"] for p in hours]}


def _exists(conn):
    return conn.execute("SELECT to_regclass('trading.position_versions') IS NOT NULL").fetchone()[0]


def _history(conn, key, latest_only):
    if not _exists(conn):
        return []
    versions = conn.execute(
        """
        SELECT revision, actor, source, hourly_mwh, adoption_id, saved_at FROM trading.position_versions
        WHERE market=%s AND portfolio=%s AND delivery_date=%s ORDER BY revision DESC
        LIMIT %s
    """,
        (*key, 1 if latest_only else None),
    ).fetchall()
    return [
        {
            "revision": rev,
            "actor": actor,
            "source": source,
            "values": [format(v, "f") for v in values],
            "adoption_id": linked,
            "saved_at": at,
            "total_mwh": exact_sum(values),
        }
        for rev, actor, source, values, linked, at in versions
    ]


def _difference(current, reference):
    return [
        exact_sum([left, Decimal(right).copy_negate()])
        for left, right in zip(current, reference, strict=True)
    ]


def _delivery_window(conn, key):
    """Readiness only. A trial or a candidate must never enter the official exposure calculation."""
    market, portfolio, day = key
    start = day - timedelta(days=min(7, (day - date.min).days))
    end = day + timedelta(days=min(2, (date.max - day).days))
    rows = {}
    for offset in range((end - start).days + 1):
        delivery = start + timedelta(days=offset)
        rows[delivery] = {"day": delivery, "candidate": None, "official_id": None, "position": None}
    if table_exists(conn, "candidates"):
        latest = conn.execute(
            """
            SELECT DISTINCT ON (payload->>'delivery_date') payload->>'delivery_date', candidate_id,
                   payload->'coverage', payload->>'observed_mwh', payload->'hours', payload->>'unit'
            FROM forecast.candidates
            WHERE payload->>'market'=%s AND payload->>'portfolio'=%s
              AND payload->>'delivery_date' BETWEEN %s AND %s
            ORDER BY payload->>'delivery_date', generated_at DESC, candidate_id
            """,
            (market, portfolio, start.isoformat(), end.isoformat()),
        )
        for delivery, identifier, coverage, subtotal, hours, unit in latest:
            # Older snapshots can have intervals without a stored subtotal.
            readings = {h["hour"]: h.get("observed_mwh") for h in hours or []} if unit == "MWh" else {}
            rows[date.fromisoformat(delivery)]["candidate"] = {
                "id": identifier, "coverage": coverage, "subtotal": subtotal if unit == "MWh" else None,
                "hours": [readings.get(i) for i in range(24)],
            }
    bounds = (market, portfolio, start, end)
    if table_exists(conn, "adoptions"):
        for delivery, identifier in conn.execute(
            """
            SELECT DISTINCT ON (delivery_date) delivery_date, adoption_id FROM forecast.adoptions
            WHERE market=%s AND portfolio=%s AND delivery_date BETWEEN %s AND %s AND mode='official'
            ORDER BY delivery_date, sequence DESC
            """, bounds
        ):
            rows[delivery]["official_id"] = identifier
    if _exists(conn):
        for delivery, rev, linked in conn.execute(
            """
            SELECT DISTINCT ON (delivery_date) delivery_date, revision, adoption_id FROM trading.position_versions
            WHERE market=%s AND portfolio=%s AND delivery_date BETWEEN %s AND %s
            ORDER BY delivery_date, revision DESC
            """, bounds
        ):
            rows[delivery]["position"] = {"revision": rev, "adoption_id": linked}
    return list(reversed(rows.values()))


def plan(dsn, market, portfolio, day, *, latest_only=False, include_schedule=False):
    key = (market, portfolio, day)
    with read_connection(dsn) as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        versions = _history(conn, key, latest_only)
        official = _official(conn, key)
        schedule = _delivery_window(conn, key) if include_schedule else None
    for prior in versions[1:]:
        changes = _difference(versions[0]["values"], prior["values"])
        prior["change_to_latest"] = {"hours": changes, "total_mwh": exact_sum(changes)}
    gaps = _difference(official["values"], versions[0]["values"]) if official and versions else None
    amounts = list(map(Decimal, gaps)) if gaps else []
    short = [i for i, v in enumerate(amounts) if v > 0]
    excess = [i for i, v in enumerate(amounts) if v < 0]
    return {
        **({"schedule": schedule} if include_schedule else {}),
        "versions": versions,
        "official": official,
        "gaps": gaps,
        "short_mwh": exact_sum(max(v, 0) for v in amounts),
        "excess_mwh": exact_sum(max(v.copy_negate(), 0) for v in amounts),
        "peak_short_hour": max(short, key=amounts.__getitem__, default=None),
        "peak_excess_hour": min(excess, key=amounts.__getitem__, default=None),
    }


def save(dsn, *, market, portfolio, day, expected_revision, adoption_id, request_id, actor, source, values):
    key = (market, portfolio, day)
    if len(values) != 24:
        raise ValueError("净持仓须完整填写 24 段")
    amounts = [Decimal(input_mwh(v)) for v in values]
    with psycopg.connect(dsn) as conn:
        ensure(conn, "trading.position_versions")
        from ..forecast import decisions
        decisions.lock_scope(conn, (market, portfolio, day.isoformat(), "official"))
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (str(request_id),))
        prior = conn.execute(
            """
            SELECT market, portfolio, delivery_date, revision, adoption_id, actor, source, hourly_mwh
            FROM trading.position_versions WHERE request_id=%s
        """,
            (request_id,),
        ).fetchone()
        next_revision = expected_revision + 1
        if prior:
            if prior != (*key, next_revision, adoption_id, actor, source, amounts):
                raise Changed("本次请求已保存过其他内容")
            return {"revision": next_revision}
        if portfolio not in known_portfolios(conn, market, day, datetime.now(UTC)):
            raise ValueError("该交付日没有可核对的代理组基准")
        official = _official(conn, key)
        if (official and official["id"]) != adoption_id:
            raise Changed("正式采用版本已变化，请刷新后重新核对")
        current = (
            conn.execute(
                """
            SELECT max(revision) FROM trading.position_versions WHERE market=%s AND portfolio=%s AND delivery_date=%s
        """,
                key,
            ).fetchone()[0]
            or 0
        )
        if expected_revision != current:
            raise Changed("持仓已更新，请刷新页面并核对最新值")
        conn.execute(
            """
            INSERT INTO trading.position_versions
                (market, portfolio, delivery_date, revision, request_id, actor, source, hourly_mwh, adoption_id)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """,
            (*key, next_revision, request_id, actor, source, amounts, adoption_id),
        )
        return {"revision": next_revision}


def recent_positions(conn, market):
    if not conn.execute("SELECT to_regclass('trading.position_versions') AS relation").fetchone()["relation"]:
        return []
    return conn.execute("""
        SELECT portfolio, delivery_date, revision, actor, source, saved_at
        FROM trading.position_versions WHERE market=%s
        ORDER BY saved_at DESC, portfolio, delivery_date DESC, revision DESC LIMIT 50
    """, (market,)).fetchall()
