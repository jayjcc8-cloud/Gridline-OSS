"""Predict a book, with no access to the scoring set. Ratio equals one on protected rows."""

from __future__ import annotations

from collections import deque
from datetime import date

import numpy as np
from data import DAY, dates, digest
from features import Features
from frames import freeze_for
from response import covariates, tree_inputs
from scipy.linalg import cho_factor, cho_solve

CORE = ("paired", "tree", "state", "kernel")
DAILY = (*CORE, "groups", "calendar", "bias_weather", "ensemble")
# A diagnostic per model with no anchor blend, in addition to bounded, half-adjusted predictions.
METHODS = (
    "base",
    "lagged",
    "lagged_shape",
    *DAILY,
    "shape",
    "joint",
    "bias_shape",
    "bias_joint",
    "state_shape",
    "kernel_shape",
    "lagged_joint",
    *("raw_" + m for m in CORE),
)
MAX_LEVEL = 0.06


def robust_pool(values, weight):
    assert len(values) and np.all(weight > 0)
    w = weight.copy()
    for _ in range(3):
        mean = np.average(values, axis=0, weights=w)
        deviation = np.mean(np.abs(values - mean), axis=1)
        w = weight * np.minimum(1, 0.07 * mean.mean() / np.maximum(deviation, 1e-10))
    return mean


class History:
    """Only dated base forecasts and weather forecasts are retained. Actuals come from the current Frame."""

    def __init__(self):
        self.previous = deque(maxlen=30)

    def terms(self, fr):
        errors = []
        wx = []
        used = []
        weather = []
        for d, ids, old, fc in self.previous:
            assert d < fr.day
            if d > fr.end or fr.end - d > 20 * DAY:
                continue
            j = (d - fr.day).days + 56
            assert 0 <= j < len(fr.x)
            wx.append(fr.met[j] - fc)
            weather.append(str(d))
            _common, i, k = np.intersect1d(ids, fr.ids, assume_unique=True, return_indices=True)
            good = np.isfinite(fr.x[j, k]).all(1)
            if good.sum() < 0.8 * len(fr.ids):
                continue
            a = fr.x[j, k[good]].sum(0)
            p = old[i[good]].sum(0)
            if p.min() <= 0 or a.min() <= 0:
                continue
            errors.append((a - p) / p.mean())
            used.append(str(d))
        assert all(x <= str(fr.end) for x in weather + used)
        if len(errors) >= 3:
            age = np.array([(fr.end - date.fromisoformat(d)).days for d in used])
            e = np.array(errors).clip(-0.15, 0.15)
            delta = np.average(e, weights=2 ** (-age / 7), axis=0)
            ratio = np.clip(0.5 * delta.mean(), -0.035, 0.035)
            shape = 0.5 * (delta - delta.mean())
        else:
            ratio = 0.0
            shape = np.zeros(24)
        forecast = fr.fc.copy()
        if len(wx) >= 4:
            # Shrink vintage errors to zero. Rain is a fraction, not a continuous amount.
            mean = np.mean(wx, axis=0)
            bounds = np.array([2.0, 10.0, 100.0, 0.0])
            forecast += np.clip(0.5 * mean, -bounds, bounds)
            forecast[:, :, 1] = np.clip(forecast[:, :, 1], 0, 100)
            forecast[:, :, 2] = np.maximum(0.0, forecast[:, :, 2])
        return (
            ratio,
            shape,
            forecast,
            {
                "errors": used,
                "weather": weather,
                "drift": float(ratio),
                "forecast_temp_shift": float((forecast[-1, :, 0] - fr.fc[-1, :, 0]).mean()),
            },
        )

    def advance(self, fr):
        self.previous.append((fr.day, fr.ids, fr.base, fr.fc[-1]))


class Window:
    def __init__(self, fr, fc, fit):
        # Drop oldest observation because its previous-day weather is not in the frame.
        self.fr = fr
        self.fit = fit
        self.past = fr.x[1:]
        ds = dates(fr.day - 55 * DAY, fr.end) + [fr.day]
        self.tt, self.wd, self.x, self.c = covariates(
            ds, fr.t, np.vstack([fr.met[1:], fc[-1:]]), np.vstack([fr.met[:-1], fc[:1]])
        )
        self.age = np.array([(fr.day - d).days for d in ds[:-1]])
        assert len(self.age) == len(self.past)
        self.valid = np.isfinite(self.past[:, :, 0])
        assert np.array_equal(np.isfinite(self.past).all(-1), self.valid)
        self.reg = self.tt[:-1] < 4
        self.same = self.tt[:-1] == self.tt[-1]
        self.dow = self.wd[:-1] == self.wd[-1]
        self.anchor_weight = 2.0 ** (-self.age / 17) * (1 + 1.5 * self.dow)

    def panel(self, m):
        """Match users on both sides of each change. Unobserved components stay at the forecast."""
        ref = self.fr.base[m]
        raw = ref.sum(0)
        v = self.valid[:, m]
        anchor = v @ ref
        volume = anchor.sum(1)
        observed = np.nansum(self.past[:, m], axis=1)
        good = self.reg & (volume >= 0.80 * raw.sum()) & (v.sum(1) >= 0.75 * m.sum()) & (observed.sum(1) > 0)
        return good, observed, raw - anchor, raw

    def pair(self, m, *, all_models=True):
        good, y, omitted, raw = self.panel(m)
        eligible = np.where(good & self.same & (self.age <= 35))[0]
        if not len(eligible):
            eligible = np.where(good & self.same)[0]
        if not len(eligible):
            return {k: raw for k in ("paired", "tree", "calendar", "state")}
        delta = self.x[-1] - self.x[:-1]

        def change(adjustment):
            return y + y.mean(1, keepdims=True) * np.clip(adjustment, -0.45, 0.45) + omitted

        def blend(v):
            return robust_pool(v[eligible], self.anchor_weight[eligible])

        adjusted = change(delta @ self.fit.coeff)
        res = {"paired": blend(adjusted)}
        if not all_models:
            return res
        half = self.fit.tree.predict(tree_inputs(self.x, np.repeat(len(self.age), len(eligible)), eligible))
        offsets = np.zeros_like(y)
        offsets[eligible] = half
        res.update(
            tree=blend(change(offsets)), calendar=blend(change(delta[:, : self.c] @ self.fit.no_weather))
        )
        # State filter. Weather- and day-type-adjusted curves act as noisy observations of the target.
        selected = np.where(good & (self.age <= 35))[0]
        if not len(selected):
            selected = eligible
        state = res["paired"].copy()
        variance = 0.05**2
        last = self.age[selected[0]]
        for j in selected:
            variance += 0.014**2 * (last - self.age[j])
            last = self.age[j]
            err = adjusted[j] - state
            diff = abs(err.mean()) / max(state.mean(), 1e-8)
            noise = (0.038 if self.same[j] else 0.06) ** 2 * max(1.0, diff / 0.08)
            gain = variance / (variance + noise)
            state += gain * err
            variance *= 1 - gain
        res["state"] = state
        return res

    def kernel(self, m):
        good, y, omitted, raw = self.panel(m)
        if good.sum() < 10 or not (good & self.same).any():
            return raw
        idx = np.flatnonzero(good)
        v = y[idx] + omitted[idx]
        # Gaussian-process form. Fixed covariance budgets in relative level units, no parameter search.
        j = np.r_[idx, len(self.age)]
        w = self.x[j, self.c :]
        cal = self.x[j, : self.c]
        diff = w[:, None, :] - w[None, :, :]
        met = np.einsum("ijk,ijk->ij", diff, diff)
        a = np.r_[self.age[idx], 0]
        time = np.abs(a[:, None] - a[None, :])
        K = 1.0 + 0.075**2 * (cal @ cal.T) + 0.040**2 * (w @ w.T)
        K += 0.072**2 * np.exp(-met / 4.0) + 0.050**2 * np.exp(-time / 13)
        K += 0.025**2 * ((time % 7) == 0) * np.exp(-time / 21)
        noise = np.full(len(idx), 0.038**2)
        scale = np.maximum(np.median(v.mean(1)), 1e-8)
        for _ in range(2):
            f = cho_factor(K[:-1, :-1] + np.diag(noise))
            sol = cho_solve(f, v)
            resid = np.abs(v - K[:-1, :-1] @ sol).mean(1) / scale
            noise = 0.038**2 * np.maximum(1, resid / 0.08)
        return K[-1, :-1] @ sol

    def by_group(self, m):
        y = self.past[-28:, m, :]
        valid = np.isfinite(y[:, :, 0])
        den = np.maximum(valid.sum(0), 1)
        mu = np.nansum(y.sum(2), 0) / den
        spread = np.sqrt(np.nansum((y.sum(2) - mu) ** 2, 0) / den)
        cv = spread / np.maximum(mu, 1e-8)
        noon = np.nansum(y[:, :, 11:15], (0, 2)) / np.maximum(den * mu, 1e-8)
        group = np.where(cv > 0.35, 2, np.where(noon < 0.14, 1, 0))
        combined = np.zeros(24)
        for k in np.unique(group):
            mask = m.copy()
            mask[m] = group == k
            combined += np.maximum(0, self.kernel(mask))
        return combined


def predict(fr, fit, history):
    assert fit.stop == freeze_for(fr.day) <= fr.end
    m = Features(fr).active
    assert m.any() and not np.any(fr.lock & m)
    raw = fr.base[m].sum(0)
    assert raw.min() > 0
    ratio, shape, calibrated, audit = history.terms(fr)
    h = Window(fr, fr.fc, fit)
    models = h.pair(m)
    models.update(kernel=h.kernel(m), groups=h.by_group(m))
    models["bias_weather"] = Window(fr, calibrated, fit).pair(m, all_models=False)["paired"]
    models["ensemble"] = sum(models[k] for k in CORE) / len(CORE)
    factors = {"base": np.ones(24)}
    caps = []

    def factor(k, level, profile):
        # First set the daily volume, then select a unit-sum profile.
        if abs(level - 1) > MAX_LEVEL:
            caps.append(k)
        v = np.clip(level, 1 - MAX_LEVEL, 1 + MAX_LEVEL)
        guarded = np.clip(profile, 0.45 * raw, 1.55 * raw)
        factors[k] = v * raw.sum() / guarded.sum() * guarded / raw

    factor("lagged", 1 + ratio, raw)
    factor("lagged_shape", 1, raw + shape * raw.mean())
    factor("lagged_joint", 1 + ratio, raw + shape * raw.mean())
    for k in DAILY:
        t = (models[k] + raw) * 0.5
        factor(k, t.sum() / raw.sum(), raw)
        if k in CORE:
            factor("raw_" + k, models[k].sum() / raw.sum(), raw)
        if k == "ensemble":
            factor("shape", 1.0, t)
            factor("joint", t.sum() / raw.sum(), t)
        elif k == "bias_weather":
            factor("bias_shape", 1.0, t)
            factor("bias_joint", t.sum() / raw.sum(), t)
        elif k in ("state", "kernel"):
            factor(k + "_shape", 1.0, t)
    assert set(factors) == set(METHODS)
    multipliers = np.stack([factors[k] for k in METHODS])
    assert np.isfinite(multipliers).all() and (multipliers > 0).all()
    for k, v in factors.items():
        if k in DAILY or k.startswith("raw_") or k in ("base", "lagged"):
            assert np.ptp(v) < 1e-12
        if k.endswith("shape"):
            assert abs(raw @ v - raw.sum()) < 1e-8
        assert abs(raw @ v / raw.sum() - 1) <= MAX_LEVEL + 1e-9
    assert np.array_equal(multipliers[0], np.ones(24))
    history.advance(fr)
    return (
        m,
        multipliers,
        dict(
            **audit,
            caps=caps,
            protected=int((~m).sum()),
            active=int(m.sum()),
            mask=digest(m=m),
            pred=digest(ratios=multipliers),
            full_mwh=float(fr.base.sum()),
            exposure=float(fr.base[m].sum()),
        ),
    )
