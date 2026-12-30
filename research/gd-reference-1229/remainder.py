"""When a segment loses references, test replenishing only the removed mass."""

import archive
import collective
import expiry
import frames
import labs
import layers
import numpy as np
from weights_view import evidence

import recovery

VARIANTS = ("primary", "one", "few", "every", "clip", "median", "earlier")
METHODS = ("joint", "no_clean", *VARIANTS)


def amounts(v, mask, count):
    good, usual, _inside = mask
    drop = expiry.recovered(*mask, count)
    w = v.weights
    lost = (w * drop[:, :, None]).sum(1)
    retained = w * (~drop)[:, :, None]
    remaining = retained.sum(1)
    active = lost > 1e-10
    small = (retained > 0).sum(1)
    affected = active.any(1)
    old = (w * v.volume).sum(1)
    rest = (retained * v.volume).sum(1)
    revised = np.divide(rest, remaining, out=old.copy(), where=remaining > 1e-10)
    revised[~active] = old[~active]
    low, middle, high = (old.copy() for _ in range(3))
    if affected.any():
        last = good & (good.cumsum(1) <= count)
        assert (last[affected].sum(1) == count).all() and (
            last[affected] <= usual[affected]
        ).all()
        x = v.volume[affected][last[affected]].reshape(-1, count, old.shape[1])
        low[affected] = x.min(1)
        middle[affected] = np.median(x, 1)
        high[affected] = x.max(1)
        assert not np.any(drop & last)
    one = active & (small == 1)
    filled = rest + lost * middle
    assert np.allclose((lost + remaining)[w.any(1)], 1, rtol=0, atol=1e-9)
    choices = [
        revised,
        np.where(one, filled, revised),
        np.where(active & (small <= 1), filled, revised),
        np.where(active, filled, revised),
        np.where(one, revised.clip(low, high), revised),
        np.where(one, middle, revised),
    ]
    values = np.stack(choices) - old
    assert not values[:, ~active].any()
    np.testing.assert_allclose(
        values[0].sum(1), v.recalc(drop, old)[0], rtol=0, atol=1e-10
    )
    return values, one, active & (small == 0)


def alternatives(v, m):
    mask = expiry.recovery_mask(v, m)
    data, one, empty = amounts(v, mask, 3)
    fast, early, _ = amounts(v, mask, 2)
    extra = early & ~one & ~empty
    earlier = np.where(extra, fast[1], data[1])
    all_data = np.concatenate((data, earlier[None, :, :]), axis=0).sum(2)
    assert len(all_data) == len(VARIANTS)
    moves = np.where(abs(all_data) > 1e-8, 0.5 * all_data, 0)
    return moves, np.stack([one.any(1), empty.any(1), extra.any(1)])


def propose(fr, m, p, scale, alt):
    v = evidence(fr, m, alt)
    old = collective.issued("recovery", fr, m, p, alt)
    c = collective.issued("collective", fr, m, p, alt)
    e = collective.issued("expiry", fr, m, p, alt)
    step, clean, point, *_ = layers.parts(fr, m, p, c, e, refresh=False)
    data, flags = alternatives(v, m)
    np.testing.assert_allclose(data[0], point, atol=1e-10, rtol=0)
    data[:, abs(step) > 1e-8] = 0
    flags[:, abs(step) > 1e-8] = False
    np.testing.assert_allclose(data[0], clean, atol=1e-10, rtol=0)
    assert not flags[:, ~m].any() and not data[:, ~m].any()
    shifts = recovery.combine(m, p, scale, c, step, data)
    np.testing.assert_allclose(
        shifts[:3],
        old["shifts"][[0, 1, recovery.METHODS.index("three")]],
        rtol=0,
        atol=1e-7,
    )
    assert not (abs(data[0] - data[1])[~flags[0]] > 1e-8).any()
    return {"shifts": shifts, "moves": data, "flags": flags}


if __name__ == "__main__":
    with archive.workspace():
        bank = frames.load_bank()
        scales = layers.scale_table()
        labs.issue(
            bank,
            "remainder",
            METHODS,
            lambda f, m, p, alt: propose(f, m, p, layers.scale_for(f, scales), alt),
        )
