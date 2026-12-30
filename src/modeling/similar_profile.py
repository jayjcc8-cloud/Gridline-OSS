"""Experimental shared-day ranking with observed user profiles and validated temperature response."""

from collections import Counter, defaultdict
from math import fsum
from statistics import median

from . import adaptive, predictability, similar_decision
from .load_patterns import DAY, MIN_DAYS
from .similar_temperature import temperature_index

def periodic(curves, calendar, day):
    """On ordinary workdays compare two predictions made strictly before each past target."""
    if day.weekday() not in range(1, 5):
        return False
    weekly, other = [], []
    for d in curves:
        prior = d-7*DAY
        if d.weekday() != day.weekday() or calendar[d] != "工" or prior not in curves or calendar[prior] != "工":
            continue
        alternative = next((t for i in range(1, 7) if (t := d-i*DAY) in curves and calendar[t] == "工"), None)
        if alternative:
            for errors, ref in ((weekly, prior), (other, alternative)):
                errors.append(fsum(abs(x-y) for x, y in zip(curves[d], curves[ref], strict=True)))
    wins = sum(a < b for a, b in zip(weekly, other, strict=True))
    return len(weekly) >= MIN_DAYS and 2*wins > len(weekly) and fsum(weekly) <= .8*fsum(other)


VERSION = "shared_profile_ranking_v1"
VARIANTS = ("profile", "thermal", "combined")
RELIABILITY = {"low": 1., "medium": .5, "high": .25}
MAX_USER_SHARE = .02
MAX_DEVIATION = .25
PROFILE_SCALE = 10
RESPONSE_SCALE = .02
MAX_BOOST = 2.


def _profile(curves, dates, kind, calendar, mass):
    """Centre over the user's observed candidates. Missing days have a neutral contribution."""
    pool = sorted((d for d in curves if calendar[d] == kind), reverse=True)
    if len(pool) < 5:
        return {}
    blocks = {d: [fsum(curves[d][i:i+6]) for i in range(0, 24, 6)] for d in pool}
    penalties = {}
    centres = {}
    for d in dates:
        if d not in blocks:
            continue
        peers = tuple(t for t in pool[:7] if t != d)[:6]
        if peers not in centres:
            centres[peers] = [median(col) for col in zip(*(blocks[t] for t in peers), strict=True)]
        deviation = fsum(abs(a-b) for a, b in zip(blocks[d], centres[peers], strict=True))
        penalties[d] = min(MAX_DEVIATION, deviation/mass)
    if len(penalties) < 2:
        return {}
    centre = fsum(penalties.values())/len(penalties)
    return {d: value-centre for d, value in penalties.items()}


def _response(curves, calendar, observed, target, gap, mass):
    weeks = adaptive.weekly_dates(curves, calendar, observed)
    if len(weeks) < 22:
        return []
    supported = {d for pair in weeks for d in pair}
    result = []
    for i, at in enumerate(target):
        values = [observed[d][i] for d in supported]
        if max(values)-min(values) < 4 or not min(values) <= at <= max(values):
            continue
        pairs, gain = adaptive.weekly_response(curves, observed, weeks, i, gap=gap)
        if gain is None or gain < .05:
            continue
        slope = adaptive._slope(pairs, at)
        # A validated cooling or heating response makes a mismatch more costly.
        boost = min(MAX_BOOST, 4*abs(slope)*gain/(mass*RESPONSE_SCALE))
        if boost:
            result.append({"start": 6*i, "gain": gain, "slope_mwh_per_c": slope, "boost": boost,
                           "pairs": len(weeks), "low": min(values), "high": max(values), "target": at})
    return result


def _distance(ref, day, weights, observed, issued, lag):
    def gap(offset):
        return fsum(weight*abs(temperature_index(issued[c][day-offset]["blocks"][i])
                               - temperature_index(observed[c][ref-offset][i]))
                    for (c, i), weight in weights.items())

    return similar_decision.thermal(gap(0*DAY), gap(DAY) if lag else None)


def raw_history(history, valid, u, end):
    return {d: history[u][d]["amounts"] for d in valid[u] if d <= end
            and history[u][d].get("source_record_status", "VALID") == "VALID"
            and not history[u][d].get("sample_changes")}


def _evidence(day, end, dates, history, valid, masses, calendar, cities, observed, issued, audit):
    total = fsum(masses.values())
    supported = fsum(m for u, m in masses.items() if cities[u] in audit["weights"])
    penalties = defaultdict(float)
    extras = defaultdict(float)
    users = {}
    for u in sorted(valid):
        mass, city = masses[u], cities[u]
        raw = raw_history(history, valid, u, end)
        weekly = predictability.weekly(raw, calendar, day, end, calendar[dates[0]])
        band = weekly["band"]
        detail = {"band": band, "weekly_pairs": weekly["n"], "city": city, "response": [], "profile": False}
        users[u] = detail
        if not mass:
            continue
        curves = {d: list(map(float, row)) for d, row in raw.items()}
        if band in RELIABILITY:
            differences = _profile(curves, dates, calendar[dates[0]], calendar, mass)
            detail["profile"] = bool(differences)
            weight = PROFILE_SCALE*min(mass/total, MAX_USER_SHARE)*RELIABILITY[band]
            for d, value in differences.items():
                penalties[d] += weight*value
        if city in audit["weights"]:
            detail["response"] = _response(curves, calendar, observed.get(city, {}), issued[city][day]["blocks"],
                                           (day-end).days, mass)
            for block in detail["response"]:
                extras[city, block["start"]//6] += mass/supported*block["boost"]
    scale = 4+fsum(extras.values())
    weights = {(c, i): (w+extras.get((c, i), 0))/scale for c, w in audit["weights"].items() for i in range(4)}
    return penalties, weights, users


def evaluate(day, end, audit, history, valid, masses, calendar, cities, observed, issued, base, forecast):
    """Only already scored dates can compete. Keep v3 intact, including its individual fallback rules."""
    ranking = similar_decision.ordered(audit["candidates"])
    original = base["reference_dates"]
    report = {"version": VERSION, "action": "diagnostic_only", "original": original,
              "variants": {}, "candidates": [], "users": {}}
    if not audit["weather_used"] or len(ranking) < 2 or not base["predictions"]:
        return {**report, "status": "unavailable"}
    dates = [r["day"] for r in ranking]
    if (not max(dates) <= end < day or original != similar_decision.selected(ranking)
            or any(calendar[d] != calendar[dates[0]] for d in dates)):
        raise ValueError("画像选日须沿用交付前同日型合格候选及原始排序")
    penalties, weights, users = _evidence(day, end, dates, history, valid, masses, calendar, cities, observed,
                                          issued, audit)
    responding = sum(bool(v["response"]) for v in users.values())
    report.update(status="trial", users=users, bands=dict(Counter(v["band"] for v in users.values())),
                  profile_users=sum(v["profile"] for v in users.values()), thermal_users=responding,
                  thermal_blocks=sum(len(v["response"]) for v in users.values()),
                  block_weights={c: [weights[c, i] for i in range(4)] for c in audit["weights"]})
    for row in ranking:
        d = row["day"]
        base_score = row["score"]
        adjustment = penalties[d]
        thermal_score = base_score
        if responding:
            distance = _distance(d, day, weights, observed, issued, audit["lag"])
            thermal_score = distance+row["age_penalty"]
        report["candidates"].append({"day": d, "age": row["age"], "original": base_score,
                                     "profile_adjustment": adjustment, "thermal_adjustment": thermal_score-base_score,
                                     "profile": base_score+adjustment, "thermal": thermal_score,
                                     "combined": thermal_score+adjustment})
    for method in VARIANTS:
        ordered = similar_decision.ordered([{**r, "score": r[method]} for r in report["candidates"]])
        proposal = similar_decision.selected(ordered)
        changed = set(proposal) != set(original)
        choice = forecast(proposal) if changed else base
        status = "changed" if changed else "unchanged"
        if choice["predictions"].keys() != base["predictions"].keys():
            status, choice = "coverage_fallback", base
        report["variants"][method] = {"status": status, "proposed": proposal, **choice}
    return report


def summary(trial):
    """Expose ranking evidence and coverage, never the internal per-user curves."""
    result = {k: v for k, v in trial.items() if k not in ("users", "variants")}
    result["variants"] = {}
    for key, row in trial["variants"].items():
        if "anchor" in row:
            result["variants"][key] = {k: row[k] for k in ("status", "anchor", "changes")}
            result["variants"][key]["covered"] = len(row["predictions"])
            continue
        result["variants"][key] = {"status": row["status"], "proposed": row["proposed"],
                                   "reference_dates": row["reference_dates"], "covered": len(row["predictions"]),
                                   "fallback_users": len(row["sample_fallbacks"]), "missing": len(row["missing"])}
    return result
