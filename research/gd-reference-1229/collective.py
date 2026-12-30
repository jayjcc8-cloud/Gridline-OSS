"""Turn predicted common movements into optional portfolio adjustments, gated on unpriced change."""

from functools import cache

import archive
import balance
import breadth
import frames
import labs
import numpy as np
import population as pp
import signals
from data import digest, save
from inputs_local import read

METHODS = (
    "joint",
    "prior",
    "carry",
    "weather",
    "mixed",
    "forest",
    "count",
    "total",
    "strong",
    "confirm",
    "point_confirm",
    "paired",
    "residual",
    "prior_point",
)


def series(fr):
    return "dec" if fr.day.month == 12 else "sim" + str((fr.day - fr.end).days - 1)


def prior(fr, m, p, fit):
    moves, extra, _ = breadth.propose(fr, m, p, signals.Ledger(), fit)
    delta = moves[breadth.METHODS.index("weekday_breadth")]
    return delta, extra["features"][3]


@cache
def receipts(name, key):
    rows = read(archive.WORK / name / "issued.json")["records"][key]
    index = {r["day"]: r for r in rows}
    assert len(index) == len(rows)
    return index


def issued(name, fr, m, p, alt=False):
    if alt:
        z = frames.load_npz(archive.WORK / name / "alt.npz")
        proof = read(archive.WORK / name / "alt.json")
        assert proof["inputs"] == fr.signature() and proof["baseline"] == digest(
            m=m, p=p
        )
        assert digest(**z) == proof["forecast"]
    else:
        key = series(fr)
        z = frames.load_npz(archive.WORK / name / key / f"{fr.day}.npz")
        r = receipts(name, key)[str(fr.day)]
        assert fr.signature() == r["source"] and digest(m=m, p=p) == r["baseline"]
        assert digest(**z) == r["predictions"]
    np.testing.assert_array_equal(
        z["levels"], signals.apply_level(fr, m, p, z["shifts"])
    )
    return z


def propose(fr, m, p, models, fits, alt=False):
    original, prior_rate = prior(fr, m, p, fits[frames.freeze_for(fr.day)])
    z, scale, embedded, modeled = pp.assess_rows(fr, p, models)
    level = p.sum(1)
    group = m & z.use
    prior_alert = issued("expiry", fr, m, p, alt)
    three = prior_alert["moves"][1] * 0.5
    point = prior_alert["moves"][-1] * 0.5
    rest = group & (abs(three) < 1e-8)
    shifts = dict.fromkeys(METHODS, 0.0)
    shifts["prior"] = original
    shifts["prior_point"] = point.sum() + original
    z2 = modeled[pp.FAMILY.index("mixed")]
    gap = np.zeros(4)
    rest_diff = 0.0
    if group.sum() >= pp.MIN_COHORT:
        baseline = pp.vector(level, z.a, group)
        volume = z.a[group].sum()
        for idx, k in enumerate(pp.FAMILY):
            shifts[k] = 0.5 * volume * (modeled[idx, 1] - baseline[1])
        gap = z2 - baseline
        shifts["count"] = 0.5 * volume * scale * gap[0]
        shifts["total"] = 0.5 * volume * gap[2]
        shifts["strong"] = (
            shifts["mixed"] if abs(z2[0]) >= pp.WIDTH and gap[0] * gap[1] > 0 else 0.0
        )
        shifts["residual"] = (
            shifts["mixed"] if abs(gap[0]) >= pp.WIDTH and gap[0] * gap[1] > 0 else 0.0
        )
        if rest.sum() >= pp.MIN_COHORT:
            rest_diff = z2[0] - pp.vector(level, z.a, rest)[0]
        confirmed = three.sum() if rest_diff * three.sum() > 0 else 0.0
        shifts["confirm"] = confirmed
        shifts["point_confirm"] = point.sum() if gap[0] * point.sum() > 0 else 0.0
        shifts["paired"] = confirmed + point[prior_alert["streak"][1] == 0].sum()
    return {
        "anchor": z.a,
        "eligible": z.use,
        "small": z.small,
        "embedded": embedded,
        "modeled": modeled,
        "missing": ~np.isfinite(z.a),
        "diff": gap,
        "rest": np.array(rest_diff),
        "previous": np.array(prior_rate),
        "design": z.design,
        "shifts": np.array(list(shifts.values())),
    }


def issue(bank):
    receipts.cache_clear()
    models = pp.prepare(bank)
    fits = balance.train(bank)
    labs.issue(
        bank,
        "collective",
        METHODS,
        lambda fr, m, p, alt: propose(fr, m, p, models, fits, alt),
    )
    records = {f"{s}-{lag}": f.record for (s, lag), f in models.items()}
    save(archive.WORK / "collective" / "fit.json", records)


if __name__ == "__main__":
    with archive.workspace():
        issue(frames.load_bank())
