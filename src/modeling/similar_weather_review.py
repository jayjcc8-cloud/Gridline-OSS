"""After delivery, isolate target-weather error without changing any forecast or load score."""

from datetime import date, datetime
from math import fsum

from ..markets import LOCAL
from ..versions import fingerprint
from . import pattern_inputs, similar_decision, similar_revision, similar_weather_grid
from .similar_temperature import distance
from .similar_temperature import rank_target as _rank


def _errors(weights, observed, forecast):
    blocks = []
    for i in range(4):
        errors = {c: forecast[c][i]-observed[c][i] for c in weights}
        blocks.append({"start": 6*i, "mae_c": fsum(w*abs(errors[c]) for c, w in weights.items()),
                       "bias_c": fsum(w*errors[c] for c, w in weights.items())})
    return {"blocks": blocks, "mae_c": fsum(r["mae_c"] for r in blocks)/4,
            "index_distance": fsum(w*distance(forecast[c], observed[c]) for c, w in weights.items())}


def evaluate(pack, now, *, with_paths=False):
    """Only call after reproducing the original. Observations have their own receipt clock."""
    origin, audit = pack["origin"], pack["audit"]
    day = date.fromisoformat(origin["day"])
    cutoff = datetime.fromisoformat(origin["cutoff"])
    if day >= now.astimezone(LOCAL).date():
        return {"status": "pending"}
    if not audit["weather_used"]:
        return {"status": "no_weather"}
    weights = audit["weights"]
    cities = set(weights)
    archive = pattern_inputs.weather_directory(pack["market"])
    path = archive/"weather_observations.csv.gz"
    _, received = pattern_inputs._temperatures(path, {day}, now, cities, complete_batch=True,
                                              day_cutoffs={day: now}, with_source=True)
    if any(day not in received.get(c, {}) for c in cities):
        return {"status": "awaiting_observation", "cities": len(cities)}
    evidence = received[min(cities)][day]
    if datetime.fromisoformat(evidence["available_at"]) > now:
        raise ValueError("交付日气温晚于复核时点")
    actual = {c: received[c][day]["blocks"] for c in cities}
    rows = similar_decision.ordered(audit["candidates"])
    days = {date.fromisoformat(r["day"]) for r in rows}
    _, history = pattern_inputs._temperatures(path, days, cutoff, cities, day_cutoffs=dict.fromkeys(days, cutoff))
    if any(not days <= history.get(c, {}).keys() for c in cities):
        raise ValueError("原候选日气温在预测截止时不完整")
    measured = _rank(rows, weights, history, actual)
    picks = similar_decision.selected(measured)
    gaps = {r["day"]: r["score"]-measured[0]["score"] for r in measured}
    issued = {c: {date.fromisoformat(v["date"]): v for v in pack["forecasts"][c]} for c in cities}

    def compare(weather, refs, *, original=False):
        target = {c: weather[c][day]["blocks"] for c in cities}
        ranking = _rank(rows, weights, history, target)
        if similar_decision.selected(ranking) != refs or (original and ranking != rows):
            raise ValueError("无法复现原气象排序与参考日")

        def select(blocks):
            return similar_decision.selected(_rank(rows, weights, history, blocks))

        return {**_errors(weights, actual, target), "reference_dates": refs, "matches": set(refs) == set(picks),
                "block_switches": similar_revision.block_switches(target, actual, select, refs, picks),
                "observed_score_gap": fsum(gaps[d] for d in refs)/len(refs)}

    report = {"status": "verified", "cities": len(cities), "observed_dates": picks,
              "source": {k: v for k, v in evidence.items() if k != "blocks"},
              "observation_id": fingerprint(actual),
              "current": compare(issued, pack["results"]["similar"]["reference_dates"], original=True)}
    if with_paths:
        target = {c: issued[c][day]["blocks"] for c in cities}
        report["paths"] = similar_weather_grid.diagnostic_paths(
            target, actual, similar_weather_grid.selector(audit, history))
    update = pack.get("forecast_update", {})
    if "previous_dates" in update:
        provenance, previous = similar_revision._previous(pack["market"], day, cutoff, issued, cities)
        if previous is None or any(provenance[k] != update[k] for k in ("previous_source", "current_source")):
            raise ValueError("上批气象预报与留样来源不一致")
        report["previous"] = compare(previous, update["previous_dates"])
    return report
