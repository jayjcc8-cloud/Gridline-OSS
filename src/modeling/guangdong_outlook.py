"""Read-only Guangdong outlook. Partial curves cannot enter candidate or score storage."""

from dataclasses import replace
from datetime import datetime
from decimal import Decimal

from ..amounts import exact_sum
from ..forecast import periods, similar
from ..markets import LOCAL
from ..markets.history import observed_users
from ..portfolio import rosters
from ..versions import fingerprint
from . import similar_base, similar_convergence, similar_decision
from .load_patterns import DAY

MARKET = "guangdong"
PORTFOLIO = "广东零售"
LAGS = (5, 6, 7)
MIN_COHORT = 100


def unknown_absences(conn, pack, window):
    """Monthly absence is not evidence of zero for a never-observed account."""
    unknown = {u for u in pack.get("month_absent", ()) if not window.history.get(u)}
    if not unknown:
        return set()
    source = window.source
    observed = observed_users(conn, MARKET, source["date_from"], window.received, source["revision"])
    return unknown.difference(observed)


def _pack(window, limit):
    def build(current):
        return similar_base.operational_pack(current, MARKET, PORTFOLIO, max_gap_days=limit)

    try:
        return build(window), 0
    except similar_decision.NoReference as error:
        # A new book can contain many users with no load history. Do not lower
        # either coverage threshold or turn incomplete readings into zeros.
        if error.decision["reasons"][0]["code"] != "coverage":
            raise
        missing = sorted(u for u in window.cities if not window.history.get(u) and u not in window.issues)
        if not missing or len(missing) == len(window.cities):
            raise
        subset = replace(window, origin=dict(window.origin, ranking_excluded=missing))
        result = build(subset)
        if not set(missing) <= result["results"]["similar"]["missing"].keys():
            raise ValueError("广东缺样试算不得为无历史用户补量")
        return result, len(missing)


def _day(conn, day, cutoff, limit):
    base = {"day": str(day), "status": "blocked", "total_mwh": None, "covered": 0}
    try:
        roster = rosters.resolve(conn, MARKET, PORTFOLIO, day, cutoff, persist=False)
        base["members"] = len(roster["members"])
        if not roster["members"]:
            return dict(base, reason="empty_roster")
        window = similar_base.prepare(conn, MARKET, PORTFOLIO, day, cutoff, operational=True,
                                      version=similar_base.VERSION)
        pack, excluded = _pack(window, limit)
    except rosters.NoRosterBaseline:
        return dict(base, reason="missing_roster")
    except similar_decision.NoReference as exc:
        return dict(base, reason=exc.decision["reasons"][0]["code"])
    base.update(input_revision=window.source["revision"], through=str(window.end),
                cohort=fingerprint(sorted(roster["members"])))
    if pack["pool_trial"]["status"] != "trial":
        return dict(base, reason="missing_weather_pool")
    users, meta = similar.from_pack(roster, pack, window.history, window.valid, similar_convergence.VERSION, limit)
    plan = meta["similar_days"]
    unknown = unknown_absences(conn, pack, window)
    if unknown:
        users = [dict(user_code=u["user_code"], gap="无同编号历史", values=[None] * 24)
                 if u["user_code"] in unknown else u for u in users]
    coverage, hours = periods.curve_totals(users)
    return dict(base, **coverage, subtotal_hours=hours,
                status="complete" if coverage["total_mwh"] is not None else "partial",
                ranking_excluded=excluded, weighted=sum("reference_weights" in u for u in users),
                zeroed=plan["zeroed"], month_absent=len(plan["month_absent"]) - len(unknown),
                fallbacks=plan["fallbacks"])


def preview(conn, cutoff):
    """Use one read snapshot for a seven-day preview with independent daily gaps."""
    today = cutoff.astimezone(LOCAL).date()
    return {
        "as_of": cutoff.isoformat(), "method": similar_convergence.VERSION, "unit": "MWh",
        "days": [_day(conn, today + i * DAY, cutoff,
                      similar_convergence.LIMIT if i == 1 else periods.MULTI_DAY_MAX_GAP_DAYS)
                 for i in range(1, 8)],
    }


def fixed_summary(report, day, cutoff):
    """Expose the real freeze time and compare the two full, matching workbench forecasts."""
    fixed = next((r for r in report["rows"] if r.get("fixed_cutoff") and r["day"] == str(day)
                  and datetime.fromisoformat(r["cutoff"]) == cutoff), None)
    result = {"day": str(day), "cutoff": cutoff.isoformat()}
    if not fixed:
        return dict(result, status="waiting" if datetime.fromisoformat(report["checked_at"]) < cutoff else "blocked")
    result.update({k: fixed[k] for k in (
        "frozen_at", "ml_frozen_at", "input_revision", "through", "roster", "common",
        "coverage", "totals", "fallbacks", "zeroed", "month_absent",
    )})
    paired = fixed["ml_frozen_at"] and "workbench" in fixed["totals"]
    result["status"] = "paired" if paired else "unpaired"
    if fixed["common"] < fixed["roster"]:
        return dict(result, subtotals=fixed["totals"], totals=None)
    if "workbench" not in fixed["totals"]:
        return result
    result["weighted"] = (fixed["common"] - sum(fixed["fallbacks"].values())
                          - fixed["zeroed"] - fixed["month_absent"])
    latest = report["outlook"]["days"][0]
    if (latest["day"] == str(day) and latest["status"] == "complete" and latest["cohort"] == fixed["cohort"]
            and report["outlook"]["method"] == fixed["methods"]["workbench"]):
        delta = similar_decision.hourly_difference(list(map(Decimal, latest["subtotal_hours"])),
                                                   list(map(Decimal, fixed["hourly"]["workbench"])))
        changes = delta.pop("hourly_change_mwh")
        delta["absolute_change_mwh"] = exact_sum(Decimal(x).copy_abs() for x in changes)
        result["latest_change"] = delta
    return result
