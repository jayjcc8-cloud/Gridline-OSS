"""Resolve settlement labels for a frozen user cohort without filling gaps."""

from ..markets import market_store
from ..markets.history import curve_issue
from . import preprocessing


def actuals(conn, market, day, users, source):
    rows = market_store(market)._user_days(conn, day, source["revision"], user_codes=sorted(users))
    return measured(market, day, users, {row["user_code"]: row for row in rows})


def measured(market, day, users, by_user):
    values, issues = {}, {}
    for u in sorted(users):
        row = by_user.get(u)
        reason = curve_issue(row, 24)
        if reason:
            issues[u] = reason
        elif preprocessing.export_error(market, day, row["amounts"]):
            issues[u] = "交易中心导出异常"
        else:
            values[u] = row["amounts"]
    return values, issues
