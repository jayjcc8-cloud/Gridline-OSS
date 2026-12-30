"""Read two daily deliverables from one settlement revision and one frozen roster."""

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from decimal import Context, Decimal, localcontext

from .amounts import descending_magnitude, exact_sum
from .daily_errors import preserve_transient
from .forecast import recent_load, report_context
from .markets import day_facts, market_store, monitor, quality, read_snapshot, settlement_day_totals, weather_archive
from .markets.hainan import weather_comparison, weather_weights
from .markets.history import comparable_day_curves, curve_issue
from .portfolio.rosters import delivery_roster
from .portfolio.scope import sample_scope_issues


def _meter_checks(store, conn, context, eligible):
    """Opposite daily-total errors on two meters must not cancel at the user level."""
    counts = defaultdict(Counter)
    exceptions = []
    for row in store.monitor_readings(conn, context, [], 0):
        if row["user_code"] not in eligible:
            continue
        counts[row["source_sha256"]][row["status"]] += 1
        point, _ = monitor._native_reading(store, row)
        flags = [flag for flag in point.flags if flag != "zero"]
        if flags:
            exceptions.append({
                "user_code": point.user_code, "source_sha256": row["source_sha256"], "source_row": row["source_row"],
                "flags": flags, "received_hours": point.received_hours,
                "reported_mwh": point.reported_mwh, "observed_mwh": point.observed_mwh,
            })
    exceptions.sort(key=lambda r: (r["user_code"], r["source_sha256"], r["source_row"]))
    sources = [
        {"sha256": digest, "received_points": c.total(), "confirmed_points": c["已确认"],
         "unconfirmed_points": c["未确认"], "unknown_points": c.total() - c["已确认"] - c["未确认"]}
        for digest, c in sorted(counts.items())
    ]
    return {"received_points": sum(s["received_points"] for s in sources), "sources": sources,
            "flagged_points": len(exceptions), "exceptions": exceptions}


def _ledger(conn, day, members, complete):
    """Compare the active Hainan ledger at review time. Never use it to patch settlement."""
    if not conn.execute("SELECT to_regclass('upstream_data.user_hourly') AS tbl").fetchone()["tbl"]:
        return {"status": "unavailable"}
    rows = conn.execute("""
        SELECT u.user_code, u.hours_mwh, u.batch_id, b.content_sha256, b.fetched_at, b.row_count,
               b.checks->>'unit' AS unit
        FROM upstream_data.user_hourly u JOIN upstream_data.sync_batches b ON b.id=u.batch_id
        WHERE u.observed_date=%s AND b.dataset='user_hourly' AND b.date_from=u.observed_date
          AND b.date_to=u.observed_date ORDER BY u.user_code
    """, (day,)).fetchall()
    if not rows:
        return {"status": "no_data"}
    batch = rows[0]
    if (batch["row_count"] != len(rows) or batch["unit"] != "MWh"
            or any(row["batch_id"] != batch["batch_id"] for row in rows)):
        return {"status": "inconsistent"}
    ledger = {r["user_code"]: r["hours_mwh"] for r in rows}
    common = complete.keys() & ledger.keys()
    differences = []
    for code in sorted(common):
        hours = [hour for hour, (actual, other) in enumerate(zip(complete[code], ledger[code], strict=True))
                 if actual != other]
        if hours:
            differences.append({"user_code": code, "hours": hours})
    return {
        "status": "compared" if common else "no_common_users", "batch_id": batch["batch_id"],
        "content_sha256": batch["content_sha256"], "fetched_at": batch["fetched_at"].isoformat(),
        "received_users": len(members & ledger.keys()), "missing": sorted(members - ledger.keys()),
        "excluded_users": len(ledger.keys() - members), "compared_users": len(common),
        "different_users": len(differences), "different_hours": sum(len(d["hours"]) for d in differences),
        "differences": differences,
    }


def _peak(changes):
    """Keep the sign, break absolute ties by earliest hour, and omit flat curves."""
    return min(((i, v) for i, v in enumerate(changes) if v is not None and Decimal(v)),
               key=lambda item: descending_magnitude(item[1]), default=(None, None))


def _shape(curve, refs):
    """Match energy over shared hours. Half the absolute residual is the shifted MWh."""
    result = [None] * 24
    shared = [i for i, value in enumerate(curve) if value is not None]
    if len(refs) != monitor.REFERENCE_DAYS or len(shared) < 2:
        return result, None
    if any(curve[i] < 0 or any(ref[i] < 0 for _, ref in refs) for i in shared):
        return result, None
    # Keep the three-day sums until the final division so proportional profiles cancel exactly.
    base = {i: Decimal(exact_sum(ref[i] for _, ref in refs)) for i in shared}
    measured = Decimal(exact_sum(curve[i] for i in shared))
    reference = Decimal(exact_sum(base.values()))
    if not measured or not reference:
        return result, None
    with localcontext() as ctx:
        ctx.prec = max(28, len(measured.as_tuple().digits) + len(reference.as_tuple().digits) + 2)
        differences = {i: curve[i] * reference - base[i] * measured for i in shared}
    for i, difference in differences.items():
        result[i] = format(difference / reference, "f")
    absolute = exact_sum(Decimal(v).copy_abs() for v in result if v is not None)
    return result, format(Decimal(absolute) / 2, "f")


def _focus(users):
    """Use one complete cohort for the aggregate. Partial shapes retain their own hour count."""
    def leaders(rows, value):
        ranked = sorted((descending_magnitude(value(u)), u["user_code"]) for u in rows)
        return [code for amount, code in ranked if amount][:3]

    full = [u for u in users if u["difference_mwh"] is not None]
    hour, delta = _peak(exact_sum(u["hours"][i]["difference_mwh"] for u in full) for i in range(24))
    return {
        "compared_users": len(full), "difference_mwh": exact_sum(u["difference_mwh"] for u in full),
        "daily": leaders(full, lambda u: u["difference_mwh"]), "shape": leaders(users, lambda u: u["shape_mwh"]),
        "peak_hour": hour, "peak_difference_mwh": delta,
        "peak_users": leaders(full, lambda u: u["hours"][hour]["difference_mwh"]) if hour is not None else [],
    }


def _curve(code, status, reading, curve, refs):
    assessment = monitor._assessment(reading, curve, [exact_sum(values) for _, values in refs])
    if any(v is not None and v < 0 for v in curve):
        assessment["flags"].append("negative")
    hours = [{"hour": h, **monitor._hour_reading(curve, refs, h)} for h in range(24)]
    changes = [Decimal(h["difference_mwh"]).copy_abs() for h in hours if h["difference_mwh"] is not None]
    peak, delta = _peak(h["difference_mwh"] for h in hours)
    shape, shifted = _shape(curve, refs)
    shape_peak, shape_delta = _peak(shape)
    for h in hours:
        h["shape_difference_mwh"] = shape[h["hour"]]
    return {
        "user_code": code, "status": status, **assessment, "reference_dates": [d.isoformat() for d, _ in refs],
        "hours": hours, "compared_hours": len(changes), "hourly_absolute_difference_mwh": exact_sum(changes),
        "peak_hour": peak, "peak_difference_mwh": delta, "shape_mwh": shifted,
        "shape_peak_hour": shape_peak, "shape_peak_difference_mwh": shape_delta,
    }


def coverage(roster, context, rows):
    """Count settlement facts only. A missing file must stay distinct from a measured zero."""
    members = set(roster["members"])
    facts = {row["user_code"]: row for row in rows}
    if len(members) != len(roster["members"]) or len(facts) != len(rows):
        raise ValueError("冻结名单或结算按户汇总存在重复用户")
    issues = sample_scope_issues(roster, context["meter_scope"])
    included = [row for code, row in facts.items() if code in members and code not in issues]
    totals = settlement_day_totals(included)
    counts = {
        "expected_users": len(members), "received_users": len(included), "complete_users": totals["valid_users"],
        "missing_users": len(members - facts.keys()), "scope_users": len(issues),
        "missing_hours": 24 * len(members) - sum(h["users"] for h in totals["hours"]),
        "excluded_users": len(facts.keys() - members), "observed_mwh": totals["observed_mwh"],
    }
    complete = bool(members) and counts["complete_users"] == len(members)
    status = "complete" if complete else "partial" if rows else "no_data"
    states = {code: quality._classify(code, facts.get(code), members, issues) for code in members}
    counts.update(status=status, total_mwh=totals["total_mwh"] if complete else None,
                  zero_users=sum(state == "zero" for state in states.values()))
    return counts, totals["hours"], facts, issues, states


def _reports(roster, context, cutoff, rows, history):
    counts, hours, facts, issues, states = coverage(roster, context, rows)
    known_at = max((datetime.fromisoformat(s["known_at"]) for s in roster["sources"]), default=None)
    header = {
        "market": roster["market"], "portfolio": roster["portfolio"], "delivery_date": roster["delivery_date"],
        "cutoff": cutoff.isoformat(), "roster_version": roster["roster_version"], "roster_cutoff": roster["cutoff"],
        "roster_known_at": known_at.isoformat() if known_at else None,
        "roster_retrospective": known_at > cutoff if known_at else None,
        "settlement_revision": context["revision"], "source": "settlement", "trial": context["trial"],
        **{k: context[k] for k in ("meter_scope", "snapshot_id", "available_at", "availability_basis",
                                   "unit", "unit_status", "interval_semantics", "interval_status", "semantics_id",
                                   "source_timezone_status", "display_timezone",
                                   "availability_status", "day_type")},
    }
    users, curves = [], []
    for code in sorted(states):
        raw = facts.get(code)
        current = states[code]
        reading, curve = monitor._reading(None if code in issues else raw)
        users.append({
            "user_code": code, "meter_scope": roster["scopes"].get(code), "status": current,
            "issue": issues.get(code) or curve_issue(raw, 24),
            "values": [format(v, "f") if v is not None else None for v in curve],
            "missing_hours": [i for i, v in enumerate(curve) if v is None],
        })
        assessment = _curve(code, current, reading, curve, history.get(code, []))
        # An entirely missing daily file is one missing batch, not an incident per customer.
        if rows and current in ("absent", "scope"):
            assessment["flags"].append(current)
        curves.append(assessment)
    arrival = {**header, "summary": counts, "users": users, "hours": hours,
               "excluded": sorted(facts.keys() - states.keys())}
    # Daily high/low keeps the workbench's existing rule. A flat daily sum can conceal
    # a substantial shift between hours, so rank complete comparisons separately.
    curves.sort(key=lambda u: (u["compared_hours"] != 24, descending_magnitude(u["hourly_absolute_difference_mwh"])))
    anomalies = {
        **header, "users": curves, "reference_days": monitor.REFERENCE_DAYS, "focus": _focus(curves),
        "summary": {
            "status": counts["status"], "flagged_users": sum(bool(u["flags"]) for u in curves),
            "batch_missing": not rows, "absent_users": sum("absent" in u["flags"] for u in curves),
            "scope_users": counts["scope_users"],
            "insufficient_reference_users": sum(u["reference_count"] < monitor.REFERENCE_DAYS for u in curves),
            "compared_users": sum(u["compared_hours"] == 24 for u in curves),
        },
    }
    return arrival, anomalies


def _recent(store, conn, day, eligible, anomalies):
    """Use the preceding three calendar days of settlement without skipping a missing date."""
    days = [day - timedelta(days=i) for i in (1, 2, 3)]
    records = comparable_day_curves(store, conn, anomalies["settlement_revision"], eligible, days, 3)
    anomalies["recent_dates"] = [d.isoformat() for d in reversed(days)]
    for user in anomalies["users"]:
        curves = dict(records.get(user["user_code"], ()))
        user["recent_mwh"] = [exact_sum(curves[d]) if d in curves else None for d in reversed(days)]
        user["recent_zero"] = bool(recent_load.recent_zero_dates(curves, days[0])) if len(curves) == 3 else None


def _weather(anomalies):
    """Show provincial observations available at the settlement revision, without later backfill."""
    focus = anomalies["focus"]
    codes = set(focus["daily"] + focus["shape"] + focus["peak_users"])
    refs = {d for u in anomalies["users"] if u["user_code"] in codes for d in u["reference_dates"]}
    dates = [date.fromisoformat(d) for d in (anomalies["delivery_date"], *sorted(refs, reverse=True))]
    result = {"cutoff": anomalies["available_at"], "basis": None, "weight_version": None, "days": []}
    summaries = {}
    try:
        cutoff = datetime.fromisoformat(result["cutoff"])
        weights = weather_weights.province_weights(cutoff=cutoff)
        result.update(basis=weights["basis"], weight_version=weights["version"])
        active = weather_archive.active_cities(weights, cutoff, weather_comparison.CITY_IDS, "海南地市权重不全")
        # day_cutoffs enforces the local receipt clock in addition to the provider timestamp.
        batches = weather_archive.weather_batches(
            weather_comparison.archive_dir() / "weather_observations.csv.gz", set(dates), cutoff, active,
            forecast=False, measurements=weather_archive.measurements, merge_conflicts=weather_archive.merge_measurements,
            day_cutoffs=dict.fromkeys(dates, cutoff))
        profiles = {}
        with localcontext(Context(prec=34)):  # Match the archive's hourly weighting before daily rounding.
            for day, source, cells in batches:
                profile = weather_archive.weighted_profile(source, cells, active)
                if day not in profiles or weather_archive.coverage_rank(profile) > weather_archive.coverage_rank(profiles[day]):
                    profiles[day] = profile
        summaries = {d: report_context._daily_weather(p, weights, weights["version"]) for d, p in profiles.items()}
    except (TypeError, ValueError, KeyError, OSError, EOFError) as exc:
        preserve_transient(exc)
    keys = ("status", "temperature_c", "precipitation_mm", "source_version", "available_at")
    for day in dates:
        summary = summaries.get(day, {"status": "missing"})
        result["days"].append({"date": day.isoformat(), **{k: summary.get(k) for k in keys}})
    return result


def build_actuals(dsn, *, market, portfolio, delivery_date: date, cutoff: datetime,
                  roster_version: str | None, settlement_revision: int | None):
    """Cutoff freezes the roster, while the selected later revision supplies actuals."""
    if market != "hainan":
        raise ValueError("当前每日实绩交付仅支持海南业务盘")
    if cutoff.utcoffset() is None:
        raise ValueError("名单资料截止时间须带时区")
    store = market_store(market)
    with read_snapshot(dsn, market) as conn:
        roster = delivery_roster(conn, market, portfolio, delivery_date, cutoff, roster_version, persist=False)
        context, _, dates = monitor._context(conn, settlement_revision, delivery_date, market)
        revision = context["revision"]
        rows = day_facts(store, conn, delivery_date, revision)
        eligible = set(roster["members"]) - sample_scope_issues(roster, context["meter_scope"]).keys()
        history = comparable_day_curves(store, conn, revision, eligible, dates, monitor.REFERENCE_DAYS)
        arrival, anomalies = _reports(roster, context, cutoff, rows, history)
        arrival["meter_checks"] = _meter_checks(store, conn, context, eligible)
        complete = {r["user_code"]: r["amounts"] for r in rows
                    if r["user_code"] in eligible and not curve_issue(r, 24)}
        arrival["ledger"] = _ledger(conn, delivery_date, set(roster["members"]), complete)
        _recent(store, conn, delivery_date, eligible, anomalies)
    anomalies["weather"] = _weather(anomalies)
    return arrival, anomalies
