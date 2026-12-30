"""Hourly diagnostics on complete, paired portfolio curves, in MWh."""

from decimal import Decimal
from statistics import median

from ..amounts import exact_difference, exact_sum, scaled_magnitude


def paired_hours(actual, prediction):
    """One chronological 24-hour day. Missing amounts must be handled by the caller."""
    if len(actual) != 24 or len(prediction) != 24:
        raise ValueError("需提供完整的 24 段同户电量")
    return [
        {
            "hour": i,
            "actual_mwh": str(a),
            "predicted_mwh": str(p),
            "error_mwh": str(exact_difference(Decimal(p), Decimal(a))),
        }
        for i, (a, p) in enumerate(zip(actual, prediction, strict=True))
    ]


def summarize(hours):
    """Take magnitudes before aggregation. Zero-actual hours contribute to absolute error."""
    errors = [Decimal(h["error_mwh"]) for h in hours]
    absolute = Decimal(exact_sum(e.copy_abs() for e in errors))
    denominator = Decimal(exact_sum(Decimal(h["actual_mwh"]).copy_abs() for h in hours))
    return {
        "error_mwh": exact_sum(errors),
        "absolute_mwh": str(absolute),
        "mae": str(absolute / len(errors)),
        "wape_pct": str(scaled_magnitude(absolute, 100) / denominator) if denominator else None,
        "high": sum(e > 0 for e in errors),
        "low": sum(e < 0 for e in errors),
    }


def profile(days):
    """Return overall scores and the bias and MAE at each clock hour across full days."""
    if not days:
        return None
    points = [h for day in days for h in day]
    hourly = []
    for hour, group in enumerate(zip(*days, strict=True)):
        stats = summarize(group)
        hourly.append(
            {
                "hour": hour,
                "mae": stats["mae"],
                "median": str(median(Decimal(h["error_mwh"]) for h in group)),
                "bias": str(Decimal(stats["error_mwh"]) / len(days)),
                "high": stats["high"],
                "low": stats["low"],
            }
        )
    return {**summarize(points), "hours": hourly}
