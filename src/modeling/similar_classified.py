"""Diagnostic class choices anchored to the same shared v3 forecast and coverage."""

from collections import Counter, defaultdict
from decimal import localcontext
from math import fsum

from . import load_patterns, portfolio_guard, similar_decision, similar_offsets
from . import similar_marginal as marginal
from . import similar_profile as profile

VERSION = "class_ranking_v1"
VARIANTS = ("classified", "guarded")
ACTIVE = ("thermal", "periodic", "regular")


def _classify(detail, day, end, curves, calendar, kind):
    if (day-end).days > similar_decision.MAX_GAP_DAYS:
        return "stale"
    if detail["band"] not in ("low", "medium"):
        return detail["band"]
    recent = load_patterns._recent(curves, calendar, end, [])["status"]
    if recent in ("missing", "insufficient", "zero"):
        return recent
    if recent != "steady":
        return "shift"
    if detail["response"]:
        return "thermal"
    if not detail["profile"]:
        return "insufficient"
    return "periodic" if kind == "工" and profile.periodic(curves, calendar, day) else "regular"


def _rank(label, members, users, raw, masses, ranking, day, calendar, observed, issued, lag):
    weekly = label == "periodic"
    pool = [r for r in ranking if not weekly or r["day"].weekday() == day.weekday()]
    dates = [r["day"] for r in pool]
    if len(dates) < 2:
        return []
    scale = fsum(masses.values())
    weights = defaultdict(float)
    shares = {u: min(masses[u]/scale, profile.MAX_USER_SHARE)*profile.RELIABILITY[users[u]["band"]]
              for u in members}
    for u, w in shares.items():
        detail = users[u]
        if label == "thermal":
            for b in detail["response"]:
                weights[detail["city"], b["start"]//6] += w*b["boost"]
        else:
            curves = {d: c for d, c in raw[u].items() if not weekly or d.weekday() == day.weekday()}
            penalties = profile._profile(curves, dates, calendar[dates[0]], calendar, masses[u])
            for d, cost in penalties.items():
                weights[d] += w*cost
    if not weights:
        return []
    if label == "thermal":
        total = fsum(weights.values())
        weights = {k: v/total for k, v in weights.items()}
    else:
        total = fsum(shares.values())
        weights = {d: profile.PROFILE_SCALE*v/total for d, v in weights.items()}
    rows = []
    for r in pool:
        d = r["day"]
        signal = (profile._distance(d, day, weights, observed, issued, lag)
                  if label == "thermal" else weights.get(d, 0.))
        rows.append({"day": d, "age": r["age"], "original": r["score"], "signal": signal,
                     "age_penalty": r["age_penalty"], "score": (r["score"]+signal+r["age_penalty"])/2})
    return similar_decision.ordered(rows)


def _test(errors, total, delta):
    alone, last = [], []
    for error in errors:
        a, b = marginal._impact(error, total, delta)
        alone.append(sum(a))
        last.append(sum(b))
    return marginal._verdict(alone, last)


def _guard(base, adjusted, labels, pool):
    # HTTP requests and high-precision replay jobs must serialize the same coverage and losses.
    with localcontext() as context:
        context.prec = 90
        return _assess(base, adjusted, labels, pool)


def _assess(base, adjusted, labels, pool):
    moves = marginal._changes(base, adjusted)
    exposure = marginal.move_exposure(moves, labels, "class")
    support = portfolio_guard.coverage(pool, base)
    core = set(support.pop("core"))
    audit = {**support, "core_users": len(core), "changed": len(moves), "retained": 0, "tests": {},
             "exposure": [{k: row[k] for k in ("band", "hour", "kind", "net", "gross_mwh")}
                          for row in exposure["rows"]]}
    if not moves or support["fallback"]:
        if not moves:
            audit["fallback"] = "no_adjustments"
        return base, audit
    initial = marginal._sum([marginal._curve(base[u]) for u in core])
    errors = [marginal._diff(initial, marginal._sum([marginal._curve(pool[d][u]) for u in core]))
              for d in support["dates"]]
    groups = defaultdict(list)
    for u in moves:
        if u in core:
            groups[labels[u]].append(u)
    total = marginal._sum([v for u, v in moves.items() if u in core])
    keep = set()
    for label, members in groups.items():
        test = _test(errors, total, marginal._sum([moves[u] for u in members]))
        audit["tests"][label] = {**test, "tested": len(members)}
        if test["status"] == "supported":
            keep.update(members)
    if not keep:
        audit["fallback"] = "no_supported_class"
        return base, audit
    retained = marginal._sum([moves[u] for u in sorted(keep)])
    audit["joint"] = _test(errors, retained, retained)
    if audit["joint"]["status"] != "supported":
        audit["fallback"] = "joint_failed"
        return base, audit
    audit["retained"] = len(keep)
    return marginal.screened(base, adjusted, keep), audit


def extend(trial, day, end, audit, history, valid, masses, calendar, observed, issued, base, forecast, *,
           offset_check=False, amplitude=False):
    """Append two private full-cohort trials. No class may change the shared baseline or fill policy."""
    trial["classification"] = {"version": VERSION, "status": trial["status"]}
    if trial["status"] != "trial":
        return
    ranking = similar_decision.ordered(audit["candidates"])
    original = base["reference_dates"]
    users = trial["users"]
    labels, raw = {}, {}
    initial = base["predictions"]
    adjusted = initial.copy()
    excluded = set(original).union(*base["sample_fallbacks"].values())
    for u in sorted(initial):
        raw[u] = {d: list(map(float, row)) for d, row in profile.raw_history(history, valid, u, end).items()}
        if u in base["sample_fallbacks"] or not set(original) <= raw[u].keys():
            label = "indirect"
        elif not masses[u]:
            label = "insufficient"
        else:
            label = _classify(users[u], day, end, raw[u], calendar, calendar[original[0]])
        labels[u] = users[u]["class"] = label
    choices = {}
    for label in ACTIVE:
        members = [u for u in labels if labels[u] == label]
        if not members:
            continue
        rows = _rank(label, members, users, raw, masses, ranking, day, calendar, observed, issued, audit["lag"])
        refs = [r["day"] for r in rows[:len(original)]]
        choice = choices[label] = {"ranking": rows, "proposed": refs, "eligible": len(members), "substituted": 0}
        if len(refs) != len(original) or set(refs) == set(original):
            continue
        result = forecast(refs)
        for u in members:
            if set(refs) <= raw[u].keys() and u in result["predictions"] and u not in result["sample_fallbacks"]:
                curve = result["predictions"][u]
                if marginal._curve(curve) != marginal._curve(initial[u]):
                    adjusted[u] = curve
                # Count direct substitutions even if the new dates yield identical values.
                choice["substituted"] += 1
        if choice["substituted"]:
            excluded.update(refs)
    pool = {}
    if initial != adjusted:
        for row in ranking:
            d = row["day"]
            if d not in excluded:
                pool[str(d)] = {u: history[u][d]["amounts"] for u in raw if d in raw[u]}
                if len(pool) == marginal.SCENARIOS:
                    break
    guarded, guard = _guard(initial, adjusted, labels, pool)
    trial["classification"].update(counts=dict(Counter(labels.values())), choices=choices, guard=guard)
    variants = dict(zip(VARIANTS, (adjusted, guarded), strict=True))
    if offset_check or amplitude:
        extra, trial["offset_check"] = similar_offsets.proposals(initial, guarded, labels, pool, guard,
                                                               amplitude=amplitude)
        variants.update(extra)
    for method, predictions in variants.items():
        changed = Counter(labels[u] for u in labels if predictions[u] != initial[u])
        trial["variants"][method] = {"status": "changed" if changed else "unchanged",
                                     "anchor": original, "predictions": predictions,
                                     "changes": {k: {"dates": choices[k]["proposed"], "users": n}
                                                 for k, n in changed.items()}}
