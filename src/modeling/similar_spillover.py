"""Test the effect of carrying a low-volume day into blocks without a cooling signal."""

from decimal import Decimal, localcontext
from itertools import combinations

from . import similar_marginal
from .load_patterns import MIN_DAYS
from .similar_period import WIDTH

VERSION = "reference_spillover_v1"
VARIANTS = ("keep_alert", "isolate_cold", "half_carry", "linked_carry")
HALF = Decimal(".5")


def _linked(points):
    """Test concordance after deleting each date. Ties supply no direction."""
    wins = pairs = 0
    hits = [0]*len(points)
    counts = [0]*len(points)
    for a, b in combinations(range(len(points)), 2):
        x, y = points[a]
        p, q = points[b]
        product = (x-p)*(y-q)
        if not product:
            continue
        pairs += 1
        wins += product > 0
        for i in (a, b):
            counts[i] += 1
            hits[i] += product > 0
    robust = len(points) >= MIN_DAYS and all(
        pairs > n and 3*(wins-w) >= 2*(pairs-n) for n, w in zip(counts, hits, strict=True))
    return {"pairs": pairs, "concordant": wins, "robust": robust}


def _total(curves):
    return [sum(map(Decimal, col)) for col in zip(*curves.values(), strict=True)]


def assess(end, original, downside, period, options, prior, low, *, include_single=False):
    """Score the switch on forecast accounts only, independent of any delivery labels."""
    active = {b["start"] for b in downside["blocks"] if b["below"] and (downside["cold"] or include_single)}
    audit = {"version": VERSION, "action": "diagnostic_only", "triggered": sorted(active),
             "dates": [], "blocks": []}
    if not active or len(active) == len(downside["blocks"]):
        return audit
    if not prior or prior.keys() != low.keys():
        raise ValueError("未触发时段需要相同的完整预测名单")
    excluded = set(original) | set(downside["low_dates"])
    dates = sorted(ds[0] for ds in options if len(ds) == 1 and ds[0] not in excluded)
    if any(d > end for d in excluded.union(dates)):
        raise ValueError("时段联动不能引用截止日之后的候选")
    audit["dates"] = dates
    alerts = {v["start"] for v in period["blocks"] if v["alert"]}
    before, after = _total(prior), _total(low)

    def cold_energy(row):
        return sum(sum(row[h:h+WIDTH]) for h in active)

    change = cold_energy(after)-cold_energy(before)
    audit["triggered_change_mwh"] = str(change)
    samples = [(cold_energy(options[d,]), options[d,]) for d in dates]
    for block in downside["blocks"]:
        h = block["start"]
        if h in active:
            continue
        span = slice(h, h+WIDTH)
        step = sum(after[span])-sum(before[span])
        link = _linked([(x, sum(row[span])) for x, row in samples])
        carry = h not in alerts and link["robust"] and change < 0 and step < 0
        audit["blocks"].append({"start": h, "protected": h in alerts, "change_mwh": str(step),
                                "carry": carry, **link})
    return audit


def extend(trial, end, options):
    """Keep every triggered hour of stable_trim intact, including its user-level corrections."""
    variants = trial["variants"]
    stable = variants["stable_trim"]
    prior = variants["period_alert"]["predictions"]
    base = stable["predictions"]
    if not prior or base.keys() != prior.keys():
        raise ValueError("未触发时段不可改变原始预测名单")
    with localcontext() as ctx:
        ctx.prec = 90
        info = assess(end, stable["anchor"], trial["downside"], trial["period_risk"], options,
                      prior, variants["cold_anchor"]["predictions"])
        trial["spillover"] = info
        proposals = dict.fromkeys(VARIANTS, base)
        for block in info["blocks"]:
            h = block["start"]
            span = slice(h, h+WIDTH)
            for key, revert in zip(VARIANTS, (block["protected"], True, True, not block["carry"]), strict=True):
                if not revert:
                    continue
                if proposals[key] is base:
                    proposals[key] = {u: list(row) for u, row in base.items()}
                for u, row in proposals[key].items():
                    if key == "half_carry":
                        row[span] = [format((Decimal(a)+Decimal(b))*HALF, "f")
                                     for a, b in zip(prior[u][span], base[u][span], strict=True)]
                    else:
                        row[span] = prior[u][span]
        for key, curves in proposals.items():
            n = len(similar_marginal._changes(base, curves)) if curves is not base else 0
            variants[key] = {"status": "changed" if n else "unchanged", "anchor": stable["anchor"],
                             "changes": {"users_vs_stable": n}, "predictions": curves}
