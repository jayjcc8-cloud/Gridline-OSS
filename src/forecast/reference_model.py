"""Shared reference-day arithmetic for production candidates, periods and evaluation."""

from ..markets.history import curve_issue
from .reference_segments import segment_dates, segment_values


MANUAL_REFERENCE_METHOD = "manual_reference_days_v1"
SELECTED_METHOD = "selected_days_mean_v1"


def manual_reference_fields(snapshot):
    """Read the trader's frozen choice independently of each member's usable curves."""
    method = snapshot["method"]
    if method not in (MANUAL_REFERENCE_METHOD, SELECTED_METHOD):
        return {}
    params = snapshot["params"]
    dates = params["reference_dates"]
    segments = params.get("reference_segments")
    if method == MANUAL_REFERENCE_METHOD:
        shared = snapshot.get("shared_reference_dates")
        fallbacks = {day for days in (params.get("sample_fallbacks") or {}).values() for day in days}
        planned = segment_dates(segments) if segments else set(dates)
        if (not dates or shared != dates
                or (segments and (segments[0]["reference_dates"] != dates or segments[-1]["reference_dates"] != dates))
                or set(snapshot["reference_window_dates"]) != planned | fallbacks):
            raise ValueError("人工选择的日期与冻结参考日不一致，无法还原")
    return {"shared_reference_dates": dates, "reference_basis": params.get("reference_basis"),
            **({"reference_segments": segments} if segments else {})}


def model_user(code, meter_scope, scope_issue, dates, observations, period_count, max_days, min_days,
                *, segments=None, replacements=()):
    rejected = []
    curves = {}
    if not scope_issue:
        for day in dates:
            row = observations.get(day)
            reason = curve_issue(row, period_count)
            if reason:
                rejected.append({"date": day.isoformat(), "reason": reason})
                continue
            curves[day.isoformat()] = row["amounts"]
            if len(curves) == max_days:
                break
    detail = {}
    if segments:
        averages, gap, detail["reference_segments"] = segment_values(segments, curves, rejected, replacements, scope_issue)
    else:
        gap = scope_issue
        if not gap and len(curves) < min_days:
            gap = f"合格参考日 {len(curves)}/{min_days}"
        averages = [None] * period_count if gap else [
            format(sum(column) / len(curves), "f") for column in zip(*curves.values(), strict=True)
        ]
    processed = {day.isoformat(): observations[day]["sample_changes"] for day in dates
                 if observations.get(day, {}).get("sample_changes")}
    return {**detail, **({"sample_changes": processed} if processed else {}),
            "user_code": code, "meter_scope": meter_scope, "values": averages,
            "reference_dates": list(curves), "rejected_dates": rejected, "gap": gap}
