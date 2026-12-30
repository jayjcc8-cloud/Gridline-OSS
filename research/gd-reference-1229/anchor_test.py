"""Cross-week and common-anchor signals from prior operating days, before scoring."""

from collections import defaultdict
from dataclasses import replace

import archive
import collective
import frames
import labs
import layers
import numpy as np
import population as pp
from data import DAY, digest, save
from inputs_local import read

TYPES = ("own", "target")
PREDICTORS = {"paired": (0, 1), "own": (0,), "target": (1,), "raw": (2, 3)}
TESTS = ("hour", *PREDICTORS, "carry")
METHODS = ("joint", "primary", *TESTS)


def contrasts(z):
    """All dates, including those in the target's reference, are <= the load cutoff."""
    t, wd, c = z.calendar
    met = z.climate
    assert z.day - z.gap * DAY == z.dates[0]
    out = [[], []]
    for i in range(7):
        j = i + 1
        if not z.good[:, i].any():
            continue
        for k, off in enumerate((i, -z.gap)):
            if off not in z.comparisons or (k == 1 and wd[j] == wd[0]):
                continue
            a, ix = z.comparisons[off]
            assert (ix > 0).all() and j not in ix
            if k == 0:
                assert (ix > j).all() and (wd[ix] == wd[j]).all()
            else:
                assert (wd[ix] == wd[0]).all() and np.array_equal(
                    a, z.a, equal_nan=True
                )
            good = z.good[:, i] & np.isfinite(a)
            if k == 1:
                good &= z.use
            if good.sum() < pp.MIN_COHORT:
                continue
            v = pp.votes(z.values[good, i], a[good]).mean()
            dw = met[j] - np.median(met[ix], axis=0)
            x = np.r_[
                dw,
                c[j],
                c[j] - np.median(c[ix], axis=0),
                dw[[1, 2, 7, 8]] * (t[j] >= 2),
            ]
            out[k].append(np.r_[v, x])
    assert len(out[0]) == len(z.history)
    if out[0]:
        np.testing.assert_allclose(
            np.array(out[0])[:, 0], np.array(z.history)[:, 0], rtol=0, atol=1e-12
        )
    return tuple(np.array(x) for x in out)


class Normal:
    """One unit of training weight per issue. Estimate expected historical vote balance."""

    def __init__(self, groups):
        valid = [g for g in groups if len(g) >= 3]
        assert len(valid) > 50
        a = np.concatenate(valid)
        w = np.concatenate([np.full(len(g), 1 / len(g)) for g in valid])
        assert abs(w.sum() - len(valid)) < 1e-8
        x = a[:, 1:]
        self.mu = np.average(x, 0, weights=w)
        self.sd = np.sqrt(np.average((x - self.mu) ** 2, 0, weights=w)).clip(0.025)
        z = self.scale(x)
        self.base = float(np.average(a[:, 0], weights=w))
        self.coef = np.linalg.solve(
            (z.T * w) @ z + np.eye(z.shape[1]) * 24, (z.T * w) @ (a[:, 0] - self.base)
        )

    def scale(self, x):
        return ((x - self.mu) / self.sd).clip(-4, 4)

    def signals(self, group):
        if len(group) < 3:
            return np.zeros(2)
        expected = (self.base + self.scale(group[:, 1:]) @ self.coef).clip(-1, 1)
        return np.array([(group[:, 0] - expected).mean(), group[:, 0].mean()])


class NetShift:
    def __init__(self, fit, rows):
        dates, design, groups, y = zip(*rows, strict=True)
        design = np.stack(design)
        y = np.stack(y)
        assert fit.last == max(dates) <= fit.stop
        assert (
            digest(x=design, y=y, d=np.asarray(dates, dtype=str))
            == fit.record["training"]
        )
        b, wx = fit.linear["weather"]
        scale = ((design - fit.mean) / fit.std).clip(-4, 4)
        delta = y[:, 0] - (b[0] + scale[:, : len(wx)] @ wx[:, 0]).clip(-1, 1)
        self.normal = [Normal([r[j] for r in groups]) for j in range(2)]
        x = np.stack([self.features(g) for g in groups])
        coefficients = {}
        for tag, sel in PREDICTORS.items():
            u = x[:, sel]
            sd = u.std(0).clip(0.025)
            # The zero vector represents no evidence. Do not add a fitted offset.
            v = u / sd
            coefficients[tag] = (
                np.linalg.solve(v.T @ v + np.eye(len(sel)) * 24, v.T @ delta) / sd
            )
        self.coefficients = coefficients
        self.proof = dict(
            fit.record,
            features=digest(x=x, y=delta),
            weights={k: v.tolist() for k, v in coefficients.items()},
        )
        self.stop = fit.stop

    def features(self, groups):
        return np.stack(
            [a.signals(g) for a, g in zip(self.normal, groups, strict=True)]
        ).T.ravel()

    def predict(self, groups, wx):
        x = self.features(groups)
        changes = [
            x[list(sel)] @ self.coefficients[tag] for tag, sel in PREDICTORS.items()
        ]
        carry = x[2] if len(groups[0]) >= 3 else wx
        vals = np.r_[wx, wx + np.asarray(changes), carry].clip(-1, 1)
        return x, vals


def estimate(bank):
    rows = defaultdict(list)

    def collect(stop, lag, z, y):
        assert z.day <= stop and z.gap == lag
        rows[stop, lag].append((z.day, z.design, contrasts(z), y))

    fits = pp.prepare(bank, collect)
    assert {f"{s}-{lag}": f.record for (s, lag), f in fits.items()} == read(
        archive.WORK / "collective" / "fit.json"
    )
    models = {k: NetShift(f, rows[k]) for k, f in fits.items()}
    save(
        archive.WORK / "anchor/fit.json",
        {f"{s}-{lag}": f.proof for (s, lag), f in models.items()},
    )
    return models


def propose(fr, m, p, models, alt):
    t = collective.issued("temperature", fr, m, p, alt)
    base = collective.issued("layers", fr, m, p, alt)
    data = collective.issued("collective", fr, m, p, alt)
    z = pp.Population(fr)
    np.testing.assert_array_equal(z.use, data["eligible"])
    np.testing.assert_array_equal(z.a, data["anchor"])
    group = contrasts(z)
    fit = models[frames.freeze_for(fr.day), z.gap]
    assert fit.stop <= fr.end < fr.t.date()
    # Historical features must be invariant to target forecast covariates.
    if fr.day.month == 12 or fr.day.day == 1:
        test = contrasts(pp.Population(replace(fr, fc=fr.fc + 5)))
        for a, b in zip(group, test, strict=True):
            np.testing.assert_array_equal(a, b)
    parts = dict(zip(layers.PARTS, base["parts"], strict=True))
    multiplier = 0.25 * parts["rate"] * parts["rest_size"]
    wx = t["weather"][1]
    x, values = fit.predict(group, wx)
    if z.use.sum() < pp.MIN_COHORT:
        assert multiplier == 0 and wx == 0
        values[:] = 0
    shifts = np.r_[t["shifts"][:2], t["shifts"][2] + multiplier * (values - wx)]
    np.testing.assert_allclose(shifts[:3], t["shifts"][:3], rtol=0, atol=1e-10)
    assert np.isfinite(shifts).all() and len(values) == len(TESTS)
    return {
        "shifts": shifts,
        "net": values,
        "signals": x,
        "count": np.array(list(map(len, group))),
    }


def issue():
    with archive.workspace():
        bank = frames.load_bank()
        models = estimate(bank)
        labs.issue(
            bank,
            "anchor",
            METHODS,
            lambda fr, m, p, alt: propose(fr, m, p, models, alt),
        )


if __name__ == "__main__":
    issue()
