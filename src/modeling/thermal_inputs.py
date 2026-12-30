"""Check that weather and settlement comparisons use the original cutoff."""

from datetime import datetime

from ..markets import LOCAL
from ..markets.day_types import known_day_type
from ..markets.history import observed_bounds
from .settlement_clock import received_source


def source_at(conn, market, day, stamp):
    cutoff = datetime.fromisoformat(stamp["cutoff"])
    source = received_source(market, conn, cutoff)
    end = observed_bounds(conn, market, cutoff.astimezone(LOCAL).date(), source["revision"])["last"]
    if (stamp["input_revision"] != source["revision"] or source["snapshot_id"] != stamp["snapshot_id"]
            or not end < cutoff.astimezone(LOCAL).date() < day or stamp["last"] != str(end)
            or source["unit"] != "MWh" or source.get("interval_semantics", "HOUR_STARTING") != "HOUR_STARTING"
            or datetime.fromisoformat(source["available_at"]) > cutoff
            or stamp["target_kind"] != known_day_type(day, cutoff)):
        raise ValueError("结算修订、时间或日历与原试验不符")
    return source
