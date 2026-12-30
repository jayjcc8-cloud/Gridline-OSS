"""Use earlier signed residuals in disjoint groups to test for outdated load levels."""

from collections import defaultdict

import archive
import collective
import cool
import frames
import labs
import layers
import numpy as np
import origins
import population as pp
from data import digest
from levels import percentile

BASE = ("primary", "hour", "hour_blend")
TESTS = ("repeat", "fixed", "half", "center", "pending", "small", "deduct", "all")
METHODS = ("joint", *BASE, *TESTS, "primary_repeat", "blend_repeat")


def corrections(prev, mark, eligible, small, anchor, daily):
    n = len(daily)
    sign = np.select([mark == 0, mark == 1], [1.0, -1.0], default=0.0)
    known = mark != 3
    assert np.array_equal(np.isfinite(prev).sum(0) >= 4, known)
    a = np.where(eligible, anchor, 0.0)
    assert np.isfinite(a).all()
    if len(prev) < 4:
        return np.zeros((len(TESTS), n))
    center = percentile(prev, 50)
    dev = prev - center[:, None]
    rate = np.nan_to_num(percentile(prev.T, 50)).clip(-0.25, 0.25)
    remove = np.nan_to_num(percentile(dev.T, 50)).clip(-0.25, 0.25)
    signed = sign * np.maximum(sign * rate, 0.0)
    assert not np.any((signed * sign < 0) | (abs(signed) > 0.25))
    raw = a * signed
    left = sign * np.maximum(sign * raw - np.maximum((daily - a) * sign, 0.0), 0.0)
    q = np.stack(
        [
            raw,
            0.05 * a * sign,
            2 * raw,
            a * sign * np.maximum(sign * remove, 0.0),
            raw * (pp.votes(daily, a) * sign <= 0),
            raw * small,
            left,
            a * rate * known,
        ]
    )
    changes = q * 0.25
    assert change_valid(changes, known & eligible)
    return changes


def change_valid(changes, mask):
    return bool(np.isfinite(changes).all() and not changes[:, ~mask].any())


def propose(fr, m, p, alt, past):
    group = collective.issued("layers", fr, m, p, alt)
    base = collective.issued("cool", fr, m, p, alt)
    z = collective.issued("collective", fr, m, p, alt)
    ref = collective.issued("expiry", fr, m, p, alt)
    s = dict(zip(layers.PARTS, group["parts"], strict=True))
    a, b, *_ = layers.parts(fr, m, p, z, ref, alt, refresh=False)
    mask = m & z["eligible"] & (abs(a) < 1e-8) & (abs(b) < 1e-8)
    assert mask.sum() == s["residual"]
    marks, used, delta = origins.evidence(past, fr)
    sig = digest(v=marks, d=np.array(used, dtype=str), source=fr.signature())
    adjustments = corrections(delta, marks, mask, z["small"], z["anchor"], p.sum(1))
    levels = adjustments.sum(1)
    old = base["shifts"][[cool.METHODS.index(k) for k in BASE]]
    shifts = np.r_[0.0, old, old[1] + levels, old[[0, 2]] + levels[0]]
    u = z["eligible"]
    adjusted = np.zeros(len(TESTS) + 1)
    if u.sum() >= pp.MIN_COHORT:
        anchor = z["anchor"][u]
        assumed = p[u].sum(1) + np.vstack([np.zeros(u.sum()), adjustments[:, u]])
        adjusted = pp.votes(np.maximum(assumed, 0.0), anchor).mean(1)
        assert abs(adjusted[0] - z["embedded"][0, 0]) < 1e-9
    wx = base["net"][cool.METHODS.index("hour") - 1]
    sums = np.array([adjustments[0, marks == i].sum() for i in range(2)])
    assert abs(sums.sum() - levels[0]) < 1e-8 and sums[0] >= 0 and sums[1] <= 0
    if not alt:
        assert not past or past[-1].day < fr.day
        origins.remember(past, fr, p, z)
    return {
        "shifts": shifts,
        "calls": (adjusted + wx) / 2,
        "proof": np.array(sig),
        "last": np.array(used[-1] if used else ""),
        "n": np.array(len(used)),
        "evidence": np.array(digest(values=delta)),
        "parts": sums,
        "moves": adjustments[0],
    }


def run():
    with archive.workspace():
        bank = frames.load_bank()
        seen = defaultdict(list)
        labs.issue(
            bank,
            "recurring",
            METHODS,
            lambda fr, m, p, alt: propose(fr, m, p, alt, seen[collective.series(fr)]),
        )


if __name__ == "__main__":
    run()
