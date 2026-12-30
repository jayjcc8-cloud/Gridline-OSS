"""Descriptive features for one metered user. No forecasts or roster decisions."""

from collections import Counter
from datetime import timedelta
from itertools import groupby
from statistics import mean, median

VERSION = "load_patterns_v1"
DAY = timedelta(days=1)
WINDOW = 84
LOOKBACK, MIN_DAYS = 28, 4
KINDS = ("一", "工", "六", "日", "法")


def _pct(ratio):
    return round(100 * ratio, 2)


def _shape(curve):
    total = sum(curve)
    if total <= 0 or min(curve) < 0:
        return None
    return [v / total for v in curve]


def group(label):
    if label and label.startswith("法"):
        return "法"
    return label if label in KINDS else None


def calendar_plan(calendar, *, previous_label=None, next_label=None):
    """Plan comparable dates once, before any user gaps are known."""
    days = {k: [] for k in KINDS}
    pairs = {k: [] for k in KINDS}
    ordinary = sorted(t for t, label in calendar.items() if label == "工" and 1 <= t.weekday() <= 4)
    for d in sorted(calendar):
        kind = group(calendar[d])
        if kind is None:
            continue
        days[kind].append(d)
        if kind != "法":
            monday = d - d.weekday() * DAY
            # A Tuesday must never vote for its own comparison baseline.
            refs = [t for t in ordinary if monday < t <= monday + 4 * DAY and t != d]
            pairs[kind].append(([d], refs, monday))
    # Keep the full calendar boundary even if the user's readings have holes.
    for holiday, dates in groupby(sorted(calendar), lambda t: group(calendar[t]) == "法"):
        if not holiday:
            continue
        block = list(dates)
        before = calendar.get(block[0] - DAY, previous_label)
        after = calendar.get(block[-1] + DAY, next_label)
        if group(before) in (None, "法") or group(after) in (None, "法"):
            continue  # The visible part of a holiday may be cut off at either end.
        refs = [t for t in ordinary if block[0] - 14 * DAY <= t < block[0]][-4:]
        pairs["法"].append((block, refs, block[0]))
    return days, pairs


def _comparison(samples, refs):
    if len(refs) < 3:
        return None
    baseline = median(map(sum, refs))
    total = median(map(sum, samples))
    if baseline <= 0 or total < 0:
        return None
    shapes = [s for c in samples if (s := _shape(c)) is not None]
    others = [s for c in refs if (s := _shape(c)) is not None]
    distance = None
    if len(shapes) == len(samples) and len(others) >= 3:
        # Total variation of the two normalized 24-hour distributions.
        center = [sum(col) / len(others) for col in zip(*others)]
        distance = median(sum(abs(x - y) for x, y in zip(s, center)) / 2 for s in shapes)
    return round(total / baseline, 12), distance


def _day_type(curves, dates, pairs):
    visible = [curves[d] for d in dates if d in curves]
    rows = []
    for targets, refs, period in pairs:
        if any(d not in curves for d in targets):
            continue
        value = _comparison([curves[d] for d in targets], [curves[d] for d in refs if d in curves])
        if value is not None:
            rows.append((targets[-1], period, *value))
    levels = [level for _, _, level, _ in rows]
    shapes = [s for _, _, _, s in rows if s is not None]
    periods = len({p for _, p, _, _ in rows})
    votes = Counter("lower" if x < 0.9 else "higher" if x > 1.1 else "similar" for x in levels)
    status = "insufficient"
    if periods >= 4:
        top, n = votes.most_common(1)[0]
        status = top if n >= 0.75 * len(levels) else "mixed"
        if status == "similar":
            if len({p for _, p, _, s in rows if s is not None}) < 4:
                status = "level_only"
            elif sum(0.9 <= x <= 1.1 and s is not None and s <= 0.10 for _, _, x, s in rows) < 0.75 * len(rows):
                status = "shape_differs"
    return {
        "status": status, "periods": periods, "votes": dict(votes), "days": len(visible),
        "daily_mwh": round(median(map(sum, visible)), 6) if visible else None,
        "hours": _average_curve(visible) if visible else [],
        "ratio_pct": _pct(median(levels)) if levels else None,
        "shape_pct": _pct(median(shapes)) if shapes else None,
        "shape_count": len(shapes), "latest": max((r[0] for r in rows), default=None),
    }


def change_band(samples, scale):
    center = median(samples)
    mad = median(abs(x - center) for x in samples)
    limit = max(abs(center) * 0.2, mad * 3, scale * 0.05)
    return center, limit


def _direction(samples, value, scale):
    center, limit = change_band(samples, scale)
    return 1 if value > center + limit else -1 if value < center - limit else 0


def _average_curve(curves):
    return [format(sum(col) / len(curves), ".8f") for col in zip(*curves, strict=True)]


def _reference_curves(curves, calendar, first, kind, holiday_pairs):
    if group(kind) == "法":
        # An extended holiday contributes at most once for each exact calendar label.
        history = []
        for block, _, _ in holiday_pairs:
            if block[-1] >= first or any(t not in curves for t in block):
                continue
            matches = [curves[t] for t in block if calendar[t] == kind]
            if matches:
                history.append([median(col) for col in zip(*matches, strict=True)])
        return history
    if group(kind) is None:
        return []
    return [c for t, c in curves.items() if t < first and calendar[t] == kind]


def _change(curves, calendar, days, holiday_pairs, status):
    """Extend the confirmed run backwards only across contiguous, independently tested days."""
    start = 18 if status.startswith("evening_") else 0
    direction = 1 if status.endswith("up") else -1
    first = days[0]
    for offset in range(1, 12):
        d = days[0] - offset * DAY
        if d not in curves:
            break
        history = _reference_curves(curves, calendar, d, calendar[d], holiday_pairs)
        if len(history) < 4:
            break
        scale = median(map(sum, history))
        amounts = [sum(c[start:]) for c in history]
        if scale <= 0 or _direction(amounts, sum(curves[d][start:]), scale) != direction:
            break
        first = d
    ratios = []
    for d in days:
        refs = _reference_curves(curves, calendar, first, calendar[d], holiday_pairs)
        if len(refs) >= 4:
            base = median(sum(c[start:]) for c in refs)
            if base > 0:
                ratios.append(sum(curves[d][start:]) / base)
    factor = max(0.5, min(2.0, median(ratios))) if len(ratios) == 3 else 1.0
    return {"change_start": first, "factor": factor}


def _recent(curves, calendar, end, holiday_pairs):
    """Do not bridge gaps or compare weekends against raw weekday volumes."""
    days = [end - i * DAY for i in (2, 1, 0)]
    if not all(d in curves for d in days):
        return {"status": "missing"}
    recent = [curves[d] for d in days]
    result = {"actual": _average_curve(recent)}
    if all(not any(c) for c in recent):
        return {**result, "status": "zero"}
    refs = []
    directions, evenings, deltas = [], [], []
    for d in days:
        history = _reference_curves(curves, calendar, days[0], calendar[d], holiday_pairs)
        if len(history) < 4:
            return {**result, "status": "insufficient"}
        totals = [sum(c) for c in history]
        scale = median(totals)
        if scale <= 0:
            return {**result, "status": "insufficient"}
        refs.append([median(col) for col in zip(*history, strict=True)])
        deltas.append(sum(curves[d]) - scale)
        directions.append(_direction(totals, sum(curves[d]), scale))
        evenings.append(_direction([sum(c[18:]) for c in history], sum(curves[d][18:]), scale))
    overall = directions[0] if len(set(directions)) == 1 else 0
    evening = evenings[0] if len(set(evenings)) == 1 else 0
    status = {1: "up", -1: "down"}.get(overall) or {1: "evening_up", -1: "evening_down"}.get(evening, "steady")
    return {
        **result, "status": status, "evening": evening, "reference": _average_curve(refs),
        "delta_mwh": round(mean(deltas), 6),
        **(_change(curves, calendar, days, holiday_pairs, status) if overall or evening else {}),
    }


def _temperature(curves, calendar, temperatures):
    """Retrospective observed-weather diagnostic, never a day-ahead accuracy score."""
    points = [(temperatures[d], sum(curves[d][12:18])) for d in sorted(curves)
              if calendar[d] == "工" and d.weekday() in range(1, 5) and d in temperatures]
    base, analog = [], []
    for index in range(16, len(points)):
        temp, actual = points[index]
        # Same historical pool and same number of observations. Ties prefer more recent days.
        pool = points[index - 16:index][::-1]
        temps = [pair[0] for pair in pool]
        if max(temps) - min(temps) < 4:
            continue
        nearest = sorted(pool, key=lambda pair: abs(pair[0] - temp))[:5]
        base.append(abs(median(y for _, y in pool[:5]) - actual))
        analog.append(abs(median(y for _, y in nearest) - actual))
    result = {"days": len(points), "tests": len(base), "status": "insufficient", "gain_pct": None}
    if len(base) < 10:
        return result
    result.update(recent_mae=round(mean(base), 6), weather_mae=round(mean(analog), 6))
    if sum(base) == 0:
        return {**result, "status": "no_gain"}
    gain = 1 - sum(analog) / sum(base)
    return {**result, "gain_pct": _pct(gain), "status": "gain" if gain > 0 else "no_gain"}


def describe(curves, calendar, plan, end, temperatures, *, observed=None):
    """Use complete 24-hour curves in MWh. None of the labels imply a cause."""
    days, pairs = plan
    totals = [sum(c) for c in curves.values()]
    regular = [sum(c) for d, c in curves.items() if calendar[d] == "工" and d.weekday() in range(1, 5)]
    center = median(regular) if len(regular) >= 8 else None
    spread = median(abs(v - center) for v in regular) / center if center and center > 0 else None
    return {
        "days": len(curves), "latest": max(curves, default=None),
        "daily_mwh": round(median(totals), 6) if totals else None,
        "dispersion_pct": _pct(spread) if spread is not None else None,
        "day_types": {k: _day_type(curves, days[k], pairs[k]) for k in KINDS},
        "holidays": [{"day": d, "label": calendar[d], "mwh": round(sum(curves[d]), 6) if d in curves else None}
                     for d in days["法"]],
        "recent": _recent(curves if observed is None else observed, calendar, end, pairs["法"]),
        "temperature": _temperature(curves, calendar, temperatures),
    }
