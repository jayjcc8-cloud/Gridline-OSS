"""Stress the actual reference and fallback dates using the original published calendar."""

from datetime import date, datetime
from decimal import Decimal

from ..markets import LOCAL
from ..markets.day_types import known_day_type
from . import similar_decision, similar_stability
from .load_patterns import DAY


def _last_break(first, day, cutoff):
    """Find the last day of an entire long break between a candidate and delivery."""
    run = 0
    t = day-DAY
    while t > first:
        label = known_day_type(t, cutoff)
        run = run+1 if label and label.startswith("法") else 0
        if run == 7:
            return t+6*DAY
        t -= DAY
    return None


def _alternative(choice, audit, pool, excluded, masses, rerank, forecast):
    refs = choice["reference_dates"]
    fills = choice["sample_fallbacks"]
    removed = sorted(set(refs) & excluded)
    affected = sorted(u for u, dates in fills.items() if excluded.intersection(dates))
    report = {"excluded": sorted(excluded), "removed_references": removed, "affected_fallbacks": affected}
    if not removed and not affected:
        return dict(report, status="unchanged", reference_dates=refs), choice
    retained = [d for d in pool if d not in excluded]
    new = rerank(retained)
    if not new["choices"]:
        return dict(report, status="no_reference"), choice
    if audit["weather_used"] and not new["weather_used"]:
        return dict(report, status="weather_lost"), choice
    picks = new["choices"]["similar"]
    trial = forecast(picks, retained)
    delta = similar_stability.impact(choice, trial, masses)
    before = {d.isocalendar()[:2] for d in refs}
    after = {d.isocalendar()[:2] for d in picks}
    report.update(reference_dates=picks, impact=delta, lost_cross_week=len(before) > 1 and len(after) == 1)
    if delta["lost"] or delta["gained"]:
        return dict(report, status="coverage_changed"), choice
    return dict(report, status="compared"), trial


def stress(origin, through, dates, choice, audit, masses, rerank, forecast):
    """Return a read-only diagnostic and same-roster alternatives for offline scores."""
    day = date.fromisoformat(origin["day"])
    cutoff = datetime.fromisoformat(origin["cutoff"])
    pool = sorted(set(dates), reverse=True)
    refs = set(choice["reference_dates"])
    used = refs.union(*choice["sample_fallbacks"].values())
    if (cutoff.utcoffset() is None or not through < cutoff.astimezone(LOCAL).date() < day
            or not refs or not used.issubset(pool) or pool[0] > through):
        raise ValueError("日历检查需要截止内的完整候选及补选日期")
    context = similar_decision.calendar_context(origin, pool, through, radius=14) or {}
    events = context.get("events", [])
    selected = refs | {day}
    main = [e for e in events if date.fromisoformat(e["day"]) in selected]
    near = [e for e in main if e.get("distance_days", 0) <= 7]
    winter = [e for e in main if e.get("nearest_day_off", "")[5:7] in ("01", "02")]
    special = {date.fromisoformat(e["day"]) for e in events
               if e["role"] == "reference" and e.get("distance_days", 0) <= 7}
    boundary = _last_break(pool[-1], day, cutoff)
    earlier = {d for d in pool if boundary and d < boundary}
    ordinary, first = _alternative(choice, audit, pool, special, masses, rerank, forecast)
    if earlier-special:
        current, second = _alternative(choice, audit, pool, special | earlier, masses, rerank, forecast)
    else:
        current, second = ordinary, first
    gap = current.get("impact", {}).get("hourly_gap")
    conflict = (current["status"] not in ("compared", "unchanged")
                or (current["status"] == "compared" and
                    (gap is None or Decimal(gap) > similar_decision.MAX_DIVERGENCE)))
    report = {"scope": "按原截止重选，只比较相同预测名单。未采用试算，缺少对照不能证明可靠。",
              "last_break_end": boundary, "crossing_references": sorted(refs & earlier),
              "events": near, "winter_events": winter, "ordinary": ordinary, "post_break": current,
              "conflict": conflict}
    return report, {"ordinary": first, "post_break": second}
