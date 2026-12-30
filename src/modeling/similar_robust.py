"""Experimental one- or two-day selection under symmetric target temperature errors."""

from itertools import combinations
from math import fsum

from . import similar_consistency, similar_decision, similar_stability

VERSION = "similar_minimax_v1"


def choose(audits):
    """Minimize worst excess distance relative to each scenario's own best day."""
    rows = [similar_decision.ordered(a["candidates"]) for a in audits]
    if len(rows) != 3 or any(not r for r in rows):
        return None
    gaps = [{v["day"]: v["score"]-rank[0]["score"] for v in rank} for rank in rows]
    if not gaps[0].keys() == gaps[1].keys() == gaps[2].keys() or len(gaps[1]) < 2:
        return None
    days = list(gaps[1])

    def measure(refs):
        loss = [fsum(g[d] for d in refs)/len(refs) for g in gaps]
        return {"reference_dates": list(refs), "gaps": loss, "worst": max(loss)}

    def key(item):
        refs = item["reference_dates"]
        return item["worst"], fsum(item["gaps"]), len(refs), sorted(-d.toordinal() for d in refs)

    options = (measure(p) for n in (1, 2) for p in combinations(days, n))
    return {"base": measure(audits[1]["choices"]["similar"]), "proposal": min(options, key=key)}


def evaluate(base, audit, day, dates, issued, rerank, forecast, history, valid, masses):
    """Test the same rule around three forecasts. No target-day readings are requested."""
    result = {"version": VERSION, "offsets": [-1, 0, 1]}
    ranks = [audit if not i else rerank(dates, similar_stability.shift(issued, day, i)) for i in range(-2, 3)]
    center = choose(ranks[1:4])
    if center is None:
        return {**result, "status": "unavailable", "reasons": ["缺少两天可在三个温度情景下共同评分的日期"]}
    result.update(center)
    refs = center["proposal"]["reference_dates"]
    trial = forecast(refs, dates)
    impact = similar_stability.impact(base, trial, masses)
    reasons = list(impact["reasons"])
    if len(refs) == 2:
        pair, = similar_consistency.comparisons([{"day": d} for d in refs], history, valid, masses)
        result["pair"] = similar_consistency.assess(pair, len(masses), similar_decision.MIN_SHARE,
                                                     similar_decision.MAX_DIVERGENCE)
        reasons.extend("备选双日"+s for s in result["pair"]["reasons"])
    if min(refs) < min(base["reference_dates"]):
        reasons.append("备选引入更早的参考日")
    scenarios = []
    for i, offset in ((0, -1), (2, 1)):
        proposal = choose(ranks[i:i+3])
        if proposal is None:
            return {**result, "status": "unavailable", "reasons": ["扰动后无法重建可比候选池"]}
        other = proposal["proposal"]["reference_dates"]
        delta = similar_stability.impact(trial, forecast(other, dates), masses)
        scenarios.append({"offset": offset, "reference_dates": other, "changed": set(refs) != set(other),
                          **{k: delta[k] for k in ("hourly_gap", "gross_gap", "lost", "gained", "reasons")}})
        if delta["reasons"]:
            reasons.append(f"备选在 {offset:+d}℃ 情景需复核")
    return {**result, "status": "review" if reasons else "experimental", "reasons": reasons,
            "changed": set(refs) != set(base["reference_dates"]), "impact": impact,
            "scenarios": scenarios, **trial}
