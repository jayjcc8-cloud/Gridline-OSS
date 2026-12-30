"""Settlement visibility for model development, including nested historical forecasts."""

from datetime import date

from ..markets import NoReceipt, cutoff_source, market_store
from ..markets.hainan import forecast_load

__all__ = ["NoReceipt", "received_source", "receipt_times"]


def received_source(market, conn, cutoff, *, forecast_scores=False):
    source = cutoff_source(market, conn, cutoff, basis="received")
    if forecast_scores and market == "hainan":
        batches = forecast_load.batches(conn, date.min, cutoff, source["revision"])
        if batches:
            return dict(source, date_to=max(str(source["date_to"]), max(batches)), user_hourly_batches=batches)
    return source


def receipt_times(market, conn, start, now, *, delivery=None):
    """Candidate as-of times only. The effective revision still comes from received_source."""
    if start.utcoffset() is None or now.utcoffset() is None or start > now:
        raise ValueError("到件核验须使用递增且带时区的时间范围")
    query = market_store(market).RECEIPT_TIMES
    times = {r["t"] for r in conn.execute(query, (start, now, start, now)).fetchall()}
    if market == "hainan" and delivery is not None:
        times.update(r["fetched_at"] for r in conn.execute("""
            SELECT fetched_at FROM upstream_data.sync_batches
            WHERE dataset='user_hourly' AND date_from=%s AND fetched_at BETWEEN %s AND %s
        """, (delivery, start, now)))
    return sorted({start, *times, now})
