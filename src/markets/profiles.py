"""Ranked usage and day-type means from effective settlement user-days."""

from collections import defaultdict
from decimal import Decimal
from fractions import Fraction


from ..amounts import exact_sum
from .day_types import day_type
from .history import curve_issue


def typical_curves(rows, cutoff):
    samples = defaultdict(list)
    excluded = defaultdict(int)
    for row in rows:
        if curve_issue(row, 24) is not None:
            excluded["incomplete"] += 1
            continue
        try:
            kind = day_type(row["reading_date"], cutoff)
        except ValueError:
            excluded["calendar"] += 1
            continue
        samples[kind].append(row)
    curves = []
    for kind in sorted(samples, key=lambda k: ({"一": 0, "工": 1, "六": 2, "日": 3}.get(k, 4), k)):
        days = samples[kind]
        hours = [format(Decimal(exact_sum(column)) / len(days), "f")
                 for column in zip(*(d["amounts"] for d in days), strict=True)]
        daily = Decimal(exact_sum(exact_sum(d["amounts"]) for d in days)) / len(days)
        curves.append({"day_type": kind, "dates": sorted(d["reading_date"] for d in days),
                       "count": len(days), "hours": hours, "daily_mean": format(daily, "f")})
    return {"curves": curves, "observed_days": len(rows), "excluded": dict(excluded)}


def complete_usage(rows):
    totals = defaultdict(list)
    for row in rows:
        if curve_issue(row, 24) is None:
            totals[row["user_code"]].append(Decimal(exact_sum(row["amounts"])))
    return {code: (Decimal(exact_sum(days)), len(days)) for code, days in totals.items()}


def ranked_profiles(users, usage):
    # Compare unrounded ratios before formatting. A measured zero or export ranks above missing.
    def rank(user):
        code = user["user_code"]
        if code in usage:
            total, count = usage[code]
            return (False, -Fraction(total) / count, code)
        return (True, 0, code)

    result = []
    for user in sorted(users, key=rank):
        total, count = usage.get(user["user_code"], (None, 0))
        value = total / count if count > 1 else total
        result.append({**user, "rank_mwh": format(value, "f") if value is not None else None, "complete_days": count})
    return result
