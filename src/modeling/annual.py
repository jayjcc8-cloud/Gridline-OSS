"""Historical annual-load research. All measurements are signed MWh."""

import argparse
import json
from calendar import monthrange
from collections import defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path
from statistics import median

from ..amounts import exact_sum
from ..forecast.metrics import summarize


def _days(month):
    return monthrange(month.year, month.month)[1]


def complete_months(user):
    """One total per comparable customer-month. Never prorate a missing day."""
    if user.get("direction_pending"):
        return {}
    blocked = user["month_issues"]
    daily = defaultdict(list)
    for day, curve in user["days"].items():
        month = date.fromisoformat(day).replace(day=1)
        if day[:7] in user["bills"]:
            raise ValueError(f"{day[:7]} 同时提供日明细和月账单，请先核对范围")
        if day[:7] in blocked or day in user["excluded_days"]:
            continue
        if len(curve) != 24 or None in curve:
            continue
        daily[month].append(Decimal(exact_sum(curve)))
    result = {m: Decimal(exact_sum(values)) for m, values in daily.items() if len(values) == _days(m)}
    for month, amount in user["bills"].items():
        if month not in blocked:
            result[date.fromisoformat(f"{month}-01")] = Decimal(amount)
    return result


def calendar_rates(months):
    """Collapse the supplied training months to signed daily rates by calendar month."""
    by_month = defaultdict(list)
    for month, amount in months.items():
        by_month[month.month].append(amount / _days(month))
    return {k: median(values) for k, values in by_month.items()}


def peer_estimates(rates, target, peers):
    """Scale each peer's target rate using only the recipient's observed months."""
    estimates = {}
    for key, other in peers.items():
        if other.get(target.month, 0) <= 0:
            continue
        scales = [rates[k] / other[k] for k in rates if rates[k] > 0 and other.get(k, 0) > 0]
        if scales:
            estimates[key] = median(scales) * other[target.month] * _days(target)
    return estimates


def baseline_plan(months, targets):
    """The caller supplies only observations available at the training cutoff."""
    history = sorted(months)
    if not history:
        return {}
    # Each observed calendar month has one vote, regardless of its number of years.
    rates = calendar_rates(months)
    fallback = median(rates.values())
    plan = {}
    for month in targets:
        k = month.month
        plan[month] = {
            "mwh": rates.get(k, fallback) * _days(month),
            "same_month": k in rates,
            "reference_months": [m for m in history if m.month == k] or history,
        }
    return plan


def annual_baseline(months, year):
    """Freeze at year start. Estimate a daily level separately for each calendar month."""
    return baseline_plan({m: v for m, v in months.items() if m.year < year},
                         [date(year, k, 1) for k in range(1, 13)])


def _score(points):
    return {
        "paired_months": len(points),
        "absolute_actual_mwh": exact_sum(abs(row["actual_mwh"]) for row in points),
        "paired_month_wape_pct": summarize(points)["wape_pct"] if points else None,
    }


def evaluate(data, year):
    """Score only measured targets, keeping full-year and partial-year evidence distinct."""
    if data["unit"] != "MWh" or data["interval_semantics"] != "HOUR_STARTING":
        raise ValueError("样本须为小时起始时段的 MWh 电量")
    if year > date.fromisoformat(data["through"]).year:
        raise ValueError("回测年超出历史样本")
    rows, groups = [], defaultdict(list)
    for user in data["users"]:
        actual = complete_months(user)
        plan = annual_baseline(actual, year)
        paired = sorted(plan.keys() & actual.keys())
        for month in paired:
            source = "bills" if month.strftime("%Y-%m") in user["bills"] else "days"
            groups[source].append({"actual_mwh": actual[month], "error_mwh": plan[month]["mwh"] - actual[month]})
        rows.append({
            "portfolio": user["portfolio"], "code": user["code"], "name": user["name"],
            "complete": [m.strftime("%Y-%m") for m in sorted(actual)],
            "training": sum(m.year < year for m in actual),
            "paired": len(paired), "same_month": sum(plan[m]["same_month"] for m in paired),
        })
    return {
        "year": year, "users": len(rows), "eligible": sum(bool(r["complete"]) for r in rows),
        "months": sum(len(r["complete"]) for r in rows),
        "paired_users": sum(r["paired"] > 0 for r in rows),
        "same_month_pairs": sum(r["same_month"] for r in rows),
        "full_year_pairs": sum(r["paired"] == 12 for r in rows),
        **_score([row for points in groups.values() for row in points]),
        "by_source": {source: _score(points) for source, points in groups.items()},
        "coverage": rows,
    }


def main():
    parser = argparse.ArgumentParser(description="年度样本覆盖与固定年初的历史验证")
    parser.add_argument("history", type=Path)
    parser.add_argument("--year", type=int, required=True)
    parser.add_argument("--details", action="store_true", help="同时输出逐户入选月份")
    args = parser.parse_args()
    result = evaluate(json.loads(args.history.read_text(encoding="utf-8")), args.year)
    if not args.details:
        result.pop("coverage")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
