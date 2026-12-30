"""Compare paired Guangdong forecasts. No training, promotion or trading decisions."""

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from math import ceil
from random import Random

from ..amounts import exact_difference, exact_sum

METHODS = ("workbench", "ml")
ALLOCATION = ("workbench", "allocation")
# Relative decreases in hourly WAPE, in percent. These are research screens only.
TARGETS = {"absolute": 3, "gross": 1}
OBJECTIVES = {
    "portfolio": {"absolute": "energy"},
    "allocation": {"gross": "user_energy"},
    None: {"absolute": "energy", "gross": "user_energy"},
}


def _rate(numerator, denominator):
    if not denominator:
        return None
    return float(100 * numerator / denominator)


def _metrics(scores, layer):
    def total(key):
        return Decimal(exact_sum(s[key] for s in scores))

    result = {}
    if layer != "portfolio":
        gross = total("gross")
        result["user_wape_pct"] = _rate(gross, total("user_energy"))
        if layer == "allocation":
            # A subset of labels cannot establish a gain on the conserved portfolio.
            return {**result, "gross_mwh": str(gross)}
    rates = sorted((Decimal(s["absolute"]) / Decimal(s["energy"])
                    for s in scores if Decimal(s["energy"])), reverse=True)
    tail = rates[:ceil(len(rates) / 10)]
    # At fixed daily volumes, moving energy between hours cannot remove a day's net error.
    net = [Decimal(exact_sum(h["error_mwh"] for h in s["hours"])) for s in scores]
    floor = Decimal(exact_sum(v.copy_abs() for v in net))
    error, energy = total("absolute"), total("energy")
    return {
        "portfolio_wape_pct": _rate(error, energy),
        "fixed_daily_volume_floor_pct": _rate(floor, energy),
        "max_shape_gain_pp": _rate(exact_difference(error, floor), energy),
        **result,
        "net_mwh": exact_sum(net),
        "over_10pct_blocks": sum(len(s["over"]) for s in scores),
        "worst_decile_pct": _rate(sum(tail), len(tail)),
    }


def _improvement(pairs):
    """Both arms have the exact same exposure, including after dropping a day."""
    base = sum(x for x, _ in pairs)
    saved = [x - y for x, y in pairs]
    return _rate(sum(saved), base), sum(saved) > max(saved)


def _lower_bound(pairs):
    """Circular paired seven-day blocks. Used only for continuous calendar windows."""
    n = len(pairs)
    rng = Random(20261228)
    deltas = []
    values = [(float(x), float(x - y)) for x, y in pairs]
    for _ in range(4000):
        base = saved = 0.0
        for offset in range(0, n, 7):
            start = rng.randrange(n)
            for j in range(min(7, n - offset)):
                x, delta = values[(start + j) % n]
                base += x
                saved += delta
        if not base:
            return None
        deltas.append(100 * saved / base)
    return sorted(deltas)[99]


def _full_book_delta(rows, challenger, objectives):
    """Range of trial minus workbench error if all missing labels arrive, signed and unrestricted."""
    fields = {"absolute": "portfolio_mwh", "gross": "gross_mwh"}
    ranges = {fields[metric]: [] for metric in objectives}
    for row in rows:
        if row["status"] == "scored" and row["covered"] == row["roster"]:
            for metric in objectives:
                delta = exact_difference(Decimal(row["scores"][challenger][metric]),
                                         Decimal(row["scores"]["workbench"][metric]))
                ranges[fields[metric]].append((delta, delta))
        else:
            bound = row.get("partial_bounds")
            if not bound:
                return None
            if (bound["methods"] != [challenger, "workbench"]
                    or bound["missing_users"] != row["roster"] - row["covered"]):
                raise ValueError("广东缺项界限与配对方法或实绩覆盖不一致")
            for key, values in ranges.items():
                values.append(bound[key])
    return {key: [exact_sum(column) for column in zip(*pairs, strict=True)] for key, pairs in ranges.items()}


def _evaluate(rows, layer):
    rows = sorted(rows, key=lambda r: r["day"])
    fixed = rows[0].get("fixed_cutoff")
    # Use the last two closed calendar months plus newer receipts. A partial
    # initial month must not permanently disqualify a new portfolio.
    end = date.fromisoformat(rows[-1]["day"])
    month = (end + timedelta(days=1)).replace(day=1)
    for _ in range(2):
        month = (month - timedelta(days=1)).replace(day=1)
    if fixed:
        rows = [r for r in rows if r["day"] >= month.isoformat()]
    dates = [date.fromisoformat(r["day"]) for r in rows]
    start, end = dates[0], dates[-1]
    continuous = len(dates) == (end - start).days + 1
    methods = ALLOCATION if layer == "allocation" else METHODS
    scores = {k: [r["scores"][k] for r in rows] for k in methods}
    metrics = {k: _metrics(v, layer) for k, v in scores.items()}
    reasons = []
    if not fixed:
        reasons.append("rolling_cutoffs")
    if not continuous or start > month:
        reasons.append("need_two_full_months")
    if any(r["covered"] != r["roster"] or r["status"] != "scored" for r in rows):
        reasons.append("incomplete_coverage")
    objectives = OBJECTIVES[layer]
    if any(not Decimal(s[key]) for s in scores["workbench"] for key in objectives.values()):
        reasons.append("zero_denominator")
    improvements = {}
    for key in objectives:
        target = TARGETS[key]
        pairs = [(Decimal(a[key]), Decimal(b[key]))
                 for a, b in zip(scores["workbench"], scores[methods[1]], strict=True)]
        gain, stable = _improvement(pairs)
        lower = _lower_bound(pairs) if continuous and len(rows) >= 14 else None
        improvements[key] = {"relative_pct": gain, "target_pct": target, "positive_without_best_day": stable,
                             "lower_95_pct": lower}
        if gain is None or gain < target:
            reasons.append(key + "_target")
        if not stable or lower is None or lower <= 0:
            reasons.append(key + "_stability")
    if layer != "allocation":
        base, trial = (metrics[k]["worst_decile_pct"] for k in methods)
        if base is None or trial is None or trial > base:
            reasons.append("tail_risk")
    bounds = _full_book_delta(rows, methods[1], objectives)
    if layer == "allocation":
        detail = {"hourly_conserved": True, "full_book_gross_delta_mwh": bounds and bounds["gross_mwh"]}
    elif layer == "portfolio":
        detail = {"full_book_portfolio_delta_mwh": bounds and bounds["portfolio_mwh"]}
    else:
        detail = {"full_book_ml_minus_workbench": bounds}
    return {
        "from": str(start), "through": str(end), "days": len(rows), "fixed_cutoff": fixed,
        "roster": rows[0]["roster"], "cohort": rows[0]["cohort"], "roster_rule": rows[0]["roster_rule"],
        "methods": {k: rows[0]["methods"][k] for k in methods},
        "user_days": sum(r["covered"] for r in rows),
        "roster_days": sum(r["roster"] for r in rows),
        "metrics": metrics, "improvements": improvements,
        **detail,
        "decision": "hold" if reasons else "manual_review", "reasons": reasons,
    }


def compare(rows, *, layer=None):
    """The legacy joint comparison stays intact. The two research decisions are independent."""
    if layer not in OBJECTIVES:
        raise ValueError("广东复核只支持组合或逐户分配")
    methods = ALLOCATION if layer == "allocation" else METHODS
    kind = "allocation" if layer == "allocation" else "daily"
    rows = [r for r in rows if r["kind"] == kind and r["lead"] == 1]
    groups = defaultdict(list)
    seen = set()
    # The board may show a newer rolling preview. It cannot replace a fixed
    # comparison, even if the fixed challenger failed or is still pending.
    fixed_days = {r["day"] for r in rows if r.get("fixed_cutoff")}
    for r in rows:
        if not r.get("fixed_cutoff") and (layer == "allocation" or not r["primary"] or r["day"] in fixed_days):
            continue
        if layer == "allocation" and r.get("hourly_conserved") is not True:
            raise ValueError("逐户复核前须验证全预测名单逐时守恒")
        if r["day"] in seen:
            raise ValueError("广东同一交付日有多份主批")
        seen.add(r["day"])
        if not all(k in r["scores"] and r["methods"].get(k) for k in methods):
            continue
        for key in OBJECTIVES[layer].values():
            base, trial = (Decimal(r["scores"][k][key]) for k in methods)
            if not base.is_finite() or not trial.is_finite() or base < 0 or base != trial:
                raise ValueError("广东同批实绩分母不一致")
        key = (r["cohort"], r["roster_rule"], r.get("fixed_cutoff"), *(r["methods"][k] for k in methods))
        groups[key].append(r)
    return sorted((_evaluate(group, layer) for group in groups.values()),
                  key=lambda item: item["through"], reverse=True)
