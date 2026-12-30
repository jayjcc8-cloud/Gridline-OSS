"""Pre-screen every ordinary type as of today, and compare seven-day expiry policies."""

from dataclasses import replace

import archive
import collective
import expiry
import frames
import labs
import layers
import numpy as np
import signals
from data import DAY
from response import CATEGORIES
from weights_view import evidence

import recovery

METHODS = ("joint", "no_clean", "primary", "remember", "applied")


def indexes(mask):
    i, j = np.where(mask)
    return np.stack([i, j], axis=0).astype(np.int32)


def entries(ids, dates, types, where):
    i, j = where
    return set(zip(ids[i].tolist(), dates[j].tolist(), types[j].tolist(), strict=True))


def flagged(v, candidate):
    mask = np.zeros_like(v.use)
    usual = np.zeros_like(mask)
    for k in CATEGORIES:
        having, norm, inner = expiry.recovery_mask(replace(v, target=k), candidate)
        eligible = expiry.recovered(having, norm, inner)
        assert not (eligible & mask).any()
        mask |= eligible
        usual |= norm
    return mask, usual


def earlier(history, fr):
    prior = [row for d, row in history.items() if 0 < (fr.day - d).days <= 7]
    assert all(r[0] < fr.t for r in prior)
    return tuple(set().union(*(row[j] for row in prior)) for j in (1, 2))


def schedule(fr, m, p, alt, scale, history):
    v = evidence(fr, m, alt)
    dates = np.array(v.dates)
    tagged, usual = flagged(v, ~fr.lock)
    selected = (v.weights > 0).any(2)
    same = m[:, None] & (v.kind == v.target) & v.use & v.regular & (v.values >= 0)
    present = same & tagged
    target = expiry.recovered(*expiry.recovery_mask(v, m))
    assert np.array_equal(present, target) and not (tagged & usual).any()
    c = collective.issued("collective", fr, m, p, alt)
    e = collective.issued("expiry", fr, m, p, alt)
    r = collective.issued("recovery", fr, m, p, alt)
    step, clean, _, *_ = layers.parts(fr, m, p, c, e, refresh=False)
    actual = selected & present & (abs(clean) > 1e-8)[:, None]
    a = indexes(actual)
    assert np.array_equal(a, np.stack((r["idx"], r["lag"])))
    old, used = earlier(history, fr)
    assert used <= old
    active = same & selected & (abs(step) < 1e-8)[:, None]
    keys = indexes(active)
    pairs = [(str(fr.ids[i]), v.dates[j], str(v.kind[j])) for i, j in keys.T]
    deltas = [clean]
    touched = []
    for pool in (old, used):
        past = np.zeros_like(selected)
        past[tuple(keys)] = [pair in pool for pair in pairs]
        touched.append(past)
        delta, _ = v.recalc(present | past, (v.weights * v.volume).sum(1))
        deltas.append(
            np.where((abs(step) < 1e-8) & (abs(delta) > 1e-8), delta * 0.5, 0.0)
        )
    shifts = recovery.combine(m, p, scale, c, step, np.stack(deltas))
    np.testing.assert_allclose(
        shifts[:3],
        r["shifts"][[0, 1, recovery.METHODS.index("three")]],
        atol=1e-7,
        rtol=0,
    )
    if not alt and not signals.is_last(fr.day):
        assert all(d < fr.day for d in history)
        history[fr.day] = (
            fr.t,
            entries(fr.ids, dates, v.kind, indexes(tagged)),
            entries(fr.ids, dates, v.kind, a),
        )
        # The alternative for Dec 23 is built after Dec 25. Preserve its seven previous days too.
        for d in list(history):
            if fr.day - d > 9 * DAY:
                del history[d]
    flags = np.stack([tagged, selected, actual])
    counts = np.array(
        [[s.sum(), (s & ~present).sum(), (s & usual).sum()] for s in touched], dtype=int
    )
    return {
        "shifts": shifts,
        "flags": np.packbits(flags, axis=2),
        "counts": counts,
        "kind": v.kind.copy(),
        "third": a[1] - r["recovery"],
        "actual": a,
        "changed": (abs(np.stack(deltas[1:]) - clean) > 1e-8).sum(1),
    }


if __name__ == "__main__":
    with archive.workspace():
        scales = layers.scale_table()
        timelines = {}

        def policy(fr, m, p, alt):
            s = timelines.setdefault(collective.series(fr), {})
            return schedule(fr, m, p, alt, layers.scale_for(fr, scales), s)

        labs.issue(frames.load_bank(), "watchlist", METHODS, policy)
