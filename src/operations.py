"""Shared workbench context and cross-domain audit, each from one consistent snapshot."""

from datetime import date, datetime
from typing import Literal

from . import local_db
from .markets import LOCAL, cutoff_source, market_store, read_snapshot
from .markets.registry import Market
from .portfolio import rosters


def context(market: Market, revisions: Literal["monitor", "reports"] | None = None):
    now = datetime.now(LOCAL)
    with read_snapshot(local_db.local_connection(), market) as conn:
        portfolios = rosters.known_portfolios(conn, market, date.max, now)
        result = {"portfolios": portfolios}
        if revisions:
            result["revisions"] = []
        try:
            source = cutoff_source(market, conn, now)
        except ValueError as error:
            return {**result, "source": None, "reason": str(error)}
        if revisions:
            catalog = market_store(market).catalog_in_snapshot(conn)
            result["revisions"] = [
                {"revision": r["revision"], "date_to": r.get("snapshot_date_to", r["date_to"])}
                for r in catalog["revisions"]
                if r["available_for_" + revisions]
            ]
        return {
            **result,
            "source": {
                key: source.get(key)
                for key in (
                    "revision",
                    "available_at",
                    "availability_basis",
                    "date_to",
                    "source_timezone_status",
                    "meter_scope",
                    "unit_status",
                    "availability_status",
                    "interval_status",
                )
            },
        }


def audit(market: Market):
    from .forecast import candidates, decisions
    from .trading import positions
    with read_snapshot(local_db.local_connection(), market) as conn:
        return {
            "batches": rosters.recent_imports(conn, market),
            "broken": candidates.broken_corrections(conn, market),
            "receipts": decisions.recent_adoptions(conn, market),
            "positions": positions.recent_positions(conn, market),
        }
