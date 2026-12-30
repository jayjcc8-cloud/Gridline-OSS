"""Diagnose original settlement facts against the membership effective on each delivery day."""

from collections import Counter, defaultdict
from datetime import date, timedelta

from ..portfolio import rosters
from ..portfolio.scope import sample_scope_issues
from . import day_facts, market_store, measured_curve, settlement_day_totals
from .day_types import known_day_type
from .history import curve_issue


def negative_readings(curves, *, detail=False):
    """Flag measured user-hours without discarding a signed reading or changing coverage."""
    points = [
        (value, code, hour)
        for code, curve in curves
        for hour, value in enumerate(curve)
        if value is not None and value < 0
    ]
    if not points:
        return None
    selected = sorted(points) if detail else [min(points)]
    return {
        "users": len({code for _, code, _ in points}),
        "count": len(points),
        "points": [{"user_code": code, "hour": hour, "mwh": format(v, "f")} for v, code, hour in selected],
    }


def _classify(code, row, members, issues):
    if not members:
        return "unknown"
    if code not in members:
        return "outside"
    if code in issues:
        return "scope"
    if not row:
        return "absent"
    if curve_issue(row, 24):
        return "partial"
    return "complete" if any(row["amounts"]) else "zero"


def assess(conn, market, portfolio, day, revision, cutoff, *, days=1, focus=None):
    """The window shares one revision and knowledge cutoff. Never turn a missing batch into user incidents."""
    start = day - timedelta(days=min(days - 1, (day - date.min).days))
    focus = focus or day
    if not start <= focus <= day:
        raise ValueError("核查日须在所选统计窗口内")
    store = market_store(market)
    snapshot = store._snapshot(conn, revision)
    try:
        changes = rosters.resolve_span(conn, market, portfolio, start, day, cutoff, persist=False)
    except rosters.NoRosterBaseline:
        changes = {start: None}
    by_day = defaultdict(dict)
    if start == day:
        by_day[day] = {r["user_code"]: r for r in day_facts(store, conn, day, revision)}
    else:
        for row in store._user_days(conn, day, revision, start_date=start):
            by_day[row["reading_date"]][row["user_code"]] = row

    occurrences = defaultdict(list)
    exceptions, trend = [], []
    focused_negative = None
    roster, members, issues = None, set(), {}
    for offset in range((day - start).days + 1):
        current = start + timedelta(days=offset)
        if current in changes:
            roster = changes[current]
            members = set(roster["members"]) if roster else set()
            issues = sample_scope_issues(roster, snapshot["meter_scope"]) if members else {}
        raw = by_day[current]
        negative = negative_readings(
            ((code, measured_curve(row)) for code, row in raw.items()), detail=current == focus
        )
        if current == focus:
            focused_negative = negative
        counts = Counter()
        for code in members | raw.keys() if raw else ():
            row = raw.get(code)
            status = _classify(code, row, members, issues)
            counts[status] += 1
            if status == "complete":
                continue
            dates = occurrences[code, status]
            dates.append(current)
            if current == focus:
                curve = measured_curve(row) if row else [None] * 24
                missing = [i for i, value in enumerate(curve) if value is None]
                issue = issues.get(code)
                if status == "partial" and not missing:
                    issue = "24 段有读数，原始日记录未通过完整性检查"
                exceptions.append(
                    {
                        "user_code": code,
                        "status": status,
                        "missing": missing,
                        "issue": issue,
                        "dates": dates,
                    }
                )
        trend.append(
            {
                "day": current,
                "members": len(members) if roster else None,
                "received": len(raw),
                "negative_users": negative["users"] if negative else 0,
                "counts": counts,
            }
        )
    exceptions.sort(key=lambda row: (-len(row["dates"]), row["user_code"]))
    if exceptions:
        names = store._names(conn, snapshot, revision, [row["user_code"] for row in exceptions])
        for row in exceptions:
            row["name"] = names.get(row["user_code"])
    return {
        **trend[(focus - start).days],
        "revision": revision,
        "exceptions": exceptions,
        "cutoff": cutoff,
        "negative": focused_negative,
        "trend": trend,
    }


def portfolio_actuals(conn, market, portfolio, day, revision, cutoff, *, days=14):
    """Sum each delivery day's eligible arrived readings into 24 hour columns."""
    if days < 1:
        raise ValueError("统计天数应为正整数")
    start = day - timedelta(days=min(days - 1, (day - date.min).days))
    store = market_store(market)
    snapshot = store._snapshot(conn, revision)
    try:
        changes = rosters.resolve_span(conn, market, portfolio, start, day, cutoff, persist=False)
    except rosters.NoRosterBaseline:
        changes = {start: None}
    by_day = defaultdict(dict)
    for row in store._user_days(conn, day, revision, start_date=start):
        by_day[row["reading_date"]][row["user_code"]] = row

    rows, roster, members, issues = [], None, set(), {}
    for offset in range((day - start).days + 1):
        current = start + timedelta(days=offset)
        if current in changes:
            roster = changes[current]
            members = set(roster["members"]) if roster else set()
            issues = sample_scope_issues(roster, snapshot["meter_scope"]) if members else {}
        eligible = members - issues.keys() if roster else set()
        facts = [row for code, row in by_day[current].items() if code in eligible]
        totals = settlement_day_totals(facts)
        rows.append(
            {
                "date": current.isoformat(),
                "day_type": known_day_type(current, cutoff),
                "status": totals["status"],
                "members": len(members) if roster else None,
                "eligible": len(eligible) if roster else None,
                "scope_excluded": len(issues),
                "received": totals["users"],
                "complete": totals["valid_users"],
                "observed_mwh": totals["observed_mwh"],
                "values": [hour["mwh"] for hour in totals["hours"]],
            }
        )
    return {
        "market": market,
        "portfolio": portfolio,
        "revision": revision,
        "start": start.isoformat(),
        "end": day.isoformat(),
        "cutoff": cutoff,
        "days": rows,
    }
