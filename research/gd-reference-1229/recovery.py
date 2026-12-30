"""How quickly may we quarantine an anomalous reference once normal conditions return?"""

import archive
import collective
import expiry
import frames
import labs
import layers
import numpy as np
import population as pp
from weights_view import evidence

NAMES = (
    "one",
    "two",
    "three",
    "five",
    "backup",
    "single",
    "two_left",
    "normalized",
    "persist",
    "first_pass",
)
METHODS = ("joint", "no_clean", *NAMES)


def sustained(having, normal, interior):
    n, t = having.shape
    run = np.zeros(n, int)
    ever = np.zeros(n, bool)
    approved = np.zeros_like(having)
    for i in range(t):
        approved[:, i] = ever
        run = np.where(having[:, i], np.where(normal[:, i], run + 1, 0), run)
        ever |= run >= 3
    return interior & approved


def neighbor(having, normal):
    n, t = having.shape
    good = np.zeros(n, bool)
    x = np.zeros_like(having)
    for i in range(t):
        x[:, i] = good
        good = np.where(having[:, i], normal[:, i], good)
    return x


def variants(v, m):
    good, usual, inside = expiry.recovery_mask(v, m)
    rules = {
        k: expiry.recovered(good, usual, inside, c)
        for k, c in zip(NAMES[:4], (1, 2, 3, 5), strict=True)
    }
    main = rules["three"]
    rules["single"] = (
        main & neighbor(good, usual) & neighbor(good[:, ::-1], usual[:, ::-1])[:, ::-1]
    )
    rules["normalized"] = expiry.recovered(*expiry.recovery_mask(v, m, normalize=True))
    rules["persist"] = sustained(good, usual, inside)
    rules["first_pass"] = expiry.recovered(*expiry.recovery_mask(v, m, tie_margin=0.0))
    old = (v.volume * v.weights).sum(1)
    alt = old.copy()
    touched = main.any(1)
    if touched.any():
        recent = good & (good.cumsum(1) <= 3)
        alt[touched] = np.nanmedian(
            np.where(recent[touched, :, None], v.volume[touched], np.nan), axis=1
        )
    rows = []
    for tag in NAMES:
        drop = rules.get(tag, main)
        if tag == "two_left":
            count = ((v.weights > 0) & ~drop[:, :, None]).sum(1)
            partial = (v.weights * drop[:, :, None]).sum(1) > 1e-10
            drop = drop & ~((count < 2) & partial).any(1)[:, None]
        delta, _ = v.recalc(drop, alt if tag == "backup" else old)
        rows.append(np.where(abs(delta) > 1e-8, delta * 0.5, 0.0))
    data = np.stack(rows)
    assert np.isfinite(data).all() and not data[:, ~m].any()
    # Days are newest first. A recovered reference must be older than the confirming sample.
    chosen = (v.weights > 0).any(2)
    first = main & chosen
    # Current restored run since the most recent abnormal reading. Metrics only.
    in_run = usual & ((good & ~usual).cumsum(1) == 0)
    ordered = in_run.sum(1)[:, None] - in_run.cumsum(1) + 1
    fresh = in_run & (ordered == 3)
    second = in_run & (ordered == 2)
    lag = np.arange(good.shape[1])[None, :]
    later = lag - (fresh * lag).sum(1)[:, None]
    gap = ((second.astype(int) - fresh) * lag).sum(1)
    assert np.all(later[first] > 0) and np.all(gap[first.any(1)] > 0)
    return data, first, later, gap


def combine(m, p, scale, z, step, data):
    """Recompute the remaining cohort for each alternative reference policy."""
    assert not data[:, abs(step) > 1e-8].any()
    group = m & z["eligible"] & (abs(step) < 1e-8)
    wx = z["modeled"][pp.FAMILY.index("weather"), 0]
    a = z["anchor"]
    votes = pp.votes(p.sum(1), a)

    def total(effect):
        use = group & (abs(effect) < 1e-8)
        amount = step.sum() + effect.sum()
        if use.sum() >= pp.MIN_COHORT:
            amount += 0.25 * scale * (wx - votes[use].mean()) * a[use].sum()
        return amount

    return np.r_[0.0, total(np.zeros(len(m))), [total(r) for r in data]]


def propose(fr, m, p, scale, alt=False):
    v = evidence(fr, m, alt)
    e = collective.issued("expiry", fr, m, p, alt)
    z = collective.issued("collective", fr, m, p, alt)
    base = collective.issued("layers", fr, m, p, alt)
    step, clean, point, *_ = layers.parts(fr, m, p, z, e, refresh=False)
    data, first, later, gap = variants(v, m)
    np.testing.assert_allclose(data[2], point, atol=1e-10, rtol=0)
    data[:, abs(step) > 1e-8] = 0
    np.testing.assert_allclose(data[2], clean, atol=1e-10, rtol=0)
    shifts = combine(m, p, scale, z, step, data)
    assert (
        abs(
            shifts[METHODS.index("three")]
            - base["shifts"][layers.METHODS.index("primary")]
        )
        < 1e-7
    )
    assert abs(shifts[1] - base["shifts"][layers.METHODS.index("step_breadth")]) < 1e-7
    i, j = np.where(first & (abs(clean) > 1e-8)[:, None])
    return {
        "shifts": shifts,
        "moves": data,
        "idx": i,
        "lag": j,
        "recovery": later[i, j],
        "extra_days": gap[i],
    }


def issue(bank):
    collective.receipts.cache_clear()
    scales = layers.scale_table()
    labs.issue(
        bank,
        "recovery",
        METHODS,
        lambda f, m, p, alt: propose(f, m, p, layers.scale_for(f, scales), alt),
    )


if __name__ == "__main__":
    with archive.workspace():
        issue(frames.load_bank())
