"""Probabilities for three observable daily load bands. A low band is not a production label."""

from __future__ import annotations

import warnings

import frames
import numpy as np
from data import FIRST, digest
from features import Features
from response import weather
from sklearn.ensemble import HistGradientBoostingClassifier

LOW = 0.35
HIGH = 1.30


def bands(value, unit):
    return (value >= LOW * unit).astype(int) + (value >= HIGH * unit).astype(int)


def avg(x, good):
    return np.where(good, x, 0.0).sum(1) / good.sum(1).clip(min=1)


def percentile(x, p):
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="All-NaN slice encountered")
        if p == 50:
            return np.nanmedian(x, axis=1)
        if p != 75:
            raise ValueError("Only median and upper quartile used")
        count = np.isfinite(x).sum(1)
        assert not np.isinf(x).any()
        position = np.maximum(count - 1, 0) * 0.75
        lo = position.astype(int)
        hi = np.ceil(position).astype(int)
        ordered = np.sort(x, axis=1)
        left, right = ordered[np.arange(len(x)), lo], ordered[np.arange(len(x)), hi]
        return left + (position - lo) * (right - left)


class LevelPanel:
    def __init__(self, frame, info=None):
        f = Features(frame) if info is None else info
        values = f.x[:, :42].sum(-1)
        valid = f.reg[:, :42]
        ref = percentile(np.where(valid, values, np.nan), 75)
        good = f.active & (valid.sum(1) >= 21) & (ref > 0.10)
        self.idx = np.where(good)[0]
        self.unit = ref[good]
        self.f = f
        ok = valid[good]
        same = f.same[good, :42]
        week = f.week[good, :42]
        normalized = (values[good] / self.unit[:, None]).clip(0.0, 3.0)
        # Calendar matching changes the conditional amount. No delivery data is used.
        state = bands(normalized, np.ones_like(normalized))
        w = (1.0 + same + 2.0 * week) * (0.5 ** (np.arange(42) / 21)) * ok
        est = []
        for c, prior in enumerate((0.10, 0.88, 1.55)):
            v = w * (state == c)
            est.append(((v * normalized).sum(1) + 2.0 * prior) / (v.sum(1) + 2.0))
        self.means = self.unit[:, None] * np.column_stack(est)
        self.recent = state[np.arange(len(ok)), ok.argmax(1)]
        self.first = ok.argmax(1)
        self.ok, self.same, self.week = ok, same, week
        self.y = normalized
        self.state = state

    def design(self):
        z, ok, f = self.y, self.ok, self.f
        n = len(z)
        columns = [np.log(self.unit), self.first / 7.0]
        for d in (0, 1, 2, 7 - f.gap, 14 - f.gap, 21 - f.gap, 28 - f.gap):
            columns.extend((np.where(ok[:, d], z[:, d], 0.0), ok[:, d]))
        for use in (
            ok[:, :3],
            ok[:, :7],
            ok[:, :14],
            ok[:, :28],
            ok,
            self.same,
            self.week,
        ):
            width = use.shape[1]
            a = z[:, :width]
            center = avg(a, use)
            columns.extend(
                (
                    center,
                    avg((a - center[:, None]) ** 2, use) ** 0.5,
                    avg(a < LOW, use),
                    avg(a >= HIGH, use),
                    use.mean(1),
                )
            )
        # Measure the sustainability of high or low demand after an equally long delay.
        k = f.gap
        matching = ok[:, :-k] & ok[:, k:] & (self.state[:, k:] == self.recent[:, None])
        columns.extend((matching.sum(1) / 35, avg(z[:, :-k], matching), self.recent))
        for q in (3, 28):
            shape = (
                np.where(ok[:, :q, None], f.x[self.idx, :q, :], 0.0)
                .sum(1)
                .reshape(n, 4, 6)
                .sum(-1)
            )
            columns.extend(
                (shape / (ok[:, :q].sum(1).clip(min=1) * self.unit)[:, None]).T
            )
        met = weather(f.fr.fc)
        ctr = np.r_[f.cal[0], k - 6, met[-1, [0, 1, 2, 8, 9, 10]], met[-2, [0, 1, 2]]]
        x = np.column_stack([*columns, np.broadcast_to(ctr, (n, len(ctr)))])
        assert np.isfinite(x).all() and (self.means > 0).all()
        return x


def train(bank, stop):
    n = (stop - FIRST).days + 1
    short = {
        "ids": bank["ids"],
        "loads": bank["loads"][:n],
        "weather": bank["weather"][:n],
    }
    columns = []
    target = []
    days = []
    for frame, y in frames.training(short, stop):
        z = LevelPanel(frame)
        use = np.isfinite(y[z.idx]).all(1)
        columns.append(z.design()[use])
        target.append(bands(y[z.idx[use]].sum(1), z.unit[use]))
        days.append(frame.day)
    x, t = map(np.concatenate, (columns, target))
    assert max(days) <= stop and np.isfinite(x).all()
    est = HistGradientBoostingClassifier(
        max_iter=62,
        learning_rate=0.08,
        max_leaf_nodes=10,
        min_samples_leaf=120,
        l2_regularization=2.0,
        random_state=20261229,
        early_stopping=False,
    )
    est.fit(x, t)
    assert np.array_equal(est.classes_, np.arange(3))
    return est, {
        "stop": str(stop),
        "last": str(max(days)),
        "days": len(days),
        "examples": len(t),
        "bands": np.bincount(t).tolist(),
        "sample": digest(x=x, y=t),
        "check": digest(p=est.predict_proba(x[:48])),
    }


def priorities(panel, model):
    prob = model.predict_proba(panel.design())
    np.testing.assert_allclose(prob.sum(1), 1, rtol=0, atol=1e-10)
    expected = (panel.means * prob).sum(1)
    spread = (abs(panel.means - expected[:, None]) * prob).sum(1)
    raw = panel.f.fr.x[-28:, panel.idx].sum(2).T
    median = percentile(raw, 50)
    mad = percentile(np.abs(raw - median[:, None]), 50)
    volume = panel.f.fr.base[panel.idx].sum(1)

    def order(scores):
        assert np.isfinite(scores).all() and (volume > 1e-8).sum() >= 20
        return np.argsort(-np.where(volume > 1e-8, scores, -np.inf), kind="stable")[:20]

    selected = np.stack([order(v) for v in (spread, mad, volume)])
    return {
        "idx": panel.idx[selected],
        "unit": panel.unit[selected],
        "probability": prob[selected],
        "means": panel.means[selected],
        "last": panel.recent[selected],
        "last_age": panel.first[selected],
        "score": spread[selected],
        "complete_idx": panel.idx,
        "complete_unit": panel.unit,
        "complete_p": prob,
        "complete_means": panel.means,
    }
