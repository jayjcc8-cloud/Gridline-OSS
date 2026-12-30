"""Compare frozen model or adoption snapshots with a versioned settlement."""

import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from itertools import groupby

import psycopg
from psycopg.types.json import Jsonb

from ..migrations import ensure
from .inputs import record as record_inputs
from ..markets.history import curve_issue
from ..markets.quality import negative_readings
from ..markets.projections import projection
from ..markets import LOCAL, day_facts, market_store, measured_curve, settlement_day_totals, valid_revision
from ..markets.registry import report_semantics
from . import candidates, decisions, metrics, report_notes
from .reference_model import manual_reference_fields
from .reference_segments import segment_at
from ..amounts import descending_magnitude, exact_difference as _difference, exact_sum, scaled_magnitude
from .report_csv import (
    _text as _text, adoption_label as adoption_label, write_reference_selection as write_reference_selection,
    write_report_context as write_report_context, write_weather_rows as write_weather_rows,
    write_weather_selection as write_weather_selection,
)
from .report_context import report_weather_days, review_reference_curves


def _decimal(value):
    return Decimal(value) if value is not None else None


def _sum(values):
    """A measured zero contributes to a sum. An empty comparison has no result."""
    return _decimal(exact_sum(values))


def _improvement(before, after):
    return _difference(before.copy_abs(), after.copy_abs()) if before is not None and after is not None else None


def _serialize(values):
    return {key: format(value, "f") if isinstance(value, Decimal) else value for key, value in values.items()}


_REVIEW_ID = re.compile(r"^RV_[0-9a-f]{64}$")
_REVIEW_CALCULATION_VERSION = 3


def review_note(dsn, review_id):
    if not isinstance(review_id, str) or not _REVIEW_ID.fullmatch(review_id):
        raise ValueError("复盘版本号不合法")
    return {"review_id": review_id, **report_notes.read(dsn, review_id)}


def save_review_note(dsn, review_id, note, actor=None):
    if not isinstance(review_id, str) or not _REVIEW_ID.fullmatch(review_id):
        raise ValueError("复盘版本号不合法")
    return {"review_id": review_id, **report_notes.save(dsn, review_id, note, actor=actor)}


def _arrivals(hour, actuals, index):
    missing = [code for code, curve in actuals.items() if curve[index] is None]
    measured = _sum(curve[index] for curve in actuals.values())
    complete = bool(actuals) and not missing
    return {"hour": hour["hour"], "interval_start": hour["interval_start"], "interval_end": hour["interval_end"],
            "expected_users": len(actuals), "arrived_users": len(actuals) - len(missing), "missing_users": missing,
            "complete": complete, "arrived_mwh": measured, "actual_mwh": measured if complete else None}


def _arrival_summary(hours):
    complete = all(h["complete"] for h in hours)
    measured = _sum(h["arrived_mwh"] for h in hours)
    return {"complete": complete, "complete_hours": sum(h["complete"] for h in hours),
            "expected_hours": len(hours), "expected_cells": sum(h["expected_users"] for h in hours),
            "arrived_cells": sum(h["arrived_users"] for h in hours), "arrived_mwh": measured,
            "actual_mwh": measured if complete else None}


def _settlement_arrival(rows, period_count, outside_users):
    """The settlement's own arrived scope, independent of the frozen forecast cohort."""
    complete = [row for row in rows if curve_issue(row, period_count) is None]
    outside_codes = set(outside_users)
    outside = [row for row in complete if row["user_code"] in outside_codes]
    return {
        "users": len(rows),
        "arrived_users": len(complete),
        "arrived_cells": len(complete) * period_count,
        "arrived_mwh": _sum(v for row in complete for v in row["amounts"]),
        "unforecast_users": [row["user_code"] for row in outside],
        "unforecast_mwh": _sum(v for row in outside for v in row["amounts"]),
    }


def _hour_stats(adopted_hour, users, actuals, index):
    user_pairs = []
    model_pairs = []
    for user in users:
        actual = actuals[user["user_code"]][index]
        if actual is None:
            continue
        final = _decimal(user["final"][index])
        if final is None:
            continue
        user_pairs.append((actual, final))
        model = _decimal(user["values"][index])
        if model is not None:
            model_pairs.append((actual, model, final))
    model_actual = _sum(p[0] for p in model_pairs)
    model = _sum(p[1] for p in model_pairs)
    model_user = _sum(p[2] for p in model_pairs)
    paired_actual = _sum(p[0] for p in user_pairs)
    paired_user = _sum(p[1] for p in user_pairs)
    adopted = Decimal(adopted_hour["adopted_mwh"])
    return {
        **_arrivals(adopted_hour, actuals, index),
        "comparable_cells": len(user_pairs),
        "model_comparable_cells": len(model_pairs),
        "adopted_mwh": adopted,
        "group_delta_mwh": Decimal(adopted_hour["group_delta_mwh"]),
        "comparable_actual_mwh": paired_actual,
        "comparable_user_mwh": paired_user,
        "model_comparable_actual_mwh": model_actual,
        "comparable_model_mwh": model,
        "model_comparable_user_mwh": model_user,
    }


def _add_errors(result):
    model_error = _difference(result["comparable_model_mwh"], result["model_comparable_actual_mwh"])
    user_error = _difference(result["comparable_user_mwh"], result["comparable_actual_mwh"])
    adopted_error = _difference(result["adopted_mwh"], result["actual_mwh"])
    common_user_error = _difference(result["model_comparable_user_mwh"], result["model_comparable_actual_mwh"])
    result.update(
        model_error_mwh=model_error,
        comparable_error_mwh=user_error,
        adopted_error_mwh=adopted_error,
        user_improvement_mwh=_improvement(model_error, common_user_error),
        group_improvement_mwh=_improvement(user_error, adopted_error),
    )
    return result


def _validate_settlement_hours(forecast, snapshot):
    units = snapshot["unit"] == forecast["unit"] == "MWh"
    if not units or snapshot["interval_semantics"] != "HOUR_STARTING":
        raise ValueError("预测和结算的计量单位、小时口径需要先对齐")
    hours = forecast["hours"]
    day = date.fromisoformat(forecast["delivery_date"])
    day_start = datetime.combine(day, time.min, LOCAL)
    if [point["hour"] for point in hours] != list(range(24)):
        raise ValueError("预测快照时段不完整")
    for point in hours:
        start = day_start + timedelta(hours=point["hour"])
        if datetime.fromisoformat(point["interval_start"]) != start or datetime.fromisoformat(
            point["interval_end"]
        ) != start + timedelta(hours=1):
            raise ValueError("预测时段与结算的起止时刻不一致")


def _settlement_for_forecast(dsn, forecast, revision, actual_scope):
    store = market_store(forecast["market"])
    with store._read(dsn) as conn:
        return _matched_curves(store, conn, forecast, revision, actual_scope)


def _matched_curves(store, conn, forecast, revision, actual_scope="file"):
    snapshot = store._snapshot(conn, revision)
    rows = day_facts(store, conn, date.fromisoformat(forecast["delivery_date"]), revision)
    return _match_rows(forecast, snapshot, rows, actual_scope)


def _match_rows(forecast, snapshot, rows, actual_scope):
    _validate_settlement_hours(forecast, snapshot)
    hours = forecast["hours"]
    users = forecast["users"]
    meter_scope = snapshot["meter_scope"]
    if actual_scope == "portfolio":
        # Membership and metering come from this version, even after a later roster change.
        codes = {u["user_code"] for u in users if u["meter_scope"] == meter_scope}
        rows = [r for r in rows if r["user_code"] in codes]
    elif actual_scope != "file":
        raise ValueError("未知复盘实绩范围")
    facts = {r["user_code"]: r for r in rows}
    actuals = {}
    for user in users:
        code = user["user_code"]
        fact = facts.get(code)
        actuals[code] = measured_curve(fact) if fact and user["meter_scope"] == meter_scope else [None] * len(hours)
    return snapshot, actuals, sorted(facts.keys() - actuals.keys()), rows


def _comparable_model_users(users, complete_actuals, meter_scope):
    return (u for u in users if u["user_code"] in complete_actuals and u["meter_scope"] == meter_scope
            and not u.get("gap") and len(u["values"]) == 24
            and all(v is not None and Decimal(v).is_finite() for v in u["values"]))


def default_review_candidate(dsn, versions, revision, *, market="guangdong", actual_scope="file"):
    if actual_scope not in ("file", "portfolio"):
        raise ValueError("未知复盘实绩范围")
    if revision is None:
        return None
    # The catalog is already ordered by generated_at DESC, candidate_id within a delivery date.
    ordered = sorted((v for v in versions if v["market"] == market
                      and ((v.get("coverage") or {}).get("covered") != 0 or v.get("observed_mwh") is not None)),
                     key=lambda v: v["delivery_date"], reverse=True)
    if not ordered:
        return None
    store = market_store(market)
    with store._read(dsn) as conn:
        try:
            snapshot = store._snapshot(conn, revision)
        except ValueError:
            return None
        for day, same_day in groupby(ordered, key=lambda v: v["delivery_date"]):
            rows = day_facts(store, conn, date.fromisoformat(day), revision)
            if not rows:
                continue
            partial = None
            counts = []
            if actual_scope == "file":
                totals = settlement_day_totals(rows)
                available = {h["hour"] for h in totals["hours"] if h["users"] and h["users"] == totals["users"]}
                if not available:
                    continue
            for version in same_day:
                candidate = candidates.read_in_snapshot(conn, version["candidate_id"])
                try:
                    if actual_scope == "portfolio":
                        _, actuals, _, _ = _match_rows(candidate, snapshot, rows, actual_scope)
                        counts = [sum(v is not None for v in cells) for cells in zip(*actuals.values(), strict=True)]
                        available = {i for i, count in enumerate(counts) if count == len(actuals)}
                    else:
                        _validate_settlement_hours(candidate, snapshot)
                except ValueError:
                    continue
                modeled = {h["hour"] for h in candidates.model_hours(candidate) if h["model_subtotal_mwh"] is not None}
                if modeled & available:
                    return version["candidate_id"]
                if not partial and any(n and i in modeled for i, n in enumerate(counts)):
                    partial = version["candidate_id"]
            # A partial day can be inspected even when no hour qualifies for a portfolio error.
            if partial:
                return partial
    return None


def _user_actuals(users, actuals):
    return [{"user_code": user["user_code"], "meter_scope": user["meter_scope"],
             "actuals": [format(v, "f") if v is not None else None for v in actuals[user["user_code"]]]}
            for user in users]


def _candidate_models(candidate, actuals, meter_scope):
    complete = {code for code, curve in actuals.items() if None not in curve}
    return {u["user_code"]: u["values"] for u in _comparable_model_users(candidate["users"], complete, meter_scope)}


def _candidate_points(hours, models, actuals):
    points = []
    for i, hour in enumerate(hours):
        model = _sum(values[i] for values in models.values())
        actual = _sum(actuals[code][i] for code in models)
        points.append(_serialize({"hour": i, "interval_start": hour["interval_start"], "interval_end": hour["interval_end"],
                                  "forecast_mwh": model, "actual_mwh": actual, "error_mwh": _difference(model, actual)}))
    return points


def candidate_comparison(dsn, candidate, revision, *, include_users=False, actual_scope="file"):
    """Retain a fixed-cohort diagnostic alongside the selected settlement comparison."""
    snapshot, actuals, outside, rows = _settlement_for_forecast(dsn, candidate, revision, actual_scope)
    models = _candidate_models(candidate, actuals, snapshot["meter_scope"])
    arrivals = [_arrivals(hour, actuals, i) for i, hour in enumerate(candidate["hours"])]
    points = _candidate_points(candidate["hours"], models, actuals)
    comparison = {key: exact_sum(p[key] for p in points) for key in ("forecast_mwh", "actual_mwh", "error_mwh")}
    comparison.update(basis="fixed_model_cohort", expected_users=len(actuals), covered_users=len(models),
                      user_codes=sorted(models), hours=points)
    return {**snapshot, "review_id": report_notes.review_key(candidate, revision, snapshot["snapshot_id"], actual_scope),
            "settlement_revision": revision, **_file_comparison(candidate, rows, actual_scope), "hours": [_serialize(h) for h in arrivals],
            "summary": _serialize(_arrival_summary(arrivals)), "outside_scope_users": outside,
            "settlement_arrival": _serialize(_settlement_arrival(rows, len(candidate["hours"]), outside)),
            **({"users": _user_actuals(candidate["users"], actuals)} if include_users else {}),
            "error_attribution": hourly_attribution(candidate, actuals, model_codes=models),
            "comparison": comparison}


FOCUS_THRESHOLD_PCT = 10
FOCUS_USER_LIMIT = 5
DAILY_RATE_BASIS = "mean_absolute_hourly_pct"


def _rate_and_band(error, actual):
    if error is None or not actual:
        return None, None
    # Compare source decimals before rounding the quotient for display.
    numerator = scaled_magnitude(error, 100)
    band = "within_5" if numerator <= scaled_magnitude(actual, 5) else (
        "within_10" if numerator <= scaled_magnitude(actual, FOCUS_THRESHOLD_PCT) else "over_10")
    return numerator / actual.copy_abs(), band


def _mean_rate(rates):
    return str(_sum(rates) / len(rates)) if rates else None


def hourly_accuracy(hours, complete, error_field="adopted_error_mwh"):
    """Use equal weight per measured interval. Zero actuals still count for MWh."""
    errors, rates, bands = [], [], []
    for point in hours:
        actual, error = _decimal(point["actual_mwh"]), _decimal(point[error_field])
        if actual is not None and error is not None:
            errors.append(error)
        rate, band = _rate_and_band(error, actual)
        rates.append(rate)
        bands.append(band)
    eligible = [rate for rate in rates if rate is not None]
    mean_rate = _mean_rate(eligible)
    accuracy = {
        "hourly_error_rates_pct": [str(rate) if rate is not None else None for rate in rates],
        "hourly_bands": bands, "error_hours": len(errors), "eligible_hours": len(eligible),
        "mean_error_mwh": str(_sum(errors) / len(errors)) if errors else None,
        "mean_absolute_error_mwh": str(_sum(e.copy_abs() for e in errors) / len(errors)) if errors else None,
        "mean_error_rate_pct": mean_rate,
        "daily_mean_error_rate_pct": mean_rate if complete and len(eligible) == 24 else None,
    }
    within_5 = bands.count("within_5")
    for threshold, count in ((5, within_5), (10, within_5 + bands.count("within_10"))):
        accuracy[f"within_{threshold}_hours"] = count
        accuracy[f"within_{threshold}_pct"] = str(Decimal(count) * 100 / len(eligible)) if eligible else None
    return accuracy


def _file_comparison(forecast, rows, actual_scope="file"):
    day = settlement_day_totals(rows)
    scoped = actual_scope == "portfolio"
    expected = len(forecast["users"]) if scoped else day["users"]
    adopted = bool(forecast.get("adoption_id"))
    if adopted:
        values = comparable = [h["adopted_mwh"] for h in forecast["hours"]]
    else:
        model = candidates.model_hours(forecast)
        values = [h["model_subtotal_mwh"] for h in model]
        # Keep covered subtotals visible, but never score one against the whole portfolio.
        comparable = [h["model_subtotal_mwh"] if h["model_count"] == expected else None
                      for h in model] if scoped else values
    points, provisional_rates = [], []
    for predicted, hour in zip(comparable, day["hours"], strict=True):
        measured = hour["mwh"]
        actual = _decimal(measured)
        difference = _difference(_decimal(predicted), actual)
        complete = hour["users"] == expected
        # Subtotals may cover fewer meters. Keep them out of accuracy and rankings.
        provisional = None if complete else difference
        rate, band = _rate_and_band(provisional, actual)
        provisional_rates.append(str(rate) if rate is not None else None)
        points.append(_serialize({"actual_mwh": measured, "error_mwh": difference if complete else None,
                                  "provisional_error_mwh": provisional, "provisional_band": band}))
    forecast_total = None
    if None not in comparable:
        forecast_total = forecast["total_mwh"] if adopted else forecast.get("observed_mwh", exact_sum(values))
    actual_total = day["total_mwh"] if day["users"] == expected else None
    total_error = _difference(_decimal(forecast_total), _decimal(actual_total))
    provisional_total = None
    if actual_total is None and all(point["actual_mwh"] is not None for point in points):
        provisional_total = _difference(_decimal(forecast_total), _decimal(day["observed_mwh"]))
    accuracy = hourly_accuracy(points, total_error is not None, "error_mwh")
    provisional_mean = None
    if provisional_total is not None:
        # A day can have both complete and partial hours. Each hour contributes once.
        rates = [rate if rate is not None else subtotal for rate, subtotal in
                 zip(accuracy["hourly_error_rates_pct"], provisional_rates, strict=True)]
        if len(rates) == 24 and None not in rates:
            provisional_mean = _mean_rate(rates)
    user_curves = {u["user_code"]: u["final" if adopted else "values"] for u in forecast["users"]}
    facts = {r["user_code"]: r for r in rows}

    def entry(code, amounts):
        known = [v for v in amounts if v is not None and Decimal(v).is_finite()]
        return {"user_code": code, "hours": len(known), "mwh": exact_sum(known)}

    only_forecast = [entry(code, user_curves[code]) for code in sorted(user_curves.keys() - facts.keys())] if rows or scoped else []
    only_settlement = [entry(code, measured_curve(facts[code]))
                       for code in sorted(facts.keys() - user_curves.keys())]

    def known_subtotal(entries):
        if not rows and not scoped:
            return None
        return exact_sum(e["mwh"] for e in entries) if entries else "0"

    participants = {
        "forecast_users": len(user_curves), "forecast_complete_users": sum(len(v) == 24 and None not in v for v in user_curves.values()),
        "settlement_users": day["users"] if rows else None, "settlement_complete_users": day["valid_users"],
        "shared_users": len(user_curves.keys() & facts.keys()) if rows else None,
        "only_forecast": only_forecast, "only_forecast_mwh": known_subtotal(only_forecast),
        "only_settlement": only_settlement, "only_settlement_mwh": known_subtotal(only_settlement),
    }
    return {"actual_scope": actual_scope, "participants": participants, "curve": _serialize({
        "basis": "frozen_portfolio" if scoped else "frozen_forecast_vs_settlement_file",
        "error_direction": "forecast_minus_actual", "forecast": values, "actual": [h["mwh"] for h in day["hours"]],
        "actual_users": [h["users"] for h in day["hours"]], "error": [p["error_mwh"] for p in points],
        "provisional_error": [p["provisional_error_mwh"] for p in points],
        "provisional_total_error_mwh": provisional_total,
        "provisional_bands": [p["provisional_band"] for p in points],
        "provisional_error_rates_pct": provisional_rates, "provisional_total_error_rate_pct": provisional_mean,
        "total_forecast_mwh": forecast_total, "total_actual_mwh": actual_total, "observed_actual_mwh": day["observed_mwh"],
        "total_error_mwh": total_error, "total_error_rate_pct": accuracy["daily_mean_error_rate_pct"],
        "daily_rate_basis": DAILY_RATE_BASIS, "accuracy": accuracy,
    })}


def rank_focus_users(forecasts, actuals):
    """Rank each user by their largest out-of-tolerance interval, in MWh."""
    peaks = []
    comparable_users = 0
    for code, curve in forecasts.items():
        peak = None
        comparable = False
        for hour, (predicted, observed) in enumerate(zip(curve, actuals[code], strict=True)):
            if predicted is None or observed is None:
                continue
            comparable = True
            actual, forecast = Decimal(observed), Decimal(predicted)
            error = _difference(forecast, actual)
            if scaled_magnitude(error, 100) <= scaled_magnitude(actual, FOCUS_THRESHOLD_PCT):
                continue
            if peak is None or error.copy_abs() > peak["error_mwh"].copy_abs():
                peak = {"user_code": code, "hour": hour, "forecast_mwh": forecast,
                        "actual_mwh": actual, "error_mwh": error}
        comparable_users += int(comparable)
        if peak is not None:
            peaks.append(peak)
    peaks.sort(key=lambda row: (descending_magnitude(row["error_mwh"]), row["user_code"]))
    return {"comparable_users": comparable_users, "threshold_pct": FOCUS_THRESHOLD_PCT, "limit": FOCUS_USER_LIMIT,
            "users": [_serialize(row) for row in peaks[:FOCUS_USER_LIMIT]]}


def reference_user_codes(forecast):
    return {u["user_code"] for u in forecast["users"] if forecast.get("adoption_id") or any(v is not None for v in u["values"])}


def _focus_comparison(store, conn, forecast, revision, actual_scope):
    settlement, actuals, _, rows = _matched_curves(store, conn, forecast, revision, actual_scope)
    adopted = bool(forecast.get("adoption_id"))
    report = _file_comparison(forecast, rows, actual_scope)
    if adopted:
        curves = {u["user_code"]: u["final"] for u in forecast["users"]}
    else:
        curves = _candidate_models(forecast, actuals, settlement["meter_scope"])
    focus = rank_focus_users(curves, actuals)
    if focus["users"]:
        names = store._names(conn, settlement, revision, [r["user_code"] for r in focus["users"]])
        changes = _effective_edits(forecast) if adopted else {}
        frozen_users = {u["user_code"]: u for u in forecast["users"]}
        for row in focus["users"]:
            code, hour = row["user_code"], row["hour"]
            row["user_name"] = names.get(code) or code
            row["model_mwh"] = frozen_users[code]["values"][hour]
            row["edits"] = [edit for (kind, owner), edit in changes.get(hour, {}).items()
                            if kind != "group_delta" and owner == code]
    return settlement, report, focus


def focused_review(dsn, forecast, revision, *, public_comparison=False, comparison_basis=None, actual_scope="file"):
    # Notes and late weather can change independently of the frozen settlement comparison.
    store = market_store(forecast["market"])
    with store._read(dsn) as conn:
        settlement, report, focus = projection(conn, ("focus", revision, forecast, actual_scope),
                                               lambda: _focus_comparison(store, conn, forecast, revision, actual_scope))
    adopted = bool(forecast.get("adoption_id"))
    reference_users = reference_user_codes(forecast)
    weather = report_weather_days(dsn, forecast, review_users=reference_users, observed_at=settlement.get("available_at"),
                                  public_comparison=public_comparison, comparison_basis=comparison_basis)
    report["curve"]["reference_days"] = review_reference_curves(dsn, forecast, reference_users, weather["references"])
    review_id = report_notes.review_key(forecast, revision, settlement["snapshot_id"], actual_scope)
    return {"review_id": review_id, "note": report_notes.read(dsn, review_id)["note"],
            **{k: forecast[k] for k in ("market", "portfolio", "scope", "delivery_date", "candidate_id")},
            **(manual_reference_fields(forecast) if (forecast.get("params") or {}).get("reference_segments") else {}),
            **report_semantics(forecast["market"], forecast["input"]),
            "report_status": "adopted" if adopted else "candidate_preview", "adoption_id": forecast.get("adoption_id"),
            "mode": forecast.get("mode"), "settlement_revision": revision, "snapshot_id": settlement["snapshot_id"],
            "has_actuals": report["curve"]["observed_actual_mwh"] is not None,
            **report, "weather": weather, **focus}


def _effective_edits(forecast):
    # Revisions replace the previous value for the same owner, kind and delivery hour.
    by_hour = {}
    for change in forecast.get("adjustments", []):
        for item in change["items"]:
            owner = item.get("user_code") or item.get("adjustment_key", "default")
            by_hour.setdefault(item["hour"], {})[item["kind"], owner] = {
                **item, **{key: change[key] for key in ("revision", "reason", "source")},
            }
    for user in forecast.get("users", []):
        decision = user.get("shutdown")
        if decision:
            code = user["user_code"]
            for index, hour in enumerate(forecast["hours"]):
                kind = "estimate" if user["targets"][index] is None else "user_target"
                by_hour.setdefault(hour["hour"], {})[kind, code] = {
                    **decision, "user_code": code, "hour": hour["hour"], "kind": kind, "value": "0",
                }
    return by_hour


def hourly_attribution(forecast, actuals, *, model_codes=None):
    """Reconcile signed user contributions against the same frozen cohort as the hourly ledger."""
    preview = model_codes is not None
    users = {u["user_code"]: u for u in forecast["users"] if not preview or u["user_code"] in model_codes}
    edits = {} if preview else _effective_edits(forecast)
    result = []
    for index, hour in enumerate(forecast["hours"]):
        records = edits.get(hour["hour"], {})
        pairs = []
        user_changes = []
        for code, user in users.items():
            actual = _decimal(actuals[code][index])
            predicted = _decimal(user["values" if preview else "final"][index])
            error = _difference(predicted, actual)
            if error is not None:
                pairs.append((error, code, actual, predicted))
                if ("user_target", code) in records:
                    baseline = user["values"][index]
                    if baseline is None:
                        baseline = user["estimates"][index]
                    user_changes.append(_difference(predicted, _decimal(baseline)))
        positive = sorted((p for p in pairs if p[0] > 0), key=lambda p: (p[0].copy_negate(), p[1]))
        negative = sorted((p for p in pairs if p[0] < 0), key=lambda p: (p[0], p[1]))
        contributors = []
        for error, code, actual, predicted in negative[:3] + positive[:3]:
            user = users[code]
            refs = user["reference_dates"]
            if segment := segment_at(user.get("reference_segments"), hour["hour"]):
                refs = [] if segment["gap"] else segment["reference_dates"]
            contributors.append(_serialize({
                "user_code": code, "model_mwh": user["values"][index], "forecast_mwh": predicted,
                "actual_mwh": actual, "error_mwh": error, "reference_dates": [] if user.get("zeroed") else refs,
            }))
        net = _sum(p[0] for p in pairs)
        missing = len(forecast["users"]) - len(pairs)
        group = None if preview else _decimal(hour["group_delta_mwh"])
        adjustment = (_sum(user_changes) or Decimal(0)) if pairs and not preview else None
        result.append(_serialize({
            "hour": hour["hour"], "basis": "fixed_model_cohort" if preview else
            ("adopted_group" if not missing else "comparable_users"),
            "paired_users": len(pairs), "excluded_users": missing, "equal_users": len(pairs) - len(positive) - len(negative),
            "under_users": len(negative), "under_mwh": exact_sum([0, *(p[0] for p in negative)]) if pairs else None,
            "over_users": len(positive), "over_mwh": exact_sum([0, *(p[0] for p in positive)]) if pairs else None,
            "user_error_mwh": net, "group_delta_mwh": group,
            "user_adjustment_mwh": adjustment,
            "error_mwh": net if preview else (_sum((net, group)) if net is not None and not missing else None),
            "contributors": contributors,
            "user_edits": [item for (kind, _), item in records.items() if kind != "group_delta"],
            "group_edits": [item for (kind, _), item in records.items() if kind == "group_delta"],
        }))
    return result


def _prepare_review(dsn, adoption, revision, actual_scope="file"):
    snapshot, actuals, outside, rows = _settlement_for_forecast(dsn, adoption, revision, actual_scope)
    hours, users = adoption["hours"], adoption["users"]
    statistics = [_add_errors(_hour_stats(h, users, actuals, i)) for i, h in enumerate(hours)]
    summary = {
        key: _sum(h[key] for h in statistics)
        for key in (
            "adopted_mwh",
            "group_delta_mwh",
            "comparable_actual_mwh",
            "comparable_user_mwh",
            "model_comparable_actual_mwh",
            "comparable_model_mwh",
            "model_comparable_user_mwh",
        )
    }
    summary.update(
        **_arrival_summary(statistics),
        comparable_cells=sum(h["comparable_cells"] for h in statistics),
        model_comparable_cells=sum(h["model_comparable_cells"] for h in statistics),
    )
    result = {
        key: adoption[key]
        for key in (
            "adoption_id",
            "candidate_id",
            "market",
            "portfolio",
            "mode",
            "delivery_date",
            "roster_version",
            "unit",
        )
    }
    result.update(
        **{key: value for key, value in snapshot.items() if key != "unit"},
        review_id=report_notes.review_key(adoption, revision, snapshot["snapshot_id"], actual_scope),
        calculation_version=_REVIEW_CALCULATION_VERSION,
        settlement_revision=revision,
        outside_scope_users=outside,
        settlement_arrival=_serialize(_settlement_arrival(rows, len(hours), outside)),
        **_file_comparison(adoption, rows, actual_scope),
        summary=_serialize(_add_errors(summary)),
        hours=[_serialize(h) for h in statistics],
        users=_user_actuals(users, actuals),
    )
    return result


def review(dsn: str, adoption_id: str, revision: int) -> dict:
    if not valid_revision(revision):
        raise ValueError("未知结算修订号")
    adoption = decisions.read_adoption(dsn, adoption_id)
    return review_adoption(dsn, adoption, revision)


def review_adoption(dsn: str, adoption: dict, revision: int, *, actual_scope="file") -> dict:
    """Review an immutable adoption already read by the caller against a validated revision."""
    # The persisted legacy cache is keyed only by adoption and revision, and stores full files.
    if actual_scope != "file":
        return _prepare_review(dsn, adoption, revision, actual_scope)
    adoption_id = adoption["adoption_id"]
    with psycopg.connect(dsn) as conn:
        # Read-only replicas can compute a report but must not populate the legacy cache.
        if conn.execute("SHOW transaction_read_only").fetchone()[0] == "on":
            return _prepare_review(dsn, adoption, revision)
        ensure(conn, "forecast.adoption_reviews")
        ensure(conn, "forecast.input_receipts")
        args = (adoption_id, revision)
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s), %s)", args)
        existing = conn.execute(
            """
            SELECT result FROM forecast.adoption_reviews WHERE adoption_id=%s AND settlement_revision=%s
        """,
            args,
        ).fetchone()
        if existing:
            result = existing[0]
            if (result.get("calculation_version") != _REVIEW_CALCULATION_VERSION
                    or "settlement_arrival" not in result
                    or result.get("curve", {}).get("error_direction") != "forecast_minus_actual"
                    or result["curve"].get("daily_rate_basis") != DAILY_RATE_BASIS
                    or "total_error_rate_pct" not in result["curve"]
                    or "provisional_bands" not in result["curve"]
                    or "adopted_hourly_absolute_error_sum_mwh" in result["summary"]):
                refreshed = _prepare_review(dsn, adoption, revision)
                if (refreshed["snapshot_id"], refreshed["review_id"]) != (result["snapshot_id"], result["review_id"]):
                    raise ValueError("归档与原复盘的结算快照不一致")
                result.update(refreshed)
                conn.execute("""
                    UPDATE forecast.adoption_reviews SET result=%s WHERE adoption_id=%s AND settlement_revision=%s
                """, (Jsonb(result), *args))
            return result
        result = _prepare_review(dsn, adoption, revision)
        conn.execute(
            """
            INSERT INTO forecast.adoption_reviews (adoption_id, settlement_revision, result) VALUES (%s,%s,%s)
        """,
            (*args, Jsonb(result)),
        )
        record_inputs(conn, "review", adoption_id, result, revision)
        return result


def performance(conn, market, portfolio, start, end, mode, revision):
    """One current adoption per delivery day. Never mix partial and whole-portfolio hours."""
    ready = conn.execute("SELECT to_regclass('forecast.adoptions') AS id").fetchone()["id"]
    records = conn.execute("""
        SELECT DISTINCT ON (delivery_date) snapshot FROM forecast.adoptions
        WHERE market=%s AND portfolio=%s AND delivery_date BETWEEN %s AND %s AND mode=%s
        ORDER BY delivery_date DESC, sequence DESC
    """, (market, portfolio, start, end, mode)).fetchall() if ready else []
    store = market_store(market)
    rows, comparable = [], []
    for record in records:
        adoption = record["snapshot"]
        row = {k: adoption[k] for k in ("delivery_date", "adoption_id", "candidate_id", "total_mwh")}
        rows.append(row)
        try:
            _, actuals, _, _ = _matched_curves(store, conn, adoption, revision)
        except ValueError as exc:
            row["reason"] = str(exc)
            continue
        stats = [_arrivals(h, actuals, i) for i, h in enumerate(adoption["hours"])]
        arrivals = _arrival_summary(stats)
        row.update(complete_hours=arrivals["complete_hours"], actual_mwh=exact_sum([arrivals["actual_mwh"]]),
                   arrived_cells=arrivals["arrived_cells"], expected_cells=arrivals["expected_cells"])
        if arrivals["complete"]:
            points = metrics.paired_hours([h["actual_mwh"] for h in stats],
                                          [h["adopted_mwh"] for h in adoption["hours"]])
            row.update(hours=points, negative=negative_readings(actuals.items()), **metrics.summarize(points))
            comparable.append(points)
    summary = metrics.profile(comparable)
    return {"revision": revision, "rows": rows, "complete_days": len(comparable), "profile": summary,
            "mae": summary["mae"] if summary else None,
            "error_mwh": summary["error_mwh"] if summary else None}
