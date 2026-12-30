"""Walk forward by delivery date. Both weekday baselines use the same complete users."""

from collections import Counter
from datetime import date, datetime, time, timedelta

from ..amounts import exact_sum
from ..forecast import metrics
from ..forecast.reference_model import model_user
from ..markets import LOCAL, day_facts, market_store
from ..markets.history import curve_issue, forecast_history
from ..markets.quality import negative_readings
from ..portfolio.rosters import resolve
from ..portfolio.scope import member_scope_issue
from .settlement_clock import received_source

METHODS = (1, 4)


def _totals(curves):
    return [exact_sum(hour) for hour in zip(*curves, strict=True)]


def _day(conn, market, portfolio, day, revision, actual_source):
    cutoff = datetime.combine(day - timedelta(days=1), time(21), LOCAL)
    roster = resolve(conn, market, portfolio, day, cutoff, persist=False)
    if not roster["members"]:
        raise ValueError("截止时没有有效代理用户")
    source, _, dates, history = forecast_history(
        conn, day, cutoff, 28, market=market, user_codes=roster["members"], source_resolver=received_source
    )
    scope = source["meter_scope"]
    if (
        actual_source["unit"] != "MWh"
        or source["unit"] != "MWh"
        or actual_source["interval_semantics"] != "HOUR_STARTING"
        or source.get("interval_semantics", "HOUR_STARTING") != "HOUR_STARTING"
        or actual_source["meter_scope"] != scope
    ):
        raise ValueError("实际与预测计量口径不一致")
    facts = {row["user_code"]: row for row in day_facts(market_store(market), conn, day, revision)}
    actuals, excluded, references = {}, Counter(), Counter()
    predictions = {n: [] for n in METHODS}
    for code in roster["members"]:
        if member_scope_issue(roster, code, scope):
            excluded["scope"] += 1
        elif code not in facts:
            excluded["absent"] += 1
        elif curve_issue(facts[code], 24):
            excluded["partial"] += 1
        else:
            curves = [model_user(code, scope, None, dates, history.get(code, {}), 24, n, 1) for n in METHODS]
            if any(c["gap"] for c in curves):
                excluded["history"] += 1
                continue
            actuals[code] = facts[code]["amounts"]
            for n, curve in zip(METHODS, curves, strict=True):
                predictions[n].append(curve["values"])
            references.update(curves[-1]["reference_dates"])
    result = {
        "members": len(roster["members"]),
        "covered": len(actuals),
        "excluded": excluded,
        "references": [{"day": d, "users": references[d.isoformat()]} for d in dates],
        "input_revision": source["revision"],
        "cutoff": cutoff,
        "roster_version": roster["roster_version"],
    }
    if not actuals:
        reason = "无同时具备合格参考日和完整实绩的用户" if facts else "该修订未收到当日实绩"
        return {**result, "reason": reason}
    actual = _totals(actuals.values())
    hours = [metrics.paired_hours(actual, _totals(predictions[n])) for n in METHODS]
    absolute = [metrics.summarize(points)["absolute_mwh"] for points in hours]
    return {**result, "hours": hours, "absolute": absolute, "negative": negative_readings(actuals.items())}


def evaluate(conn, market, portfolio, end, days, revision):
    if end >= datetime.now(LOCAL).date() or (end - date.min).days < days:
        raise ValueError("回测须选已结束的交付日，并保留前一天作为资料截止日")
    actual_source = market_store(market)._snapshot(conn, revision)
    rows = []
    for offset in range(days):
        day = end - timedelta(days=offset)
        try:
            result = _day(conn, market, portfolio, day, revision, actual_source)
        except ValueError as error:
            result = {"reason": str(error)}
        rows.append({"day": day, **result})
    eligible = [row["hours"] for row in rows if "hours" in row]
    profiles = [metrics.profile(list(group)) for group in zip(*eligible, strict=True)]
    return {
        "rows": rows,
        "eligible": len(eligible),
        "revision": revision,
        "mae": [p["mae"] for p in profiles],
        "profiles": profiles,
    }
