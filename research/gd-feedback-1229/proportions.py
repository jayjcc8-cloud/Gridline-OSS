"""Fit expected changes in unit-normalized curves on matched user pairs."""

from __future__ import annotations

import numpy as np
from data import DAY, FIRST, dates, digest
from frames import issue
from predict_total import Window, robust_pool
from response import covariates, regress, training_pairs


def hourly(met):
    t, h, solar, rain = met.transpose(2, 0, 1)
    z = np.stack(
        [
            (t - 22) / 5,
            np.maximum(0, t - 23) / 5,
            np.maximum(0, 17 - t) / 5,
            (h - 70) / 25,
            solar / 400,
            rain,
        ],
        axis=-1,
    )
    pad = np.pad(z, ((0, 0), (1, 1), (0, 0)), mode="edge")
    smoothed = (pad[:, :-2] + 2 * z + pad[:, 2:]) / 4
    return np.concatenate([smoothed, z - smoothed], axis=-1)


def unit(v):
    return v / v.mean(-1, keepdims=True)


def paired_profiles(y, stop):
    # The index and eligibility criteria are locked to the preceding matched-pair response model.
    i, j, dy, n = zip(*training_pairs(y, stop), strict=True)
    i, j = np.array(i), np.array(j)
    observed = np.isfinite(y).all(2)
    seen = np.vstack([np.zeros((1, observed.shape[1]), int), observed.cumsum(0)])
    selected = (seen[i - 4] - seen[i - 32] >= 10) & observed[i] & observed[j]
    assert np.array_equal(selected.sum(1), n)
    # Batch slices to avoid materializing all customer-hours for 9,037 training pairs.
    groups = []
    for a in range(0, len(i), 120):
        s = slice(a, a + 120)
        left = np.where(selected[s, :, None], y[j[s]], 0.0).sum(1)
        right = np.where(selected[s, :, None], y[i[s]], 0.0).sum(1)
        np.testing.assert_allclose(
            (right - left) / left.mean(1, keepdims=True),
            np.array(dy[s]),
            rtol=0,
            atol=1e-10,
        )
        groups.append(unit(right) - unit(left))
    diff = np.vstack(groups)
    assert np.max(abs(diff.sum(1))) < 1e-10
    return i, j, diff


class Profile:
    def __init__(self, bank, stop):
        self.stop = stop
        end = (stop - FIRST).days + 1
        raw = bank["loads"][:end]
        met = bank["weather"][:end]
        kinds, _, x, _ = covariates(
            dates(FIRST, stop),
            issue(stop + 2 * DAY, 11),
            met,
            np.vstack([met[:1], met[:-1]]),
        )
        i, j, y = paired_profiles(raw, stop)
        assert (i > j).all() and i.max() < end
        dx = x[i] - x[j]
        z = hourly(met)
        w = (0.5 + 0.5 * (kinds[i] == kinds[j])) / np.bincount(i)[i]
        self.day = regress(dx, y, 3.0, w)
        coefs = []
        for k in range(24):
            design = np.column_stack([dx, z[i, k] - z[j, k]])
            weight = np.r_[np.full(dx.shape[1], 3.0), np.full(z.shape[2], 6.0)]
            coefs.append(regress(design, y[:, k : k + 1], weight, w).ravel())
        self.terms = np.stack(coefs)
        self.record = {
            "stop": str(stop),
            "pairs": len(i),
            "sample": digest(i=i, j=j, y=y),
            "fitted": digest(a=self.day, b=self.terms),
        }

    def infer(self, fr, m):
        assert self.stop <= fr.end
        win = Window(fr, fr.fc, None)
        good, y, omitted, base = win.panel(m)
        use = np.flatnonzero(good & win.same & (win.age <= 35))
        if len(use) == 0:
            return np.ones(24), np.ones(24)
        dx = win.x[-1] - win.x[use]
        z = hourly(np.vstack([fr.met[1:], fr.fc[-1:]]))
        daily = dx @ self.day
        fine = dx @ self.terms[:, : dx.shape[1]].T + np.einsum(
            "thj,hj->th", z[-1] - z[use], self.terms[:, dx.shape[1] :]
        )

        def ratios(correction):
            v = unit(y[use] + omitted[use])
            corrected = unit(
                (
                    v
                    + (correction - correction.mean(1, keepdims=True)).clip(-0.35, 0.35)
                ).clip(0.02)
            )
            expected = robust_pool(corrected, win.anchor_weight[use])
            raw = 0.5 + 0.5 * unit(expected) / unit(base)
            guarded = raw.clip(0.45, 1.55)
            r = guarded * base.sum() / (guarded @ base)
            assert abs(base @ r - base.sum()) < 1e-8 and np.isfinite(r).all()
            return r

        return ratios(fine), ratios(daily)
