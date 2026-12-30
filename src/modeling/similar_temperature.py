"""Temperature support and changes between consecutive dates at the original cutoff."""

from datetime import date
from itertools import combinations
from math import fsum

from . import similar_decision
from .load_patterns import DAY



def temperature_index(t):
    # One degree outside 18–24 C has twice the distance of a degree inside.
    return t + min(0., t-18) + max(0., t-24)


def distance(a, b):
    return fsum(abs(temperature_index(x)-temperature_index(y)) for x, y in zip(a, b, strict=True))/4


def _bands(t):
    """Keep cold and hot departures separate when averaging two reference days."""
    return 2*max(18-t, 0), min(6, max(t-18, 0)), 2*max(t-24, 0)


def pair_check(day, audit, observed, issued, base, forecast):
    """Compare the original selection with equally weighted pairs at the same cutoff."""
    rows = similar_decision.ordered(audit["candidates"])
    original = tuple(sorted(base["reference_dates"], reverse=True))
    result = {"action": "diagnostic_only", "original": original, "trial": original}
    if not audit["weather_used"] or not base["predictions"] or len(rows) < 2:
        return {**result, "status": "unavailable"}
    if tuple(sorted(similar_decision.selected(rows), reverse=True)) != original:
        raise ValueError("双日温度检查无法复现原选")
    days = {row["day"]: row for row in rows}
    lags = (0.75, 0.25) if audit["lag"] else (1.,)

    def gaps(ref):
        for i, weight in enumerate(lags):
            for city, share in audit["weights"].items():
                history = observed[city][ref-i*DAY]
                target = issued[city][day-i*DAY]["blocks"]
                for x, y in zip(history, target, strict=True):
                    for v, u in zip(_bands(x), _bands(y), strict=True):
                        yield share*weight*(v-u)/4

    vectors = {ref: tuple(gaps(ref)) for ref in days}

    def score(refs):
        if len(refs) == 1:
            return days[refs[0]]["score"]
        a, b = refs
        gap = fsum(abs(x+y) for x, y in zip(vectors[a], vectors[b], strict=True))
        return (gap + days[a]["age_penalty"] + days[b]["age_penalty"])/2

    def key(refs):
        mean = sum(days[d]["score"] for d in refs)/len(refs)
        return round(score(refs), 12), refs != original, mean, tuple(-d.toordinal() for d in refs)

    pairs = combinations(sorted(days, reverse=True), 2)
    best = min(original, min(pairs, key=key), key=key)
    result.update(original_score=score(original), best_score=score(best), best=best)
    if best != original:
        # With unrestricted fallback in the original pool the set of users with
        # two valid dates is identical for every pair. Verify the actual prediction.
        users = base["predictions"].keys()
        other = forecast(best).keys()
        if other != users:
            return {**result, "status": "coverage", "lost": len(users-other), "gained": len(other-users)}
    return {**result, "status": "trial", "trial": best}


def rank_target(rows, weights, history, target):
    """Retain the frozen lag, covered cities, age penalty and eligible pool."""
    result = []
    for row in rows:
        day = row["day"] if isinstance(row["day"], date) else date.fromisoformat(row["day"])
        today = fsum(w*distance(target[c], history[c][day]) for c, w in weights.items())
        score = similar_decision.thermal(today, row["previous"])+row["age_penalty"]
        result.append({**row, "today": today, "score": score})
    return similar_decision.ordered(result)


def _vintage(day, weights, issued):
    # A shared issue is independent of the times at which the two days arrived.
    runs = {tuple(issued[c][t].get(k) for k in ("model", "source_version", "issued_at"))
            for c in weights for t in (day, day-DAY)}
    if not all(all(run) for run in runs):
        return "unknown"
    return "same_run" if len(runs) == 1 else "mixed"


def _indexed_change(today, previous):
    return temperature_index(today)-temperature_index(previous)


def _trend_distance(day, ref, weights, observed, issued):
    def difference(city, i):
        target = _indexed_change(issued[city][day]["blocks"][i], issued[city][day-DAY]["blocks"][i])
        historical = _indexed_change(observed[city][ref][i], observed[city][ref-DAY][i])
        return abs(target-historical)
    return fsum(w*difference(c, i) for c, w in weights.items() for i in range(4))/4


def _block(day, i, refs, candidates, weights, observed, issued, lag):
    low, high, change, magnitude, mismatch = [], [], [], [], []
    for city, weight in weights.items():
        forecast = issued[city][day]["blocks"][i]
        samples = [observed[city][d][i] for d in candidates]
        if forecast < min(samples)-1:
            low.append(weight)
        if forecast > max(samples)+1:
            high.append(weight)
        if lag:
            delta = forecast-issued[city][day-DAY]["blocks"][i]
            change.append(weight*delta)
            magnitude.append(weight*abs(delta))
            for ref in refs:
                historical = observed[city][ref][i]-observed[city][ref-DAY][i]
                mismatch.append(weight*abs(delta-historical)/len(refs))
    return {"start": 6*i, "below_share": fsum(low), "above_share": fsum(high),
            "change_c": fsum(change) if lag else None, "magnitude_c": fsum(magnitude) if lag else None,
            "mismatch_c": fsum(mismatch) if lag else None}


def evaluate(day, audit, observed, issued):
    """Use only ranked history and issued forecasts. The delivery observation is not an input."""
    rows = similar_decision.ordered(audit["candidates"])
    if not rows:
        return {"status": "no_weather"}
    refs = audit["choices"]["similar"]
    lag, weights = audit["lag"], audit["weights"]
    candidates = [r["day"] for r in rows]
    if max(candidates) >= day or refs != similar_decision.selected(rows):
        raise ValueError("气温变化检查须使用原选日和交付前已评分的历史日期")
    blocks = [_block(day, i, refs, candidates, weights, observed, issued, lag) for i in range(4)]
    outside = [b["start"] for b in blocks if b["below_share"]+b["above_share"] >= .5]
    report = {"status": "compared" if lag else "no_previous", "blocks": blocks, "outside_hours": outside,
              "sample_days": len(rows), "outside": len(outside) >= 2,
              "scope": "预报与原参考日的分时温度变化试算。气象超出历史范围不说明负荷误差方向。"}
    if not lag:
        return report
    report["vintage"] = _vintage(day, weights, issued)
    if report["vintage"] != "same_run":
        report["warning"] = "两日预报无法确认同一次起报，温差可能包含预报更新的影响。"
    changes = {d: _trend_distance(day, d, weights, observed, issued) for d in candidates}
    alternative = similar_decision.ordered([
        {**r, "score": similar_decision.thermal(r["today"], changes[r["day"]])+r["age_penalty"]}
        for r in rows])
    picks = similar_decision.selected(alternative)
    magnitude = fsum(b["magnitude_c"] for b in blocks)/4
    mismatch = fsum(b["mismatch_c"] for b in blocks)/4
    details = [{"day": r["day"], "score": r["score"], "trend_distance": changes[r["day"]]}
               for r in alternative if r["day"] in refs or r["day"] in picks]
    return {**report, "magnitude_c": magnitude, "mismatch_c": mismatch, "large_change": magnitude >= 2,
            "mismatch": mismatch >= 2, "reference_dates": picks, "changed": set(picks) != set(refs),
            "scores": details}
