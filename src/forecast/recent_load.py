"""Compare each forecast user's reference load with settlement available at its own cutoff."""

from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext

from ..markets import LOCAL, frozen_source_id, full_zero_day, market_store
from ..markets.day_types import known_day_type
from ..markets.history import comparable_day, latest_complete_curves, observed_bounds
from ..samples import observation
from ..markets.projections import projection
from ..amounts import descending_magnitude, display_mwh, exact_sum


DAY = timedelta(days=1)


def _window(store, conn, market, before, revision, codes):
    bounds = observed_bounds(conn, market, before, revision)
    latest = bounds["last"]

    def windows():
        end, span = latest, 3
        while end is not None and end >= bounds["first"]:
            start = end - min(span - 1, (end - bounds["first"]).days) * DAY
            yield start, end, None
            if start == bounds["first"]:
                break
            end, span = start - DAY, 28

    return latest, latest_complete_curves(store, conn, revision, codes, windows(), 3)


def recent_zero_dates(curves, latest):
    """Require three consecutive full days ending on the market's latest settlement date."""
    dates = [latest - 2 * DAY, latest - DAY, latest]
    if all(full_zero_day(curves.get(d)) for d in dates):
        return dates
    return []


def _assess(user, days, latest):
    days = [(day, curve) for day, curve in days if comparable_day(user, str(day))]
    if len(days) < 3:
        return "insufficient_days", None
    days = sorted(days)
    dates = [d for d, _ in days]
    curves = [curve for _, curve in days]
    totals = [exact_sum(curve) for curve in curves]
    measured = Decimal(exact_sum(totals))
    values = user["values"]
    reference = exact_sum(values) if len(values) == 24 and None not in values else None
    base = Decimal(reference) if reference is not None else None
    zero = recent_zero_dates(dict(days), latest)
    difference = None
    if base is not None:
        with localcontext() as ctx:
            ctx.prec = max(28, max(base.adjusted(), measured.adjusted()) -
                           min(base.as_tuple().exponent, measured.as_tuple().exponent) + 4)
            difference = measured - 3 * base
            outside = abs(difference) * 10 > abs(base) * 3
    # Compare unrounded totals. An exact 10% difference is inside the threshold.
    if zero:
        kind = "recent_zero"
    elif base is None or (base == 0 and measured != 0):
        return "no_comparable_reference", None
    elif outside:
        kind = "deviation"
    else:
        return "within_threshold", None
    return kind, {
        "user_code": user["user_code"], "kind": kind, "dates": [d.isoformat() for d in dates],
        "daily_mwh": totals, "reference_mwh": reference, "mean_mwh": format(measured / 3, "f"),
        "difference_mwh": format(difference / 3, "f") if difference is not None else None,
        "deviation_pct": format(difference * 100 / abs(3 * base), "f") if base else None,
        "suggested_hours": [display_mwh(Decimal(exact_sum(hour)) / 3) for hour in zip(*curves, strict=True)],
    }


def assess(dsn, snapshot, users):
    market, revision = snapshot["market"], snapshot.get("settlement_revision")
    scope = (snapshot.get("input") or {}).get("meter_scope")
    eligible = {u["user_code"]: u for u in users if scope and u.get("meter_scope") == scope}
    out = {"settlement_revision": revision, "latest_date": None, "reason": None, "flags": [], "unassessed": [],
           "counts": {"recent_zero": 0, "deviation": 0, "insufficient_days": 0, "no_comparable_reference": 0,
                      "within_threshold": 0, "scope_unresolved": len(users) - len(eligible)}}
    if not snapshot.get("cutoff") or revision is None:
        out["reason"] = "历史版本缺少冻结的资料截止时间或结算修订"
        return out
    cutoff = datetime.fromisoformat(snapshot["cutoff"])
    delivery = date.fromisoformat(snapshot.get("delivery_date") or snapshot["start_date"])
    before = min(delivery, cutoff.astimezone(LOCAL).date())
    store = market_store(market)
    with store._read(dsn) as conn:
        if not frozen_source_id(conn, snapshot, cutoff):
            out["reason"] = "无法核对本版在资料截止时的冻结结算修订"
            return out
        inputs = [(code, user["values"], bool(user.get("month_absent"))) for code, user in eligible.items()]
        unresolved = [u["user_code"] for u in users if u["user_code"] not in eligible]
        limits = {code: u["history_start"] for code, u in eligible.items() if "history_start" in u}
        key = ("recent_load", market, revision, before, inputs, unresolved, limits)
        return projection(conn, key, lambda: _assess_users(store, conn, market, before, revision, eligible, unresolved, out))


def _assess_users(store, conn, market, before, revision, eligible, unresolved, out):
    absent = sorted(code for code, user in eligible.items() if user.get("month_absent"))
    if absent:
        out["month_absent"] = absent
        out["counts"]["month_absent"] = len(absent)
        eligible = {code: user for code, user in eligible.items() if not user.get("month_absent")}
    latest, history = _window(store, conn, market, before, revision, eligible)
    if latest is None:
        out["reason"] = "资料截止前没有已到件的结算日"
    else:
        out["latest_date"] = latest.isoformat()
    for code, user in eligible.items():
        kind, row = _assess(user, history[code], latest)
        out["counts"][kind] += 1
        if row:
            out["flags"].append(row)
        elif kind in ("insufficient_days", "no_comparable_reference"):
            out["unassessed"].append({"user_code": code, "reason": kind})
    out["unassessed"].extend({"user_code": code, "reason": "scope_unresolved"} for code in unresolved)
    out["flags"].sort(key=lambda r: (r["kind"] != "recent_zero", descending_magnitude(r["difference_mwh"]),
                                     r["user_code"]))
    return out


def history(dsn, snapshot, user_code, *, days=15):
    """The user's own settled hourly curves ending at the candidate's latest known day.

    The window is read at the candidate's frozen settlement revision and cutoff, so
    it shows exactly what the trader could see when the reference days were chosen.
    Missing and partial days stay in the calendar grid instead of being skipped.
    """
    if type(days) is not int or not 1 <= days <= 31:
        raise ValueError("对照天数须为 1 至 31 的整数")
    users = {row["user_code"]: row for row in snapshot.get("users", [])}
    user = users.get(user_code)
    if user is None:
        raise LookupError("该用户不在此候选的冻结范围内")
    out = {
        "user_code": user_code, "market": snapshot.get("market"),
        "name": (snapshot.get("roster_reconciliation") or {}).get("names", {}).get(user_code),
        "settlement_revision": snapshot.get("settlement_revision"),
        "latest_date": None, "window_start": None, "reason": None,
        "reference_dates": user.get("reference_dates", []),
        "model_values": user.get("values"), "days": [],
    }
    if user.get("reference_segments"):
        out["reference_segments"] = user["reference_segments"]
    if not snapshot.get("cutoff") or snapshot.get("settlement_revision") is None or not snapshot.get("delivery_date"):
        out["reason"] = "历史版本缺少冻结的资料截止时间、结算修订或交付日"
        return out
    cutoff = datetime.fromisoformat(snapshot["cutoff"])
    delivery = date.fromisoformat(snapshot["delivery_date"])
    before = min(delivery, cutoff.astimezone(LOCAL).date())
    store = market_store(snapshot["market"])
    with store._read(dsn) as conn:
        if not frozen_source_id(conn, snapshot, cutoff):
            out["reason"] = "无法核对本版在资料截止时的冻结结算修订"
            return out
        bounds = observed_bounds(conn, snapshot["market"], before, snapshot["settlement_revision"])
        latest = bounds["last"]
        if latest is None or bounds["first"] is None:
            out["reason"] = "资料截止前没有已到件的结算日"
            return out
        first = max(bounds["first"], latest - timedelta(days=days - 1))
        if not comparable_day(user, str(latest)):
            out["reason"] = "合同主体变更或待核，暂无可比实绩"
            return out
        if user.get("history_start"):
            first = max(first, date.fromisoformat(user["history_start"]))
        rows = store._user_days(conn, latest, snapshot["settlement_revision"],
                                start_date=first, user_codes=[user_code])
    by_day = {row["reading_date"]: row for row in rows}
    reference = set(out["reference_dates"])
    if "reference_segments" in out:
        reference = {d for segment in out["reference_segments"] if not segment["gap"] and not user.get("zeroed")
                     for d in segment["reference_dates"]}
    out["latest_date"], out["window_start"] = latest.isoformat(), first.isoformat()
    for offset in range((latest - first).days + 1):
        day = first + timedelta(days=offset)
        sample = observation((day, user_code), by_day.get(day), None)
        total = exact_sum(sample["values"]) if sample["status"] == "complete" else None
        out["days"].append({
            "date": day.isoformat(), "day_type": known_day_type(day, cutoff),
            "status": sample["status"], "record_status": sample["record_status"], "values": sample["values"],
            "total_mwh": total, "reference": day.isoformat() in reference,
        })
    return out
