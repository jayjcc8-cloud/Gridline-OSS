"""Select settled reference curves as they were known at the delivery cutoff."""

from datetime import date, datetime, timedelta

from psycopg import sql

from ..sample_processing import changes, overlay

from .registry import market_profiles, registered
from . import LOCAL, cutoff_source, interval_bounds, market_store, settlement_schema


def _day_table(market):
    return sql.Identifier(settlement_schema(market), market_store(market).DAY_TABLE)


def observed_bounds(reader, market, before, revision):
    return reader.execute(sql.SQL("""
        SELECT min(reading_date) AS first, max(reading_date) AS last FROM {}
        WHERE reading_date < %s AND first_revision <= %s AND (next_revision IS NULL OR next_revision > %s)
    """).format(_day_table(market)), (before, revision, revision)).fetchone()


def observed_users(reader, market, first, last, revision):
    rows = reader.execute(sql.SQL("""
        SELECT DISTINCT {} COLLATE "C" AS code FROM {}
        WHERE reading_date BETWEEN %s AND %s
          AND first_revision <= %s AND (next_revision IS NULL OR next_revision > %s)
        ORDER BY code
    """).format(sql.Identifier(market_store(market).USER_COLUMN), _day_table(market)),
        (first, last, revision, revision)).fetchall()
    return [r["code"] for r in rows]


def _as_date(value):
    return date.fromisoformat(value) if isinstance(value, str) else value


def curve_issue(row, period_count):
    if row is None:
        return "未到件"
    if row["record_status"] != "VALID":
        return row["record_status"]
    values = row["amounts"]
    if values is None or len(values) != period_count:
        return "缺少完整分时曲线"
    missing = [str(i + 1) for i, v in enumerate(values) if v is None or not v.is_finite()]
    if missing:
        return f"缺失或无效的时段（从 1 起计）{', '.join(missing)}"
    return None


def history_limits(roster):
    """Only markets with dated customer profiles can restrict the user history."""
    market = roster.get("market")
    if market and registered(market).roster_profiles:
        return market_profiles(market).history_limits(roster)
    return {}


def comparable_history(history, limits):
    """Apply the dated roster after all settlement corrections and ledger overlays."""
    if not limits:
        return history
    return {**history, **{code: {d: row for d, row in history[code].items() if first and d >= first}
                         for code, first in limits.items() if code in history}}


def comparable_day(user, stamp):
    """Check a frozen candidate, including old candidates without a history restriction."""
    return "history_start" not in user or bool(user["history_start"] and stamp >= user["history_start"])


def latest_complete_curves(store, conn, revision, codes, windows, count, *, read_days=None):
    """Take each user's newest complete measured days from disjoint newest-first windows."""
    history = {code: [] for code in codes}
    pending = set(history)
    for start, end, dates in windows:
        if not pending:
            break
        rows = (read_days or store._user_days)(conn, end, revision, start_date=start, dates=dates, user_codes=sorted(pending))
        for row in reversed(rows):
            code = row["user_code"]
            if code in pending and curve_issue(row, 24) is None:
                history[code].append((row["reading_date"], row["amounts"]))
                if len(history[code]) == count:
                    pending.remove(code)
    return history


def comparable_day_curves(store, conn, revision, codes, dates, count, *, read_days=None):
    """Read per-user complete curves from newest-first dates of the chosen day type."""
    batches = (dates[i:i + count] for i in range(0, len(dates), count))
    windows = ((batch[-1], batch[0], batch) for batch in batches)
    return latest_complete_curves(store, conn, revision, codes, windows, count, read_days=read_days)


def window_history(connection, first, last, revision, cutoff, user_codes=None, *, market, dates=None):
    rows = market_store(market)._user_days(connection, last, revision, start_date=first,
                                           user_codes=user_codes, dates=dates)
    edits = changes(connection, market, revision, first, last, cutoff, user_codes, dates)
    history = {}
    for row in overlay(rows, edits):
        history.setdefault(row["user_code"], {})[row["reading_date"]] = row
    return history


def _intervals(delivery_date, period_count=24):
    return [interval_bounds(delivery_date, hour) for hour in range(period_count)]


def province_load_window(connection, delivery_date, cutoff, lookback_days, user_codes=None, *, market):
    """Read the latest settled window available when the prediction is made."""
    if not registered(market).province_weather:
        raise ValueError("该市场尚未接入气象选样窗口")
    source = cutoff_source(market, connection, cutoff)
    first_date, last_date = source.pop("date_from"), source.pop("date_to")
    before = min(delivery_date, cutoff.astimezone(LOCAL).date())
    if not first_date or not last_date or before <= first_date:
        source.update(window_start=None, window_end=None)
        return source, _intervals(delivery_date), [], {}
    last = min(last_date, before - timedelta(days=1))
    days_back = min(lookback_days - 1, (last - date.min).days)
    first = max(first_date, last - timedelta(days=days_back))
    days = [last - timedelta(days=i) for i in range((last - first).days + 1)]
    source.update(window_start=first.isoformat() if days else None, window_end=last.isoformat() if days else None)
    history = window_history(connection, first, last, source["revision"], cutoff, user_codes, market=market) if days else {}
    return source, _intervals(delivery_date), days, history


def reference_bounds(source, delivery_date, cutoff, lookback_days):
    """Both the common and per-user days must fit the same settled, completed window."""
    first, last = _as_date(source["date_from"]), _as_date(source["date_to"])
    before = min(delivery_date, cutoff.astimezone(LOCAL).date())
    if first is None or last is None or before == date.min:
        return None, None
    if lookback_days is not None:
        first = max(first, delivery_date - timedelta(days=min(lookback_days, (delivery_date - date.min).days)))
    return first, min(last, before - timedelta(days=1))


def forecast_history(connection, delivery_date: date, cutoff: datetime, lookback_days: int | None,
                     reference_dates: list[date] | None = None, *, user_codes=None, market,
                     source_resolver=None):
    # Reuse the settlement reader's exact user-day join and its version boundaries.
    source = (source_resolver or cutoff_source)(market, connection, cutoff)
    earliest, last = reference_bounds(source, delivery_date, cutoff, lookback_days)
    intervals = _intervals(delivery_date, source.get("period_count", 24))
    if earliest is None:
        if reference_dates:
            raise ValueError("截止时的结算版本没有已到件的参考日")
        return source, intervals, [], {}
    if reference_dates is not None:
        latest = min(delivery_date, cutoff.astimezone(LOCAL).date())
        for day in reference_dates:
            if day >= latest:
                raise ValueError(f"参考日 {day} 须在交付日之前且已在资料截止前结束")
            if not earliest <= day <= last:
                raise ValueError(f"参考日 {day} 不在截止时已到件的归档范围或指定回看窗口内")
        reference_window = sorted(reference_dates, reverse=True)
    elif earliest <= last:
        shift = (last.weekday() - delivery_date.weekday()) % 7
        reference_window = [last - timedelta(days=d) for d in range(shift, (last - earliest).days + 1, 7)]
    else:
        reference_window = []
    history = (window_history(connection, reference_window[-1], reference_window[0], source["revision"], cutoff,
                               user_codes, market=market, dates=reference_window) if reference_window else {})
    return source, intervals, reference_window, history


def sample_history(connection, cutoff, lookback_days, *, market):
    """Read the same fixed historical window for all delivery dates, newest first."""
    anchor = cutoff.astimezone(LOCAL).date()
    source = cutoff_source(market, connection, cutoff)
    window_start = anchor - timedelta(days=min(lookback_days, (anchor - date.min).days))
    if anchor == date.min:
        raise ValueError("截止日之前没有可表示的参考日")
    window_end = anchor - timedelta(days=1)
    first_date, last_date = _as_date(source.pop("date_from")), _as_date(source.pop("date_to"))
    if not first_date or not last_date:
        return source, window_start, window_end, [], {}
    first, last = max(window_start, first_date), min(window_end, last_date)
    days = [last - timedelta(days=i) for i in range((last - first).days + 1)]
    history = window_history(connection, first, last, source["revision"], cutoff, market=market) if days else {}
    return source, window_start, window_end, days, history
