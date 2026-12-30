"""Check received usage against comparable days. Meter evidence stays on its file revision."""

from datetime import date, datetime, time, timedelta
from decimal import Decimal, localcontext
from functools import partial
from typing import Literal, NamedTuple

from ..amounts import descending_magnitude, exact_difference, exact_sum
from ..sample_processing import changes
from .projections import projection
from . import LOCAL, day_facts, market_store, measured_curve, settlement_day_totals
from .history import comparable_day_curves
from .day_types import known_day_type


PROFILE_DAYS = 25
HISTORY_DAYS = 14
REFERENCE_DAYS = 3
MeterFilter = Literal["flagged", "all", "missing_hours", "daily_check", "invalid", "negative", "zero", "high", "low"]


def _context(conn, revision, selected_date, market="guangdong"):
    source, observed, end = market_store(market).monitor_source(conn, revision, include_received_dates=True)
    return _date_context(source, observed, end, selected_date, market)


def _date_context(source, observed, end, selected_date, market):
    received = source.pop("received_dates")
    latest = received[0] if received else None
    day = selected_date or latest or end
    if day is None:
        raise ValueError("该修订尚无结算日期")
    cutoff = source.get("actuals_at") or (datetime.fromisoformat(source["available_at"]) if source["available_at"]
                                         else datetime.combine(day, time.max, LOCAL))
    kind = known_day_type(day, cutoff)
    candidates = [d for d in received if d < day and kind and known_day_type(d, cutoff) == kind]
    context = {**source, "market": market, "date": day, "day_type": kind,
               "latest_received_date": latest, "latest_observed_date": observed}
    return context, cutoff, candidates


def _usage_context(store, conn, market, selected_date, revision, actuals_at):
    """An explicit file revision stays file-only unless the board also pins a ledger cutoff."""
    source, observed, end = store.monitor_source(conn, revision, include_received_dates=True)
    read_days = store._user_days
    batches = {}
    if hasattr(store, "monitor_batches") and (revision is None or actuals_at is not None):
        now = datetime.now(LOCAL)
        at = actuals_at or now
        if at.utcoffset() is None or at > now:
            raise ValueError("逐户实绩截止须带时区且不晚于当前时间")
        batches = store.monitor_batches(conn, source["revision"], at)
        if batches:
            ledger_dates = set(map(date.fromisoformat, batches))
            files = source["received_dates"]
            source.update(actuals_at=at, latest_file_date=files[0] if files else None,
                          received_dates=sorted(ledger_dates.union(files), reverse=True))
            observed = max(ledger_dates | ({observed} if observed else set()))
            read_days = partial(store.monitor_days, batches=batches, cutoff=at)
    context, cutoff, dates = _date_context(source, observed, end, selected_date, market)
    if batches:
        context["user_hourly_batch"] = batches.get(str(context["date"]))
    return context, cutoff, dates, read_days, batches


def _reading(row):
    values = measured_curve(row) if row else [None] * 24
    count = sum(v is not None for v in values)
    if row is None:
        status = "absent"
    elif row["record_status"] not in ("VALID", "PARTIAL"):
        status = "invalid"
    elif row["record_status"] == "VALID" and count == 24:
        status = "complete"
    else:
        status = "partial"
    observed = exact_sum(values)
    return {"current_status": status, "record_status": row["record_status"] if row else None,
            "received_hours": count, "observed_mwh": observed,
            "current_mwh": observed if status == "complete" else None}, values


def _comparison(current, reference_total):
    """Keep small deltas when a high-precision reading is close to its three-day mean."""
    if current is None:
        return format(reference_total / REFERENCE_DAYS, "f"), None, None, None
    with localcontext() as ctx:
        ctx.prec = max(28, max(current.adjusted(), reference_total.adjusted())
                       - min(current.as_tuple().exponent, reference_total.as_tuple().exponent) + 5)
        delta = current * REFERENCE_DAYS - reference_total
        rate = format(abs(delta) * 100 / abs(reference_total), "f") if reference_total else None
        flag = None
        if reference_total and abs(delta) * 10 > abs(reference_total):
            flag = "high" if delta > 0 else "low"
        return format(reference_total / REFERENCE_DAYS, "f"), format(delta / REFERENCE_DAYS, "f"), rate, flag


def _assessment(reading, curve, reference_totals):
    flags = []
    status = reading["current_status"]
    if status == "partial":
        flags.append("missing_hours" if reading["received_hours"] < 24 else "daily_check")
    elif status == "invalid":
        flags.append("invalid")
    if reading["received_hours"] == 24 and all(v == 0 for v in curve):
        flags.append("zero")
    mean = difference = rate = None
    if len(reference_totals) == REFERENCE_DAYS:
        total = Decimal(exact_sum(reference_totals))
        current = reading["current_mwh"]
        mean, difference, rate, flag = _comparison(Decimal(current) if current is not None else None, total)
        if flag:
            flags.append(flag)
    return {**reading, "flags": flags, "reference_count": len(reference_totals), "reference_mwh": mean,
            "difference_mwh": difference, "deviation_pct": rate}


def _hour_reading(curve, refs, hour):
    value = curve[hour]
    mean = delta = None
    if len(refs) == REFERENCE_DAYS:
        mean, delta, _, _ = _comparison(value, Decimal(exact_sum(c[hour] for _, c in refs)))
    return {"current_mwh": format(value, "f") if value is not None else None,
            "reference_mwh": mean, "difference_mwh": delta}


class NativeReading(NamedTuple):
    """A compact daily ledger row. The chart and workbook evidence load on selection."""
    user_code: str
    user_name: str | None
    account: str | None
    meter: str | None
    meter_name: str | None
    flags: list[str]
    received_hours: int
    observed_mwh: str | None
    reported_mwh: str | None
    reference_count: int
    reference_mwh: str | None
    difference_mwh: str | None
    deviation_pct: str | None

    def payload(self, identity_fields):
        return {**self._asdict(), "identity": {k: getattr(self, k) for k in identity_fields}}


def _native_reading(store, row):
    reading, curve = _reading(row)
    daily = row.get("daily_amount")
    reported = daily if daily is not None and daily.is_finite() else None
    daily_check = store.MONITOR_HAS_DAILY_TOTAL and (
        reported is None or (reading["received_hours"] == 24 and reported != Decimal(reading["observed_mwh"])))
    if daily_check:
        reading.update(current_status="partial", current_mwh=None)
    assessment = _assessment(reading, curve, row["reference_totals"] or [])
    flags = assessment["flags"]
    if daily_check and "daily_check" not in flags:
        flags.append("daily_check")
    if any(v is not None and v < 0 for v in curve):
        flags.append("negative")
    return NativeReading(row["user_code"], row.get("user_name"), row.get("account"), row.get("meter"),
                         row.get("meter_name"), flags, reading["received_hours"], reading["observed_mwh"],
                         format(reported, "f") if reported is not None else None, assessment["reference_count"],
                         assessment["reference_mwh"], assessment["difference_mwh"], assessment["deviation_pct"]), curve


def _native_ledger(store, conn, context, dates):
    native = store.monitor_readings(conn, context, dates, REFERENCE_DAYS)
    records = [_native_reading(store, row)[0] for row in native]
    quality_flags = {"missing_hours", "daily_check", "invalid", "negative"}
    records.sort(key=lambda p: (not p.flags, quality_flags.isdisjoint(p.flags), descending_magnitude(p.difference_mwh),
                                p.user_code, p.account, p.meter))
    flagged = [p for p in records if p.flags]
    counts = {f: sum(f in p.flags for p in flagged) for f in store.MONITOR_FLAGS}
    return {"total_points": len(records), "flagged_points": len(flagged),
            "affected_users": len({p.user_code for p in flagged}), "flag_counts": counts}, records


def get_meters(dsn, selected_date=None, revision=None, *, market, flag="flagged", q="", offset=0, limit=10,
               identity=None):
    store = market_store(market)
    with store._read(dsn) as conn:
        context, _, dates = _context(conn, revision, selected_date, market)
        day, effective = context["date"], context["revision"]
        base = {"market": market, "date": day, "revision": effective, "trial": context.get("trial", False),
                "granularity": store.MONITOR_GRANULARITY, "identity_fields": store.MONITOR_ID_FIELDS}
        if identity is not None:
            rows = store.monitor_readings(conn, context, dates, REFERENCE_DAYS, identity)
            if not rows:
                raise ValueError("该修订的结算日未到件此记录")
            row = rows[0]
            record, curve = _native_reading(store, row)
            refs, sources = store.monitor_evidence(conn, context, row)
            return {**base, "point": {**record.payload(store.MONITOR_ID_FIELDS), "sources": sources, "status": row["status"],
                "reference_days": [{"date": d, "mwh": exact_sum(c)} for d, c in refs],
                "hours": [{"hour": h, **_hour_reading(curve, refs, h)} for h in range(24)]}}

        summary, records = projection(conn, ("monitor_native_ledger", market, day, effective, dates),
                                      lambda: _native_ledger(store, conn, context, dates))
    if flag == "flagged":
        records = [p for p in records if p.flags]
    elif flag != "all":
        records = [p for p in records if flag in p.flags]
    needle = q.strip().casefold()
    if needle:
        records = [p for p in records if any(needle in (v or "").casefold()
                   for v in (p.user_name, p.user_code, p.account, p.meter, p.meter_name))]
    return {**base, "summary": summary, "matching_points": len(records), "offset": offset,
            "rows": [p.payload(store.MONITOR_ID_FIELDS) for p in records[offset:offset + limit]]}


def get_day(dsn, selected_date=None, revision=None, *, market="guangdong", hour=None, include_unflagged=False,
            offset=0, limit=None, actuals_at=None, summary_only=False):
    store = market_store(market)
    with store._read(dsn) as conn:
        context, _, dates, read_days, batches = _usage_context(store, conn, market, selected_date, revision, actuals_at)
        key = ("monitor_day", market, context["date"], context["revision"], dates, hour, include_unflagged, batches,
               summary_only)
        detail = projection(conn, key, lambda: _day_detail(store, conn, context, dates, hour, include_unflagged,
                                                          read_days, summary_only))
        # Sort once across the full population. Page and resolve names within the same revision.
        if hour is not None and limit is not None:
            ordered = detail["users"]
            users = ordered[offset:offset + limit]
            codes = [user["user_code"] for user in users]
            names = store._names(conn, context, context["revision"], codes) if codes else {}
            return {**context, "hour": hour, "matching_users": len(ordered), "offset": offset,
                    "users": users, "names": names}
    return {**context, **detail}


def _day_detail(store, conn, context, dates, hour, include_unflagged, read_days, summary_only):
    rows = (read_days(conn, context["date"], context["revision"]) if context.get("user_hourly_batch")
            else day_facts(store, conn, context["date"], context["revision"]))
    history = comparable_day_curves(store, conn, context["revision"], (r["user_code"] for r in rows),
                                    dates, REFERENCE_DAYS, read_days=read_days)
    users = []
    anomalies = 0
    counts = dict.fromkeys(("missing_hours", "daily_check", "invalid", "zero", "high", "low"), 0)
    for row in rows:
        code = row["user_code"]
        reading, curve = _reading(row)
        refs = history[code]
        assessment = _assessment(reading, curve, [exact_sum(c) for _, c in refs])
        if hour is None:
            anomalies += bool(assessment["flags"])
            for flag in assessment["flags"]:
                counts[flag] += 1
            if not summary_only:
                users.append({"user_code": code, **assessment})
        elif include_unflagged or assessment["flags"]:
            users.append({"user_code": code, "flags": assessment["flags"], "reference_count": len(refs),
                          **_hour_reading(curve, refs, hour)})
    if hour is not None:
        users.sort(key=lambda u: (u["current_mwh"] is not None, u["difference_mwh"] is None,
                                  descending_magnitude(u["difference_mwh"]), u["user_code"]))
        return {"hour": hour, "users": users}
    totals = settlement_day_totals(rows)
    summary = {"current_users": totals["users"], "current_complete_users": totals["valid_users"],
               "status": "complete" if totals["status"] == "observed" else totals["status"],
               "observed_mwh": totals["observed_mwh"], "anomaly_users": anomalies, "flag_counts": counts}
    result = {"hours": totals["hours"], "summary": summary}
    if not summary_only:
        users.sort(key=lambda u: (not u["flags"], descending_magnitude(u["difference_mwh"]), u["user_code"]))
        result["users"] = users
    return result


def _window_start(day, length):
    return day - timedelta(days=min(length - 1, (day - date.min).days))


def _hour_values(values):
    return [format(v, "f") if v is not None else None for v in values]


def _comparison_window(read_days, conn, day, revision, cutoff):
    """One snapshot for all comparison choices. The paired series never mixes user sets within a day."""
    start = _window_start(day, HISTORY_DAYS + 1)
    by_date = {start + timedelta(days=i): [] for i in range((day - start).days + 1)}
    for row in read_days(conn, day, revision, start_date=start):
        by_date[row["reading_date"]].append(row)

    def complete(rows):
        return {r["user_code"]: r["amounts"] for r in rows
                if r["record_status"] == "VALID" and None not in measured_curve(r)}

    def aggregate(curves, codes):
        return [exact_sum(curves[code][hour] for code in codes) for hour in range(24)]

    current = complete(by_date.pop(day))
    days = []
    for date_key, rows in reversed(by_date.items()):
        totals = settlement_day_totals(rows)
        reference = complete(rows)
        codes = current.keys() & reference.keys()
        paired = None
        if codes:
            actual, baseline = aggregate(current, codes), aggregate(reference, codes)
            differences = [exact_difference(Decimal(a), Decimal(b)) for a, b in zip(actual, baseline, strict=True)]
            paired = {"users": len(codes), "actual": actual, "baseline": baseline,
                      "delta": _hour_values(differences), "daily_delta": exact_sum(differences)}
        days.append({"date": date_key, "day_type": known_day_type(date_key, cutoff),
                     "users": totals["users"], "status": totals["status"], "observed_mwh": totals["observed_mwh"],
                     "values": [h["mwh"] for h in totals["hours"]], "paired": paired})
    return days


def comparison_window(dsn, market, day, revision, *, actuals_at=None):
    store = market_store(market)
    with store._read(dsn) as conn:
        context, cutoff, _, read_days, batches = _usage_context(store, conn, market, day, revision, actuals_at)
        revision = context["revision"]
        days = projection(conn, ("comparison_window", market, day, revision, batches),
                          lambda: _comparison_window(read_days, conn, day, revision, cutoff))
    return {"market": market, "date": day, "revision": revision, "days": days}


def profile_windows(dsn, market, selected_date, revision, codes, *, actuals_at=None):
    """Read one screen of customer curves with the same source selection as the board."""
    store = market_store(market)
    with store._read(dsn) as conn:
        context, _, _, read_days, _ = _usage_context(store, conn, market, selected_date, revision, actuals_at)
        day, revision = context["date"], context["revision"]
        start = _window_start(day, PROFILE_DAYS)
        rows = read_days(conn, day, revision, user_codes=codes, start_date=start)
    users = {code: [] for code in codes}
    for row in rows:
        record, values = _reading(row)
        users[row["user_code"]].append({"date": row["reading_date"], "values": _hour_values(values),
                                        "status": record["current_status"], "mwh": record["observed_mwh"]})
    return {"start": start, "end": day, "revision": revision, "users": users}


def get_user(dsn, user_code, selected_date=None, revision=None, *, market="guangdong", profile=False, actuals_at=None):
    store = market_store(market)
    with store._read(dsn) as conn:
        context, cutoff, candidates, read_days, batches = _usage_context(
            store, conn, market, selected_date, revision, actuals_at)
        day = context["date"]
        start = _window_start(day, PROFILE_DAYS if profile else HISTORY_DAYS)
        rows = read_days(conn, day, context["revision"], user_codes=[user_code], start_date=start)
        refs = comparable_day_curves(store, conn, context["revision"], [user_code], candidates, REFERENCE_DAYS,
                                     read_days=read_days)[user_code]
        corrections = {}
        if profile:
            for edit in changes(conn, market, context["revision"], start, day, datetime.now(LOCAL), codes=[user_code]):
                if edit["value"] is not None and str(edit["day"]) not in batches:
                    corrections.setdefault(edit["day"], {})[edit["hour"]] = edit["value"]
    by_date = {row["reading_date"]: row for row in rows}
    days = []
    for offset in range((day - start).days + 1):
        d = start + timedelta(days=offset)
        record, values = _reading(by_date.get(d))
        days.append({"date": d, "day_type": known_day_type(d, cutoff), "status": record["current_status"],
                     "mwh": record["current_mwh"], "observed_mwh": record["observed_mwh"]})
        if profile:
            days[-1].update(values=_hour_values(values),
                            corrections=corrections.get(d, {}))
    reading, curve = _reading(by_date.get(day))
    hours = [{"hour": hour, **_hour_reading(curve, refs, hour)} for hour in range(24)]
    return {**context, "user_code": user_code, **_assessment(reading, curve, [exact_sum(c) for _, c in refs]), "days": days, "hours": hours,
            "reference_days": [{"date": d, "mwh": exact_sum(values)} for d, values in refs]}
