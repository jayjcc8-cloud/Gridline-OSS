"""Estimate all-day zero persistence from observed user-days in the frozen Guangdong window."""

from collections import defaultdict
from datetime import date

from ..markets import full_zero_day
from . import load_ml_inputs as inputs
from .load_patterns import DAY
from .similar_profile import raw_history

MIN_CASES = 14


def band(flags):
    """Flags are consecutive calendar days, newest first. Missing days break the run."""
    if len(flags) < 3 or not all(flags[:3]):
        return None
    return "7+" if len(flags) >= 7 and all(flags[3:7]) else "3-6"


def groups(history, valid, end, zeroed):
    result = {}
    for user, dates in zeroed.items():
        raw = raw_history(history, valid, user, end)
        group = band([full_zero_day(raw.get(end - i * DAY)) for i in range(7)])
        if not group or dates != [str(end - i * DAY) for i in (2, 1, 0)]:
            raise ValueError("机器学习连续全零证据与结算日不符")
        result[user] = group
    return result


def observations(days, gap):
    start = min(days) - (gap + 6) * DAY
    flags = defaultdict(dict)
    for row in inputs.observed_rows("guangdong", start, max(days)):
        flags[row["reading_date"]][row["user_code"]] = full_zero_day(row["amounts"])
    for day in days:
        end = day - gap * DAY
        for user, zero in flags[end].items():
            if zero and user in flags[day]:
                group = band([flags[end - i * DAY].get(user) for i in range(7)])
                if group:
                    yield day, group, flags[day][user]


def fit(rows, through):
    counts = {k: {"samples": 0, "continued": 0} for k in ("3-6", "7+")}
    for day, group, continued in rows:
        if day <= through:
            counts[group]["samples"] += 1
            counts[group]["continued"] += int(continued)
    return counts


def calibrate(days, lag, end):
    days = [date.fromisoformat(d) for d in days]
    if max(days) > end or len(set(days)) != len(days):
        raise ValueError("连续全零训练日重复或越界")
    return fit(observations(days, lag + 1), end)


def allocate(values, users, protected, locked, bands, counts):
    """Use the conditional median for zero-heavy groups. Preserve hourly portfolio totals."""
    import numpy as np

    persistent = {
        k for k, c in counts.items()
        if c["samples"] >= MIN_CASES and 2 * c["continued"] > c["samples"]
    }
    selected = np.array([bands.get(u) in persistent for u in users]) & ~protected
    # Signed forecasts stay intact. Only unlocked positive cells can receive the residual.
    selected &= (values >= 0).all(axis=1)
    recipients = np.array([u not in bands for u in users]) & ~protected
    mass = np.where(recipients[:, None] & ~locked & (values > 0), values, 0.0)
    total = mass.sum(axis=0)
    move = values[selected].sum(axis=0)
    audit = {"groups": bands, "counts": counts, "applied": []}
    if np.any((move > 0) & (total == 0)):
        return values, dict(audit, fallback="无可分配户")
    result = values + mass * np.divide(move, total, out=np.zeros_like(total), where=total > 0)
    result[selected] = 0
    if not np.allclose(values.sum(0), result.sum(0), atol=1e-8, rtol=0):
        raise ValueError("连续全零处理前后逐时总量不符")
    audit["applied"] = [u for u, chosen in zip(users, selected, strict=True) if chosen]
    return result, audit
