"""Daily reports for a frozen day-ahead candidate, adoption or settlement review."""

from decimal import Decimal

from ..markets.day_types import display_snapshot
from ..markets import market_store
from ..markets.registry import report_semantics
from . import candidates, decisions, review, report_csv, report_narrative, report_notes
from .amounts import forecast_totals
from ..amounts import display_mwh, exact_difference, exact_sum
from .reference_model import manual_reference_fields
from .report_context import build_report_context


def _hour_cell(value):
    # Preserve the original scale of exact values, including integer strings.
    if value is None:
        return None
    rounded = display_mwh(value)
    return value if Decimal(rounded) == Decimal(value) else rounded


def sheet_values(market, forecast, actual=None):
    """Round the Hainan review at the hourly portfolio boundary, never per user."""
    if len(forecast) != 24 or actual is not None and len(actual) != 24:
        raise ValueError("日报需要完整的 24 个时段")
    if market == "hainan" and actual is not None:
        forecast = list(map(_hour_cell, forecast))
        actual = list(map(_hour_cell, actual))

    def total(curve):
        if market == "hainan" and actual is not None and None in curve:
            return None
        return exact_sum(curve)

    result = dict(forecast=forecast, forecast_total=total(forecast))
    if actual is not None:
        diff = [exact_difference(Decimal(p), Decimal(a)) if p is not None and a is not None else None
                for p, a in zip(forecast, actual, strict=True)]
        accuracy = review.hourly_accuracy([{"actual_mwh": a, "adopted_error_mwh": d}
                                           for a, d in zip(actual, diff, strict=True)], True)
        # Accuracy uses absolute percentages. Only the report column carries direction.
        signed = [None if r is None else str(Decimal(r).copy_sign(d))
                  for r, d in zip(accuracy["hourly_error_rates_pct"], diff, strict=True)]
        result.update(actual=actual, actual_total=total(actual),
                      errors=[str(d) if d is not None else None for d in diff],
                      signed_hourly_rates_pct=signed, net=exact_sum(diff) if None not in diff else None,
                      accuracy=accuracy)
    return result


def _forecast_note(dsn, snapshot):
    return report_notes.read(dsn, report_notes.forecast_key(snapshot))["note"]


def _header(snapshot, status):
    fields = ("candidate_id", "market", "portfolio", "scope", "delivery_date",
              "roster_version", "unit", "cutoff", "method")
    adoption_fields = ("mode", "adoption_id", "actor", "confirmed_at")
    confirmation = {key: snapshot[key] for key in adoption_fields} if status == "adopted" else dict.fromkeys(adoption_fields)
    return {**{key: snapshot[key] for key in fields}, **confirmation,
            "report_status": status, "adjustment_revision": snapshot.get("revision"),
            "forecast_settlement_revision": snapshot["settlement_revision"],
            "forecast_input": snapshot["input"], "expected_users": len(snapshot["users"]),
            **report_semantics(snapshot["market"], snapshot["input"]),
            **{key: snapshot[key] for key in ("day_type", "frozen_day_type", "shared_reference_dates", "weather_selection",
                                               "reference_weather") if key in snapshot},
            **manual_reference_fields(snapshot)}


def _forecast_details(snapshot):
    hours = snapshot["hours"]
    references = []
    gaps = []
    for user in snapshot["users"]:
        missing = [h["hour"] for h, v in zip(hours, user["values"], strict=True) if v is None]
        references.append({"user_code": user["user_code"], "meter_scope": user["meter_scope"],
                           "model_hours": len(hours) - len(missing), "reference_dates": user["reference_dates"],
                           **{key: user[key] for key in ("reference_segments", "zeroed", "zero_basis", "january_reference")
                              if key in user}})
        if missing:
            estimated = [hours[i]["hour"] for i, v in enumerate(user.get("estimates", ())) if v is not None]
            gaps.append({"user_code": user["user_code"], "reason": user.get("gap"),
                         "missing_model_hours": missing, "estimated_hours": estimated})
    reference = (snapshot.get("similar_days") or {}).get("january_reference")
    return {"method_params": snapshot.get("params"), "calendar_basis": snapshot.get("calendar_basis"),
            **({"january_reference": reference} if reference else {}),
            "reference_window_dates": snapshot.get("reference_window_dates"), "reference_samples": references,
            "model_gaps": gaps, "adjustments": snapshot.get("adjustments", [])}


def forecast_report(dsn: str, adoption_id: str, *, public_comparison=False, comparison_basis=None) -> dict:
    adoption = display_snapshot(decisions.read_adoption(dsn, adoption_id))
    hours = adoption["hours"]
    summary = forecast_totals(hours)
    summary.update(
        adopted_mwh=adoption["total_mwh"],
        expected_hours=len(hours), expected_cells=len(hours) * len(adoption["users"]),
        model_cells=sum(h["model_count"] for h in hours),
        estimated_cells=sum(h["estimated_count"] for h in hours), missing_cells=adoption["missing_cells"],
    )
    return _forecast_report(dsn, adoption, "adopted", hours, summary, public_comparison, comparison_basis)


def candidate_report(dsn: str, candidate_id: str, *, public_comparison=False, comparison_basis=None) -> dict:
    candidate = display_snapshot(candidates.read(dsn, candidate_id))
    users = candidate["users"]
    unsigned = dict.fromkeys(("estimate_mwh", "user_delta_mwh", "user_mwh", "group_delta_mwh", "adopted_mwh"))
    hours = [{**hour, **unsigned, "estimated_count": None, "missing": len(users) - hour["model_count"]}
             for hour in candidates.model_hours(candidate)]
    model_cells = sum(h["model_count"] for h in hours)
    expected_cells = len(hours) * len(users)
    if "observed_mwh" in candidate:
        subtotal, total = candidate["observed_mwh"], candidate["total_mwh"]
    else:
        subtotal = exact_sum(h["model_subtotal_mwh"] for h in hours)
        total = exact_sum(h["model_mwh"] for h in hours) if all(h["model_mwh"] is not None for h in hours) else None
    summary = {**unsigned, "model_subtotal_mwh": subtotal, "model_mwh": total,
               "expected_hours": len(hours), "expected_cells": expected_cells, "model_cells": model_cells,
               "estimated_cells": None, "missing_cells": expected_cells - model_cells}
    return _forecast_report(dsn, candidate, "candidate_preview", hours, summary, public_comparison, comparison_basis)


def _forecast_report(dsn, snapshot, status, hours, summary, public_comparison, comparison_basis):
    header = _header(snapshot, status)
    if status == "candidate_preview":
        header.update(generated_at=snapshot["generated_at"], purpose=snapshot.get("purpose"))
    report = {"report_type": "forecast", **header, "summary": summary, "hours": hours,
              "report_context": build_report_context(dsn, snapshot, public_comparison=public_comparison,
                                                     comparison_basis=comparison_basis),
              "note": _forecast_note(dsn, snapshot), **_forecast_details(snapshot)}
    report["note_model"] = report_narrative.forecast_model(report)
    return report


def _largest_error(hours, field, *count_fields):
    point = max((h for h in hours if h[field] is not None),
                key=lambda h: Decimal(h[field]).copy_abs(), default=None)
    if point is None:
        return None
    return {key: point[key] for key in ("hour", "interval_start", "interval_end", field, *count_fields)}


def _review_header(dsn, forecast, settled, report_status):
    stats, curve = settled["summary"], settled["curve"]
    file_users = settled["participants"]["settlement_users"]
    actual_scope = settled.get("actual_scope", "file")
    expected_users = settled["participants"]["forecast_users"] if actual_scope == "portfolio" else file_users
    status = ("no_data" if not file_users else
              "complete" if expected_users == settled["participants"]["settlement_complete_users"] else "partial")
    hours = []
    for hour in forecast["hours"]:
        i = hour["hour"]
        hours.append({**{key: hour[key] for key in ("hour", "interval_start", "interval_end")},
                      "expected_users": expected_users, "arrived_users": curve["actual_users"][i],
                      "complete": bool(expected_users) and curve["actual_users"][i] == expected_users,
                      "forecast_mwh": curve["forecast"][i], "actual_mwh": curve["actual"][i], "error_mwh": curve["error"][i]})
    arrived = sum(curve["actual_users"])
    expected = expected_users * len(hours) if expected_users is not None else None
    summary = {"complete": status == "complete", "expected_hours": len(hours), "complete_hours": sum(h["complete"] for h in hours),
               "expected_cells": expected, "arrived_cells": arrived, "missing_cells": expected - arrived if expected is not None else None,
               "forecast_mwh": curve["total_forecast_mwh"], "actual_mwh": curve["total_actual_mwh"], "arrived_mwh": curve["observed_actual_mwh"],
               "total_error_mwh": curve["total_error_mwh"], "net_error_mwh": curve["total_error_mwh"],
               "total_error_rate_pct": curve["total_error_rate_pct"]}
    if report_status == "adopted":
        summary.update(adopted_mwh=summary["forecast_mwh"], adopted_error_mwh=summary["net_error_mwh"])
        for h in hours:
            h.update(adopted_mwh=h["forecast_mwh"], adopted_error_mwh=h["error_mwh"])
    source_fields = ("review_id", "settlement_revision", "snapshot_id", "available_at",
                     "availability_basis", "semantics_version", "interval_semantics", "source_timezone_status",
                     "display_timezone", "outside_scope_users", "settlement_arrival", "curve", "participants")
    source_details = ("availability_status", "date_from", "date_to", "interval_status", "meter_scope",
                      "semantics_available_at", "semantics_details", "semantics_id", "semantics_statement",
                      "semantics_status", "unit_status")
    return {"report_type": "review", **_header(forecast, report_status), **{key: settled[key] for key in source_fields},
            **{key: settled[key] for key in source_details if key in settled},
            "status": status, "actual_scope": actual_scope, "hours": hours, "summary": summary, "accuracy": curve["accuracy"],
            "largest_absolute_error_hour": _largest_error(hours, "error_mwh", "arrived_users"),
            "frozen_scope": {"hours": settled["hours"], "summary": {**stats, "missing_cells": stats["expected_cells"] - stats["arrived_cells"]}},
            "report_context": build_report_context(dsn, forecast, review_user_codes=review.reference_user_codes(forecast))}


def candidate_review_report(dsn: str, candidate_id: str, revision: int | None = None, *, include_users=False, actual_scope="file",
                            focus=False, public_comparison=False, comparison_basis=None) -> dict:
    candidate = display_snapshot(candidates.read(dsn, candidate_id))
    return _review_report(dsn, candidate, revision, "candidate_preview", include_users=include_users,
                          actual_scope=actual_scope, focus=focus, public_comparison=public_comparison,
                          comparison_basis=comparison_basis)


def review_report(dsn: str, adoption_id: str, revision: int | None = None, *, include_users=False, actual_scope="file",
                  focus=False, public_comparison=False, comparison_basis=None) -> dict:
    adoption = display_snapshot(decisions.read_adoption(dsn, adoption_id))
    return _review_report(dsn, adoption, revision, "adopted", include_users=include_users,
                          actual_scope=actual_scope, focus=focus, public_comparison=public_comparison,
                          comparison_basis=comparison_basis)


def _review_report(dsn, snapshot, revision, status, *, include_users, actual_scope, focus, public_comparison, comparison_basis):
    market = snapshot["market"]
    revision = market_store(market).report_revision(dsn, market, revision)
    if focus:
        report = review.focused_review(dsn, snapshot, revision, public_comparison=public_comparison,
                                       comparison_basis=comparison_basis, actual_scope=actual_scope)
    elif status == "adopted":
        settled = review.review_adoption(dsn, snapshot, revision, actual_scope=actual_scope)
        report = _review_header(dsn, snapshot, settled, status)
        hours = settled["hours"]
        report["frozen_scope"].update(
            largest_absolute_error_hour=_largest_error(hours, "adopted_error_mwh", "arrived_users"),
            accuracy=review.hourly_accuracy(hours, settled["summary"]["complete"]))
        if include_users:
            report["users"] = settled["users"]
        actuals = {u["user_code"]: u["actuals"] for u in settled["users"]}
        report["error_attribution"] = review.hourly_attribution(snapshot, actuals)
        report["largest_comparable_error_hour"] = _largest_error(hours, "comparable_error_mwh", "comparable_cells")
    else:
        settled = review.candidate_comparison(dsn, snapshot, revision, include_users=include_users, actual_scope=actual_scope)
        report = _review_header(dsn, snapshot, settled, status)
        comparison = settled["comparison"]
        comparison["accuracy"] = review.hourly_accuracy(comparison["hours"], comparison["covered_users"] > 0, "error_mwh")
        comparison["largest_error_hour"] = _largest_error(comparison["hours"], "error_mwh")
        report.update(comparison=comparison, error_attribution=settled["error_attribution"])
        if include_users:
            report["users"] = settled["users"]
    if not focus:
        report["note"] = review.review_note(dsn, report["review_id"])["note"]
    report["note_model"] = report_narrative.review_model(report)
    return report


def adopted_csv(dsn: str, adoption_id: str, *, public_comparison=False, comparison_basis=None) -> str:
    snapshot = display_snapshot(decisions.read_adoption(dsn, adoption_id))
    context = build_report_context(dsn, snapshot, public_comparison=public_comparison, comparison_basis=comparison_basis)
    return report_csv.adopted_csv_text({**snapshot, **manual_reference_fields(snapshot),
                                        "note": _forecast_note(dsn, snapshot)}, context)


def candidate_csv(dsn: str, candidate_id: str, *, public_comparison=False, comparison_basis=None) -> str:
    return report_csv.candidate_csv_text(candidate_report(dsn, candidate_id, public_comparison=public_comparison,
                                                         comparison_basis=comparison_basis))


def review_csv(dsn: str, adoption_id: str, revision: int | None = None) -> str:
    return report_csv.review_csv_text(review_report(dsn, adoption_id, revision))


# Kept for existing Python callers; HTTP presentation uses the CSV module directly.
focus_csv_text = report_csv.focus_csv_text
review_csv_text = report_csv.review_csv_text
