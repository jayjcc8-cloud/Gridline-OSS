"""Evidence of a sustained bias available at a specific forecast cutoff."""

from decimal import Decimal, localcontext
from statistics import median

from .load_patterns import DAY
from .similar_decision import MIN_SHARE

MIN_BIAS_RUN = 3


def window(through):
    return [through-i*DAY for i in reversed(range(MIN_BIAS_RUN))]


def _curve(values):
    row = list(map(Decimal, values))
    if len(row) != 24 or not all(x.is_finite() for x in row):
        raise ValueError("连续偏差检查需要完整、有限的24时曲线")
    return row


def range_gap(actuals, current):
    """Signed distance to the closest boundary, zero inside the observed range."""
    if len(actuals) != MIN_BIAS_RUN:
        raise ValueError("逐户连续偏差检查需要完整窗口")
    return current - min(max(current, min(actuals)), max(actuals))


def account_direction(errors, actuals, current):
    """Classify one fixed account. Zero errors and ties break strict comparisons."""
    if len(errors) != MIN_BIAS_RUN:
        raise ValueError("逐户连续偏差检查需要完整窗口")
    run = 1 if min(errors) > 0 else -1 if max(errors) < 0 else 0
    gap = range_gap(actuals, current)
    outside = 1 if gap > 0 else -1 if gap < 0 else 0
    return run, outside


def _account_runs(current, masses, errors, actuals):
    groups = {1: [], -1: []}
    for u, values in errors.items():
        run, outside = account_direction(values, actuals[u], sum(map(Decimal, current[u])))
        if run:
            groups[run].append((u, run == outside))

    def summarize(rows):
        users = [u for u, _ in rows]
        outside = [u for u, beyond in rows if beyond]
        contributions = [sum(errors[u]) for u in users]
        net = sum(contributions, Decimal(0))
        largest = max(map(abs, contributions), default=Decimal(0))
        return {"users": len(users), "current_abs_mwh": str(sum((masses[u] for u in users), Decimal(0))),
                "run_error_mwh": str(net), "largest_share": str(largest/abs(net)) if net else None,
                "outside_users": len(outside),
                "outside_current_abs_mwh": str(sum((masses[u] for u in outside), Decimal(0)))}

    return {"high": summarize(groups[1]), "low": summarize(groups[-1])}


def evaluate(current, through, history):
    """history maps dates to (archived forecasts, actuals visible at this cutoff)."""
    dates = window(through)
    report = {"through": str(through), "dates": list(map(str, dates)), "users": len(current)}
    missing = [str(t) for t in dates if t not in history]
    if missing:
        return {**report, "status": "missing", "missing": missing}
    common = set(current)
    for day in dates:
        prediction, actual = history[day]
        common.intersection_update(prediction, actual)
    with localcontext() as ctx:
        ctx.prec = 60
        masses = {u: sum(map(abs, _curve(row))) for u, row in current.items()}
        volume = sum(masses.values())
        share = sum(masses[u] for u in common)/volume if volume else Decimal(0)
        report.update(common=len(common), volume_share=str(share))
        if not common or len(common) < MIN_SHARE*len(current) or share < Decimal(str(MIN_SHARE)):
            return {**report, "status": "coverage"}

        daily, rates = [], []
        by_user = {u: [] for u in sorted(common)}
        actuals = {u: [] for u in by_user}
        for day in dates:
            prediction, actual = history[day]
            amounts = [Decimal(0)]*24
            errors = []
            for u, run_errors in by_user.items():
                p, y = _curve(prediction[u]), _curve(actual[u])
                amounts = [a+b for a, b in zip(amounts, p, strict=True)]
                observed = sum(y)
                error = sum(p)-observed
                actuals[u].append(observed)
                run_errors.append(error)
                errors.append(error)
            denominator = sum(map(abs, amounts))
            if not denominator:
                return {**report, "status": "zero_prediction", "zero_day": str(day)}
            net = sum(errors)
            residual = net-(max(errors) if net > 0 else min(errors)) if net else net
            rates.append(net/denominator)
            daily.append({"day": str(day), "error_mwh": str(net), "prediction_abs_mwh": str(denominator),
                          "without_largest_mwh": str(residual)})
        report["daily"] = daily
        report["account_runs"] = _account_runs(current, masses, by_user, actuals)
        if min(rates) <= 0 <= max(rates):
            return {**report, "status": "mixed"}
        return {**report, "status": "same_direction", "direction": "high" if rates[0] > 0 else "low",
                "median_ratio": str(median(rates)),
                "survives_removal": all(Decimal(v["without_largest_mwh"])*rates[0] > 0 for v in daily)}
