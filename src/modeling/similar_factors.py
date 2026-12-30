"""Read-only multi-factor reranking on a frozen v3 candidate pool."""

from decimal import Decimal
from functools import cache
from itertools import pairwise
from math import fsum, isfinite

from . import similar_decision, similar_profile
from .load_patterns import DAY

VERSION = "multifactor_reference_v1"
SEGMENTS = ((0, 6), (6, 10), (10, 15), (15, 18), (18, 24))
SCALES = {"solar": 200.0, "humidity": 20.0, "rain": 1.0, "apparent": 2.0}
WEATHER = ("solar", "humidity", "rain")
FIXED = ("v3", *SCALES, "weather", "profile", "noon", "sensitive", "split", "combined")
METHODS = (*FIXED, "transition")


def available(profile, field):
    values = profile.get(field, ())
    return len(values) == 24 and all(x is not None and isfinite(x) for x in values)


def distance(a, b, field, start, stop):
    """An all-night window does not benefit from a solar match."""
    hours = [h for h in range(start, stop) if field != "solar" or 6 <= h < 18]
    if not hours:
        return 0.0
    return fsum(abs(a[field][h] - b[field][h]) for h in hours) / (len(hours) * SCALES[field])


def solar_pairs(past, calendar):
    """Match one week apart with comparable noon temperatures. No target-day outcomes."""
    noon = {
        d: (fsum(v["solar"][10:15]) / 5, fsum(v["temperature"][10:15]) / 5)
        for d, v in past.items()
        if available(v, "solar") and available(v, "temperature")
    }
    pairs = []
    for day in sorted(noon):
        prior = day - 7 * DAY
        if (
            prior not in noon
            or calendar[day] not in ("一", "工", "六", "日")
            or calendar[prior] != calendar[day]
        ):
            continue
        sun, temp = noon[day]
        previous, before = noon[prior]
        if abs(sun - previous) >= 100 and abs(temp - before) <= 3:
            pairs.append((day, prior) if sun > previous else (prior, day))
    return pairs


def responsive(curves, pairs):
    """An inverse historical association is not evidence of installed PV."""

    def dip(values):
        return fsum(values[10:15]) / 5 - fsum(values[8:10] + values[15:17]) / 4

    matches = [
        dip(curves[sunny]) < dip(curves[dim]) for sunny, dim in pairs if sunny in curves and dim in curves
    ]
    return len(matches) >= 6 and 3 * sum(matches) >= 2 * len(matches)


def user_evidence(history, valid, masses, calendar, dates, end, past, users):
    penalties = dict.fromkeys(dates, 0.0)
    pairs = solar_pairs(past, calendar)
    sensitive = set()
    total = fsum(masses.values())
    count = 0
    kind = calendar[dates[0]]
    for u in sorted(users):
        raw = similar_profile.raw_history(history, valid, u, end)
        curves = {d: list(map(float, row)) for d, row in raw.items()}
        if responsive(curves, pairs):
            sensitive.add(u)
        if not masses[u]:
            continue
        differences = similar_profile._profile(curves, dates, kind, calendar, masses[u])
        if differences:
            count += 1
            weight = similar_profile.PROFILE_SCALE * min(masses[u] / total, similar_profile.MAX_USER_SHARE)
            for d, difference in differences.items():
                penalties[d] += weight * difference
    return penalties, sensitive, count


def select(candidates, segment, weights, profile):
    """Apply the same v3 tie and pair rules to either fixed or walk-forward penalties."""

    def score(row):
        terms = row["daily"] if segment is None else row["segments"][segment]
        return (
            row["v3"]
            + fsum(scale * terms.get(k, 0.0) for k, scale in weights.items())
            + profile * row["profile"]
        )

    ranked = similar_decision.ordered(
        [{"day": r["day"], "age": r["age"], "score": score(r)} for r in candidates]
    )
    return tuple(similar_decision.selected(ranked))


def transition(variant, run):
    """Share both adjacent sources at the same hour. Retain the actual intraday ramps."""
    curves = {u: list(row) for u, row in variant["predictions"].items()}
    segments = [dict(row) for row in variant["segments"]]
    for left, right in pairwise(segments):
        if left["coverage_fallback"] or right["coverage_fallback"]:
            continue
        if set(left["reference_dates"]) == set(right["reference_dates"]):
            continue
        previous = run(tuple(left["reference_dates"]))["predictions"]
        following = run(tuple(right["reference_dates"]))["predictions"]
        for segment, other, hour in ((left, right, left["end"] - 1), (right, left, right["start"])):
            segment.setdefault("half_mix", []).append({"hour": hour, "other_dates": other["reference_dates"]})
            for u, row in curves.items():
                row[hour] = format((Decimal(previous[u][hour]) + Decimal(following[u][hour])) / 2, "f")
    return {"segments": segments, "predictions": curves}


def evaluate(day, end, audit, history, valid, masses, calendar, target, past, base, forecast=None):
    """Score the V3 candidates once. Only research callers supply a forecast for the controls."""
    ranking = similar_decision.ordered(audit["candidates"])
    original = base["reference_dates"]
    users = base["predictions"]
    report = {"version": VERSION, "action": "diagnostic_only", "variants": {}, "original": original}
    if len(ranking) < 2 or not audit["weather_used"] or not users:
        return {**report, "status": "unavailable"}
    dates = [r["day"] for r in ranking]
    if (
        not max(dates) <= end < day
        or any(d > end for d in past)
        or any(calendar[d] != calendar[dates[0]] for d in dates)
        or similar_decision.selected(ranking) != original
    ):
        raise ValueError("多因素选日须沿用相同截止、日型和原始排名")
    # Never advantage a candidate solely because its weather is missing.
    fields = [k for k in SCALES if available(target, k) and all(available(past.get(d, {}), k) for d in dates)]
    profile, sensitive, count = user_evidence(history, valid, masses, calendar, dates, end, past, users)
    report.update(
        status="trial",
        fields=fields,
        profile_users=count,
        sensitive_users=len(sensitive),
        sensitive_ids=sorted(sensitive),
    )

    def gaps(d, start, stop):
        return {k: distance(target, past[d], k, start, stop) for k in fields}

    report["candidates"] = [
        {
            "day": r["day"],
            "age": r["age"],
            "v3": r["score"],
            "profile": profile[r["day"]],
            "daily": gaps(r["day"], 0, 24),
            "segments": [gaps(r["day"], a, b) for a, b in SEGMENTS],
        }
        for r in ranking
    ]
    if forecast is None:
        return report

    @cache
    def pick(keys, segment=None, with_profile=False):
        return select(report["candidates"], segment, dict.fromkeys(keys, 1.0), with_profile)

    @cache
    def run(dates):
        return base if set(dates) == set(original) else forecast(list(dates))

    for key in FIXED[1:]:
        pieces = []
        curves = {u: [] for u in users}
        for i, (a, b) in enumerate(SEGMENTS):
            if key in ("split", "combined"):
                proposal = pick(WEATHER, i, key == "combined")
            elif key in ("noon", "sensitive"):
                proposal = pick(("solar",), i) if i == 2 else tuple(original)
            elif key == "profile":
                proposal = pick((), with_profile=True)
            else:
                proposal = pick(WEATHER if key == "weather" else (key,))
            picked = run(proposal)
            rejected = picked["predictions"].keys() != users.keys()
            if rejected:
                picked = base
            applied = sensitive if key == "sensitive" else users.keys()
            refs = picked["reference_dates"] if applied else original
            pieces.append(
                {
                    "start": a,
                    "end": b,
                    "proposed": list(proposal),
                    "reference_dates": refs,
                    "coverage_fallback": rejected,
                    "affected_users": len(applied) if refs != original else 0,
                }
            )
            for u, values in curves.items():
                row = picked["predictions"][u] if u in applied else users[u]
                values.extend(row[a:b])
        report["variants"][key] = {"segments": pieces, "predictions": curves}
    report["variants"]["transition"] = transition(report["variants"]["combined"], run)
    return report


def summary(trial):
    return {
        **{k: v for k, v in trial.items() if k not in ("sensitive_ids", "variants")},
        "variants": {k: v["segments"] for k, v in trial["variants"].items()},
    }


def preview(trial):
    """The preview shows only the covered subtotal, never individual trial forecasts."""
    result = summary(trial)
    result["subtotal_hours"] = {
        k: [str(sum(map(Decimal, col))) for col in zip(*v["predictions"].values(), strict=True)]
        for k, v in trial["variants"].items()
    }
    return result
