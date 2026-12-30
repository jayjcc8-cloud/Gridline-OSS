"""Freeze one weather-based reference selection for every member of a Guangdong portfolio."""

from .. import day_types
from . import weather_similarity, weather_weights
from ..history import curve_issue


def _gap(status, reason, weights=None):
    return {"status": status, "reason": reason, "selected_dates": [], "ranked_days": [],
            "excluded_days": [], "weather_version": None, "target": None, "weights": weights, "distance_method": None}


def select(*, delivery_date, cutoff, dates, history, members, scopes, conflicts,
           source, roster, weight_basis, period_count):
    invalid_members = [u for u in members if u in conflicts or scopes.get(u) != source["meter_scope"]]
    valid_members = set(members).difference(invalid_members)
    settled = {day for u in valid_members for day, row in history.get(u, {}).items()
               if curve_issue(row, period_count) is None}
    calendar_versions = {}
    target_type = None
    eligible_days = []
    try:
        target_type = day_types.day_type(delivery_date, cutoff)
        calendar_versions[delivery_date.isoformat()] = day_types.calendar_version(delivery_date, cutoff)
        for day in dates:
            if day in settled:
                calendar_versions[day.isoformat()] = day_types.calendar_version(day, cutoff)
                if day_types.day_type(day, cutoff) == target_type:
                    eligible_days.append(day)
    except ValueError as error:
        weather = _gap("missing_calendar", str(error))
    else:
        try:
            weights = weather_weights.province_weights(
                cutoff=cutoff, delivery_date=delivery_date, members=members, history=history,
                invalid_members=invalid_members, meter_scope=source["meter_scope"], weight_basis=weight_basis,
                roster=roster, source=source,
            )
        except weather_weights.WeatherWeightGap as error:
            weather = _gap("missing_weights", str(error), error.evidence)
        else:
            if eligible_days:
                weather = weather_similarity.select_reference_days(
                    delivery_date=delivery_date, cutoff=cutoff, candidate_dates=eligible_days, weights=weights,
                )
            else:
                weather = _gap("missing_reference_load", "可用结算窗口内没有同日型且有合格负荷实绩的历史日", weights)
    return {
        "day_type": target_type, "calendar_versions": calendar_versions,
        "calendar_basis": f"按交付日和历史日的市场日型匹配：{target_type or '待核'}",
        "reference_window_dates": [d.isoformat() for d in eligible_days],
        "shared_reference_dates": weather["selected_dates"],
        "weather_version": weather["weather_version"], "weather_selection": weather,
    }
