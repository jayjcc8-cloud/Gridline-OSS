"""Daily and hourly changes on matched Guangdong portfolios. No realized target data at inference."""

from functools import cache

import numpy as np
from data import DAY, FIRST, dates, digest, known_day_type
from frames import issue
from sklearn.ensemble import ExtraTreesRegressor

CATEGORIES = ("一", "工", "六", "日")


@cache
def kind(day, asof):
    tp = known_day_type(day, asof)
    return CATEGORIES.index(tp) if tp in CATEGORIES else 4


def calendar(days, asof):
    t = np.array([kind(d, asof) for d in days])
    wd = np.array([d.weekday() for d in days])
    # Distinguish working weekends from regular days off. dummies are differences in a pair.
    x = np.column_stack(
        (
            np.eye(5)[t],
            np.eye(7)[wd] * 0.60,
            [d.day <= 2 for d in days],
            [(d + 2 * DAY).month != d.month for d in days],
            [int(any(kind(d - j * DAY, asof) == 4 for j in range(1, 4))) for d in days],
            [int(any(kind(d + j * DAY, asof) == 4 for j in range(1, 4))) for d in days],
        )
    )
    return t, wd, x


def weather(w):
    t, h, s, r = w.transpose(2, 0, 1)
    avg = t.mean(1)
    hot = np.maximum(0, t - 23)
    cool = np.maximum(0, 17 - t)
    return np.column_stack(
        (
            (avg - 22) / 6,
            hot.mean(1) / 5,
            cool.mean(1) / 5,
            np.maximum(0, t - 29).mean(1) / 3,
            (t[:, 10:17].mean(1) - avg) / 4,
            (t[:, 18:].mean(1) - avg) / 3,
            (h.mean(1) - 75) / 25,
            (hot * (h - 70)).mean(1) / 100,
            s[:, 7:12].mean(1) / 400,
            s[:, 12:18].mean(1) / 400,
            r[:, 6:18].mean(1) * 1.5,
            r[:, 18:].mean(1),
        )
    )


def covariates(days, asof, met, previous):
    tt, wk, c = calendar(days, asof)
    w = weather(met)
    lag = weather(previous)[:, [0, 1, 2, 9]] * 0.6
    x = np.column_stack((c, w, lag, w[:, [1, 8, 9]] * (tt >= 2)[:, None] * 0.7))
    assert np.isfinite(x).all()
    return tt, wk, x, c.shape[1]


def regress(x, y, penalty, weight, loops=3):
    w = weight
    for i in range(loops):
        b = np.linalg.solve((x.T * w) @ x + np.diag(np.broadcast_to(penalty, x.shape[1])), (x.T * w) @ y)
        if i != loops - 1:
            magnitude = np.mean(np.abs(x @ b - y), 1)
            w = weight * np.minimum(1.0, 0.065 / np.maximum(magnitude, 1e-8))
    return b


def tree_inputs(x, i, j):
    return np.column_stack([x[i] - x[j], x[i], x[j]])


def training_pairs(loads, stop):
    """One matched cohort for each pair. Availability of customers outside a pair has no role."""
    n = len(loads)
    assert FIRST + (n - 1) * DAY == stop
    dates0 = dates(FIRST, stop)
    kinds, _, _ = calendar(dates0, issue(stop + 2 * DAY, 11))
    finite = np.isfinite(loads).all(2)
    # Select by history only, then match observed labels on both sides in training.
    seen = np.vstack([np.zeros((1, finite.shape[1]), int), np.cumsum(finite, 0)])
    for i in range(35, n):
        if kinds[i] == 4:
            continue
        for k in range(5, 36):
            j = i - k
            if j < 1 or kinds[j] == 4:
                continue
            roster = (seen[i - 4] - seen[i - 32]) >= 10
            m = roster & finite[i] & finite[j]
            if m.sum() < 0.80 * roster.sum() or m.sum() < 100:
                continue
            a = loads[j, m].sum(0)
            b = loads[i, m].sum(0)
            if a.min() <= 0 or b.min() <= 0:
                continue
            yield i, j, (b - a) / a.mean(), int(m.sum())


class Difference:
    def __init__(self, loads, met, stop):
        # Only slices already available to the corresponding training fold are accepted.
        n = (stop - FIRST).days + 1
        assert len(loads) == len(met) == n and np.isfinite(met).all()
        self.stop = stop
        days = dates(FIRST, stop)
        tp, _wd, x, c = covariates(days, issue(stop + 2 * DAY, 11), met, np.vstack([met[:1], met[:-1]]))
        i, j, y, count = zip(*training_pairs(loads, stop), strict=True)
        i, j = np.array(i), np.array(j)
        y = np.stack(y)
        assert (i > j).all() and i.max() < n
        dx = x[i] - x[j]
        weights = 0.50 + 0.50 * (tp[i] == tp[j])
        weights /= np.bincount(i, weights)[i]
        self.coeff = regress(dx, y, 3.0, weights)
        self.no_weather = regress(dx[:, :c], y, 3.0, weights)
        self.tree = ExtraTreesRegressor(
            n_estimators=96,
            max_depth=9,
            min_samples_leaf=14,
            max_features=0.75,
            random_state=20261229,
            n_jobs=1,
        )
        self.tree.fit(tree_inputs(x, i, j), y, sample_weight=weights)
        self.record = {
            "stop": str(stop),
            "last": str(days[i.max()]),
            "pairs": len(y),
            "days": len(set(i)),
            "mean_users": float(np.mean(count)),
            "signature": digest(i=i, j=j, counts=count, x=x, y=y, w=weights),
            "coeff": digest(x=self.coeff, c=self.no_weather),
            "trees": digest(p=self.tree.predict(tree_inputs(x, i[:32], j[:32]))),
        }
        assert self.record["last"] <= str(stop)
