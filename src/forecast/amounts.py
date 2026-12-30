"""Forecast totals and shared MWh arithmetic."""

from ..amounts import exact_sum


def forecast_totals(hours):
    fields = ("model_subtotal_mwh", "estimate_mwh", "user_delta_mwh", "user_mwh", "group_delta_mwh", "adopted_mwh")
    totals = {key: exact_sum(h[key] for h in hours) for key in fields}
    models = [h["model_mwh"] for h in hours]
    totals["model_mwh"] = exact_sum(models) if None not in models else None
    return totals
