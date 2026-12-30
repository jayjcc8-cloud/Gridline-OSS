"""Market-neutral access to each market's verified settlement facts."""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from .. import local_db as database
from ..amounts import exact_sum
from .projections import projection
from .registry import (
    market_store as market_store,
    market_weather_weights as market_weather_weights,
    meter_scope as meter_scope,
    registered,
    settlement_schema as settlement_schema,
)

LOCAL = ZoneInfo("Asia/Shanghai")
HOURS = tuple(f"{hour:02}:00" for hour in range(24))


class SettlementRevisionNotFound(ValueError):
    """No matching settlement batch is available."""


class SettlementSemanticsUnavailable(ValueError):
    """The measurement unit or interval meaning was not confirmed at this cutoff."""


def interval_bounds(day, hour):
    if hour not in range(24):
        raise ValueError("小时应在 0 至 23 之间")
    if day == date.max and hour == 23:
        raise ValueError("末段结束日期超出可表示范围")
    start = datetime.combine(day, time(hour), LOCAL)
    return {"hour": hour, "interval_start": start.isoformat(),
            "interval_end": (start + timedelta(hours=1)).isoformat()}


def measured_cell(status, value):
    # A partially reported Hainan curve still carries valid totals for hours where every meter reported.
    return value if status in ("VALID", "PARTIAL") and value is not None and value.is_finite() else None


def interval_reading(row, amount, sources, **details):
    value = measured_cell(row["record_status"], amount)
    return {"user_code": row["user_code"], **details, "mwh": format(value, "f") if value is not None else None,
            "status": "observed" if value is not None else "no_data", "record_status": row["record_status"],
            "sources": sources}


def valid_revision(revision):
    return type(revision) is int and 1 <= revision <= 2147483647


def full_zero_day(values):
    """Only 24 measured zeros qualify. Missing hours and offsetting readings do not."""
    return values is not None and len(values) == 24 and all(value == 0 for value in values)


def measured_curve(row):
    values = row["amounts"]
    if row["record_status"] not in ("VALID", "PARTIAL") or values is None or len(values) != 24:
        return [None] * 24
    return [v if v is not None and v.is_finite() else None for v in values]


def settlement_day_totals(rows):
    """Roll up one market's effective user rows from one delivery date and revision."""
    curves = [measured_curve(row) for row in rows]
    users = len(rows)
    complete = sum(row["record_status"] == "VALID" and None not in curve for row, curve in zip(rows, curves, strict=True))
    hours = []
    for hour, values in enumerate(zip(*curves, strict=True) if users else [()] * 24):
        hours.append({"hour": hour, "mwh": exact_sum(values), "users": users - values.count(None)})
    status = "no_data" if not users else "observed" if complete == users else "partial"
    subtotal = exact_sum(h["mwh"] for h in hours)
    return {"users": users, "valid_users": complete, "status": status, "observed_mwh": subtotal,
            "total_mwh": subtotal if status == "observed" else None, "hours": hours}


class NoReceipt(ValueError):
    """No complete settlement revision had been received by this cutoff."""


def cutoff_source(market: str, connection, cutoff, *, basis="archive"):
    """Preserve historical archive semantics unless the caller requires verified receipt."""
    if cutoff.utcoffset() is None:
        raise ValueError("资料截止时间须带时区")
    store = market_store(market)
    if basis == "archive":
        return store.cutoff_source(connection, cutoff)
    if basis != "received":
        raise ValueError("未知的结算时间依据")
    source = store.imported_source(connection, cutoff)
    if source is None:
        raise NoReceipt(f"预测截止时{registered(market).name}结算尚无实际入库记录")
    return source


def comparison_at(dsn, market, cutoff):
    """Read both clocks in a single snapshot, without generating a new candidate."""
    result = {"market": market, "cutoff": cutoff.isoformat()}
    fields = ("revision", "snapshot_id", "available_at", "availability_basis", "semantics_id")
    with read_snapshot(dsn, market) as conn:
        for basis in ("archive", "received"):
            try:
                source = cutoff_source(market, conn, cutoff, basis=basis)
            except (NoReceipt, SettlementRevisionNotFound, SettlementSemanticsUnavailable) as exc:
                result[basis] = {"unavailable": str(exc)}
            else:
                result[basis] = {key: source[key] for key in fields}
    return result


def begin_snapshot(connection, market, *, read_only=False):
    database.begin_snapshot(connection, settlement_schema(market), read_only=read_only)


def read_snapshot(dsn, market):
    return database.read_snapshot(dsn, settlement_schema(market))


def day_facts(store, conn, day, revision):
    """Effective user curves shared by the settlement, monitoring and review views."""
    return projection(conn, ("day_facts", day, revision), lambda: store._user_days(conn, day, revision))


def settlement_day(market, dsn, delivery_date, revision):
    store = market_store(market)
    with store._read(dsn) as conn:
        snapshot = store._snapshot(conn, revision)
        totals = projection(conn, ("settlement_day", market, revision, delivery_date),
                            lambda: settlement_day_totals(day_facts(store, conn, delivery_date, revision)))
    return {**snapshot, "date": delivery_date.isoformat(), "revision": revision, **totals}


def settlement_interval(market, dsn, delivery_date, revision, hour, *, user_code=None):
    interval = interval_bounds(delivery_date, hour)
    store = market_store(market)
    with store._read(dsn) as conn:
        snapshot = store._snapshot(conn, revision)
        key = ("settlement_interval", market, delivery_date, revision, hour, user_code)
        rows = projection(conn, key, lambda: store._interval_rows(conn, snapshot, delivery_date, revision, hour, user_code))
    return {**snapshot, "date": delivery_date.isoformat(), "revision": revision, **interval, "rows": rows}


def user_names(market, dsn, revision, codes=None):
    store = market_store(market)
    with store._read(dsn) as conn:
        snapshot = store._snapshot(conn, revision)
        names = store._names(conn, snapshot, revision, codes)
    return {"revision": revision, "snapshot_id": snapshot["snapshot_id"], "names": names}


def frozen_days(market, dsn, dates, revision, snapshot_id, user_code):
    store = market_store(market)
    with store._read(dsn) as conn:
        if not snapshot_id or store._reference_snapshot_id(conn, revision) != snapshot_id:
            raise ValueError("结算修订与候选冻结的来源快照不一致，无法核对原始样本")
        days = sorted({date.fromisoformat(d) for d in dates})
        rows = store._user_days(conn, days[-1], revision, user_code=user_code,
                                start_date=days[0], dates=days) if days else []
    return {row["reading_date"].isoformat(): row for row in rows}


def frozen_source_id(connection, snapshot, cutoff):
    return market_store(snapshot["market"]).frozen_source_id(connection, snapshot, cutoff)
