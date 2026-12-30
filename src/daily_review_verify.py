"""Recompute Hainan review ledger rows from the frozen users and settlement curves.

The displayed comparison and contribution tables cannot validate one another.
Candidate comparisons use a fixed cohort. Adopted comparisons use the available
user-hours and keep the unallocated group adjustment separate.
"""

from decimal import Decimal
from typing import NamedTuple

from .amounts import exact_difference, exact_sum, scaled_magnitude


class _Pair(NamedTuple):
    code: str
    actual: Decimal
    model: Decimal | None
    prediction: Decimal
    error: Decimal
    adjustment: Decimal | None


def _number(value):
    return None if value is None else Decimal(str(value))


def _sum(values):
    return _number(exact_sum(values))


def _improvement(before, after):
    if before is not None and after is not None:
        return exact_difference(before.copy_abs(), after.copy_abs())
    return None


def _rate(error, actual):
    if actual and error is not None:
        return scaled_magnitude(error, 100) / actual.copy_abs()
    return None


def _comparison(hours, readings, pairs, adopted):
    counts = (len(readings), len(readings) - readings.count(None))
    observed = _sum(readings)
    full = observed if counts[0] == counts[1] else None
    actual = _sum(p.actual for p in pairs)
    prediction = _sum(p.prediction for p in pairs)
    error = exact_difference(prediction, actual)
    if not adopted:
        return counts, (full, prediction, actual, error), _rate(error, actual)

    modeled = [p for p in pairs if p.model is not None]
    model_actual = _sum(p.actual for p in modeled)
    model = _sum(p.model for p in modeled)
    adjusted = _sum(p.prediction for p in modeled)
    model_error = exact_difference(model, model_actual)
    quantity = _sum(h["adopted_mwh"] for h in hours)
    group = _sum(h["group_delta_mwh"] for h in hours)
    final_error = exact_difference(quantity, full)
    amounts = (observed, full, quantity, final_error, group, actual, prediction, error,
               model_actual, model, model_error, adjusted,
               _improvement(model_error, exact_difference(adjusted, model_actual)), _improvement(error, final_error))
    return (*counts, len(pairs), len(modeled)), amounts, _rate(final_error, full)


def _pair(code, user, actual, i, adopted, targets):
    model = _number(user["values"][i])
    prediction = _number(user["final"][i]) if adopted else model
    if prediction is None or actual is None:
        return None
    adjustment = None
    if adopted and ((i, code) in targets or (user.get("shutdown") and user["targets"][i] is not None)):
        baseline = model if model is not None else _number(user["estimates"][i])
        adjustment = exact_difference(prediction, baseline)
    return _Pair(code, actual, model, prediction, exact_difference(prediction, actual), adjustment)


def _references(user, i):
    if user.get("zeroed"):
        return ""
    for segment in user.get("reference_segments") or ():
        if segment["start_hour"] <= i < segment["end_hour"]:
            return "" if segment.get("gap") else "、".join(segment["reference_dates"])
    return "、".join(user["reference_dates"])


def expected_rows(source, users, curves):
    """Return raw comparisons, signed subtotals and ordered contributors. Never sum rounded CSV cells."""
    adopted = bool(source.get("adoption_id"))
    targets = {(item["hour"], item["user_code"]) for edit in source.get("adjustments", ())
               for item in edit["items"] if item["kind"] == "user_target"}
    comparisons, attribution, contributors = [], [], []
    all_readings, all_pairs = [], []
    for i, hour in enumerate(source["hours"]):
        readings = [curve[i] for curve in curves.values()]
        pairs = [pair for code, user in users.items()
                 if (pair := _pair(code, user, curves[code][i], i, adopted, targets)) is not None]
        all_readings.extend(readings)
        all_pairs.extend(pairs)
        comparisons.append(_comparison([hour], readings, pairs, adopted))

        under = sorted((p for p in pairs if p.error < 0), key=lambda p: (p.error, p.code))
        over = sorted((p for p in pairs if p.error > 0), key=lambda p: (p.error.copy_negate(), p.code))
        missing = len(curves) - len(pairs)
        net = _sum(p.error for p in pairs)
        group = _number(hour["group_delta_mwh"]) if adopted else None
        change = _sum([0, *(p.adjustment for p in pairs)]) if adopted and pairs else None
        total = net if not adopted else (_sum((net, group)) if not missing else None)
        attribution.append((len(pairs), missing, len(under), _sum([0, *(p.error for p in under)]) if pairs else None,
                            len(over), _sum([0, *(p.error for p in over)]) if pairs else None, change, net, group, total))
        for p in under[:3] + over[:3]:
            contributors.append((hour["interval_start"], p.code, (p.model, p.prediction, p.actual, p.error),
                                 _references(users[p.code], i)))

    # Improvements use absolute errors of the daily totals. Percentages average 24 eligible hourly rates.
    counts, amounts, _ = _comparison(source["hours"], all_readings, all_pairs, adopted)
    rates = [rate for _, _, rate in comparisons]
    comparisons.append((counts, amounts, _sum(rates) / 24 if len(rates) == 24 and None not in rates else None))
    return comparisons, attribution, contributors
