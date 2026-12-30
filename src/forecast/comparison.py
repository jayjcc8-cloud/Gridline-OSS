"""Read-only day-ahead and multi-day forecasts. Never publish, adopt or replace a curve."""

from datetime import date, datetime, timedelta
from decimal import Context, Decimal, localcontext

from ..amounts import exact_difference, exact_sum
from ..hainan_readiness import require_synced
from ..markets import LOCAL, read_snapshot
from ..markets.hainan.profile_roster import PORTFOLIO
from ..modeling.similar_convergence import LIMIT
from ..runtime import ROOT
from ..versions import fingerprint
from . import candidates, periods, schedule


def _check(ok):
    if not ok:
        raise candidates.ForecastInputsChanged("对照预测的截止、名单、输入或曲线与冻结版本不符")


def _frozen(conn, market, portfolio, dates, cutoff, candidate_id, period_id):
    limit = periods.MULTI_DAY_MAX_GAP_DAYS if len(dates) > 1 else LIMIT
    if period_id:
        header, records = periods.frozen_daily(conn, period_id)
        # Earlier periods used the day-ahead limit and did not record a separate value.
        limit = header.get("params", {}).get("max_gap_days", LIMIT)
        _check(header["start_date"] == str(dates[0]) and header["end_date"] == str(dates[-1])
               and sorted(records) == list(map(str, dates)) and datetime.fromisoformat(header["cutoff"]) == cutoff
               and type(limit) is int and limit > 0 and header["scope"] == "roster" and header["unit"] == "MWh"
               and all(row["input"] == header["input"] for row in records.values())
               and (header["market"], header["portfolio"]) == (market, portfolio))
    elif candidate_id:
        saved = candidates.read_in_snapshot(conn, candidate_id)
        raw = {k: v for k, v in saved.items() if k not in ("candidate_id", "generated_at")}
        _check(saved["candidate_id"] == candidate_id == "FC_" + fingerprint(raw))
        records = {str(dates[0]): raw}
    else:
        return {}, limit
    for stamp, row in records.items():
        _check((row["market"], row["portfolio"], row["delivery_date"]) == (market, portfolio, stamp)
               and row["scope"] == "roster" and row["method"] == candidates.SIMILAR_METHOD
               and row["unit"] == "MWh" and datetime.fromisoformat(row["cutoff"]) == cutoff
               and not row.get("correction_of") and not row.get("params"))
    return records, limit


def _check_origin(origin, source, day, cutoff):
    _check(origin["day"] == str(day) and datetime.fromisoformat(origin["cutoff"]) == cutoff
           and origin["input_revision"] == source["revision"] and origin["snapshot_id"] == source["snapshot_id"]
           and datetime.fromisoformat(source["available_at"]) <= cutoff and source["unit"] == "MWh")


def _verify_control(saved, batch):
    """Match the complete control, including gap reasons and the origin of each hourly input."""
    reference = batch["reference_source"]
    old = saved["reference_source"]
    # The scheduler stores UTC, the research clock uses Beijing time.
    _check(datetime.fromisoformat(old["origin"]["cutoff"]) == datetime.fromisoformat(reference["origin"]["cutoff"]))
    normalized = {**old, "origin": {**old["origin"], "cutoff": reference["origin"]["cutoff"]}}
    users = saved["users"]
    control = {u["user_code"]: u["values"] for u in users if not u["gap"]}
    missing = {u["user_code"]: u["gap"] for u in users if u["gap"]}
    _check(len(users) == batch["members"] == len({u["user_code"] for u in users})
           and saved["roster_version"] == batch["origin"]["roster_version"]
           and saved["settlement_revision"] == batch["origin"]["input_revision"]
           and saved["input"] == {k: v for k, v in batch["source"].items() if k not in ("date_from", "date_to")}
           and normalized == reference and saved["similar_days"] == batch["plan"]
           and control == batch["curves"]["workbench"] and missing == batch["missing"])


def _control(row):
    users = row["users"]
    _check(len({u["user_code"] for u in users}) == len(users)
           and all(len(u["values"]) == 24 and "final" not in u
                   and all((v is None) == bool(u["gap"]) for v in u["values"]) for u in users))
    totals, hours = periods.curve_totals(users)
    _check(row["coverage"]["missing"] == len(users) - totals["covered"]
           and [h["hour"] for h in row["hours"]] == list(range(24))
           and hours == [h["observed_mwh"] for h in row["hours"]]
           and all(h["covered"] == totals["covered"] and h["total_mwh"] == (
               h["observed_mwh"] if totals["total_mwh"] is not None else None) for h in row["hours"])
           and all(totals[k] == row["coverage"][k] for k in ("members", "covered"))
           and all(totals[k] == row[k] for k in ("observed_mwh", "total_mwh")))
    return {**totals, "method": row["method"], "subtotal_hours": hours}


def _difference(new, old):
    return format(exact_difference(Decimal(new), Decimal(old)), "f")


def _day(conn, market, portfolio, day, cutoff, method, saved, limit, *, preview=None):
    pinned = saved is not None
    if method == "workbench":
        if preview is not None:
            saved = preview
        if saved is None:
            saved, _ = candidates.similar_candidate(
                conn, market, portfolio, day, cutoff,
                max_gap_days=limit)
        origin, plan = saved["reference_source"]["origin"], saved["similar_days"]
        _check_origin(origin, saved["input"], day, cutoff)
        _check(saved["roster_version"] == origin["roster_version"]
               and saved["settlement_revision"] == origin["input_revision"])
        result = {"workbench": _control(saved)}
    else:
        # Loading the optional research environment must not be required for the workbench.
        from ..modeling import hainan_forward
        from ..modeling.forward_archive import forecast_totals

        batch = hainan_forward.build_primary(conn, day, cutoff, paired=True)
        origin, plan = batch["origin"], batch["plan"]
        _check_origin(origin, batch["source"], day, cutoff)
        _check((batch["market"], batch["portfolio"]) == (market, portfolio)
               and origin == batch["reference_source"]["origin"] and batch["load_through"] == plan["load_through"])
        users, hours, totals = forecast_totals(batch)
        key = hainan_forward.PRIMARY
        _check(batch["methods"]["workbench"] == candidates.SIMILAR_METHOD
               and batch["workbench_fingerprint"] == fingerprint([candidates.SIMILAR_METHOD, batch["curves"]["workbench"]]))
        # The first day of a period can have a different freshness limit from the daily model.
        # Recheck its actual workbench control when those limits can change the selected customers.
        if saved is None and limit != batch["max_gap_days"] and (
                day - date.fromisoformat(plan["load_through"])).days > min(limit, batch["max_gap_days"]):
            saved, _ = candidates.similar_candidate(conn, market, portfolio, day, cutoff, max_gap_days=limit)
        if saved is not None:
            _verify_control(saved, batch)
            _check(_control(saved)["subtotal_hours"] == hours["workbench"])
        result = {}
        for label, name in (("primary", key), ("workbench", "workbench")):
            if method == "compare" or label == method:
                result[label] = dict(method=batch["methods"][name], members=batch["members"], covered=len(users),
                                     subtotal_hours=hours[name], observed_mwh=totals[name],
                                     total_mwh=totals[name] if len(users) == batch["members"] else None)
        result["primary"].update(source="research_preview", max_gap_days=batch["max_gap_days"])
        if method == "compare":
            result["delta_mwh"] = _difference(totals[key], totals["workbench"])
            result["delta_hours"] = [_difference(a, b) for a, b in zip(hours[key], hours["workbench"], strict=True)]
    if "workbench" in result:
        if gd := plan.get("guangdong"):
            result["workbench"].update(algorithm=gd["version"], model_fallback=gd.get("fallback"),
                                       losses=gd["losses"], through_limit=gd["through_limit"])
        result["workbench"].update(source="frozen" if pinned else "preview", max_gap_days=limit)
    return dict(delivery_date=str(day), roster_version=origin["roster_version"], input_revision=origin["input_revision"],
                snapshot_id=origin["snapshot_id"],
                load_through=plan["load_through"], zeroed=plan["zeroed"], month_absent=len(plan["month_absent"]),
                reference_counts=plan.get("january_reference", {}).get("counts", {}), **result)


def preview(dsn, *, market, portfolio, start, end, cutoff, method, candidate_id=None, period_id=None, scheduled=False):
    """Use one read-only repeatable-read snapshot. A pinned comparison fails closed on any drift."""
    if (cutoff.utcoffset() is None or cutoff > datetime.now(LOCAL) or cutoff.astimezone(LOCAL).date() >= start
            or not 0 <= (end - start).days < 7 or method not in ("workbench", "primary", "compare")
            or (candidate_id and start != end) or (period_id and start == end)):
        raise ValueError("请核对预测时段、方法与对照版本")
    cutoff = cutoff.astimezone(LOCAL)
    if method != "workbench" and ((market, portfolio) != ("hainan", PORTFOLIO) or (end - cutoff.date()).days > 7):
        raise ValueError("分层选日只支持海南零售 D+1 至 D+7")
    dates = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    with read_snapshot(dsn, market) as conn, localcontext(Context(prec=28)):
        if (scheduled and not candidate_id and not period_id
                and schedule.has_receipts(conn)):
            saved = schedule.saved_candidate(conn, portfolio, start, cutoff, latest=False, market=market)
            if start == end:
                candidate_id = saved
            elif saved:
                matches = schedule.linked_periods(conn, ROOT, market, portfolio, start, end, cutoff, saved)
                if len(matches) > 1:
                    return dict(status="blocked", errors=["ambiguous_period"], period_ids=matches)
                if matches:
                    period_id = matches[0]
        records, limit = _frozen(conn, market, portfolio, dates, cutoff, candidate_id, period_id)
        if not records and market == "hainan":
            # New trials need a healthy receive. A frozen comparison checks the actual archived input instead.
            require_synced(dsn, cutoff=cutoff, through=end, snapshot=conn)
        generated = {}
        if not records and method == "workbench" and len(dates) > 1:
            generated = periods.daily_candidates(conn, start, end, market, portfolio, cutoff)
        days = [_day(conn, market, portfolio, day, cutoff, method, records.get(str(day)), limit,
                     preview=generated.get(str(day))) for day in dates]
    _check(len({(r["input_revision"], r["snapshot_id"]) for r in days}) == 1)
    summaries = {name: periods.summary([row[name] for row in days])
                 for name in ("workbench", "primary") if name in days[0]}
    incomplete = any(v["complete_days"] != len(days) for v in summaries.values())
    if method == "compare":
        summaries["delta_mwh"] = exact_sum(day["delta_mwh"] for day in days)
    return dict(status="gaps" if incomplete else "ready", mode="read_only", unit="MWh", method=method,
                cutoff_basis="schedule" if scheduled else "explicit",
                basis="frozen_control" if records else "as_of_preview", cutoff=cutoff.isoformat(),
                candidate_id=candidate_id, period_id=period_id, summary=summaries, days=days)
