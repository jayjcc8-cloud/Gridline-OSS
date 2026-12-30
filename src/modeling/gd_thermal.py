"""Guangdong hourly and thermal training kernels from gd-hour-blend-v1.

Use a caller-provided date span and bank. No fixed portfolio, snapshots or release keys.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from functools import lru_cache
import hashlib
import warnings

import numpy as np
from sklearn.ensemble import ExtraTreesRegressor

from ..markets import LOCAL
from ..markets.day_types import known_day_type

DAY = timedelta(days=1)
MIN_COHORT = 100
FAMILY = ("carry", "weather", "mixed", "forest")
SPAN = 6.0
PENALTY = 24.0
TESTS = ("midpoint", "target", "offset", "local", "temp", "no_humidity", "no_solar")


def median(x):
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="All-NaN slice encountered")
        return np.nanmedian(x, axis=1)


WEATHER_GROUPS = {
    "temperature": (0, 1, 2, 3, 4, 10, 11, 12, 22, 23),
    "humidity": (5,),
    "solar": (6, 7, 13, 24),
    "precipitation": (8, 9, 25),
    "calendar": tuple(range(14, 22)),
}


def dates(a, b):
    return [a + i * DAY for i in range((b - a).days + 1)]


def digest(**kwargs):
    h = hashlib.sha256()
    for k, v in sorted(kwargs.items()):
        arr = np.ascontiguousarray(v)
        if arr.dtype.hasobject:
            raise TypeError(k)
        h.update(str((k, arr.shape, arr.dtype)).encode())
        h.update(arr.tobytes())
    return h.hexdigest()


def issue(d, h):
    return datetime.combine(d - DAY, time(h), LOCAL)


@dataclass(frozen=True)
class Frame:
    day: date
    t: datetime
    end: date
    ids: np.ndarray
    x: np.ndarray  # historical observations from D-56 through load end only
    met: np.ndarray  # corresponding past weather
    fc: np.ndarray  # D-1 and D forecast covariates
    base: np.ndarray | None
    lock: np.ndarray

    def __post_init__(self):
        assert self.t.tzinfo and self.end < self.t.date() < self.day
        assert self.day - self.end in (5 * DAY, 6 * DAY, 7 * DAY)
        assert self.x.shape == (57 - (self.day - self.end).days, len(self.ids), 24)
        assert self.met.shape == (len(self.x), 24, 4) and self.fc.shape == (2, 24, 4)
        assert np.isfinite(self.met).all() and np.isfinite(self.fc).all(), self.day
        assert np.isfinite(self.x).all(-1).sum() == np.isfinite(self.x).any(-1).sum()
        assert len(self.ids) == len(set(self.ids)) and self.lock.shape == (len(self.ids),)
        if self.base is not None:
            assert self.base.shape == (len(self.ids), 24) and np.isfinite(self.base).all()
            assert not self.base[self.lock].any()


def is_last(day):
    return (day + DAY).day == 1


def top_users(score, k=20):
    idx = np.argsort(-score, kind="stable")[:k]
    take = np.zeros(len(score), bool)
    take[idx] = np.isfinite(score[idx])
    return take


CATEGORIES = ("一", "工", "六", "日")


@lru_cache(maxsize=32768)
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


def pair_regression(x, y, penalty, weight, loops=3):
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
    """One matched cohort for each pair. Availability outside a pair has no role."""
    first = stop - (len(loads) - 1) * DAY
    n = len(loads)
    dates0 = dates(first, stop)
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
        first = stop - (len(loads) - 1) * DAY
        n = len(loads)
        assert len(loads) == len(met) == n and np.isfinite(met).all()
        self.stop = stop
        days = dates(first, stop)
        tp, _wd, x, c = covariates(days, issue(stop + 2 * DAY, 11), met, np.vstack([met[:1], met[:-1]]))
        i, j, y, count = zip(*training_pairs(loads, stop), strict=True)
        i, j = np.array(i), np.array(j)
        y = np.stack(y)
        assert (i > j).all() and i.max() < n
        dx = x[i] - x[j]
        weights = 0.50 + 0.50 * (tp[i] == tp[j])
        weights /= np.bincount(i, weights)[i]
        self.coeff = pair_regression(dx, y, 3.0, weights)
        self.no_weather = pair_regression(dx[:, :c], y, 3.0, weights)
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


def votes(x, a):
    """Fixed materiality band in MWh. Keep real zeros and remove unobserved comparisons separately."""
    return np.sign(x - a) * (abs(x - a) > np.maximum(0.05, 0.05 * a) + 1e-10)


def vector(x, a, ok):
    assert np.isfinite(x[ok]).all() and np.all(a[ok] >= 0.1) and ok.any()
    y = x[ok]
    base = a[ok]
    total = base.sum()
    gap = y - base
    return np.array(
        [
            votes(y, base).mean(),
            np.clip(gap, -0.25 * base, 0.25 * base).sum() / total,
            gap.sum() / total,
            np.median(gap / base),
        ]
    )


def climate(w, previous):
    met = weather(w)
    x = met[:, [0, 1, 2, 3, 5, 6, 8, 9, 10, 11]]
    return np.column_stack([x, weather(previous)[:, [0, 1, 2, 9]]])


class Population:
    def __init__(self, fr):
        n = len(fr.ids)
        gap = (fr.day - fr.end).days
        days = [fr.end - j * DAY for j in range(len(fr.x))]
        t, wd, c = calendar([fr.day, *days], fr.t)
        ordinary = (t[1:] < 4) & np.array([not is_last(d) for d in days])
        values = fr.x[::-1].sum(2).T
        good = np.isfinite(values) & (values >= 0) & ordinary
        self.good = good
        self.values = values
        self.size = n
        self.gap = gap
        self.dates = days
        self.day = fr.day
        met = climate(
            np.concatenate([fr.fc[-1:], fr.met[::-1]]),
            np.concatenate([fr.fc[:1], fr.met[-2::-1], fr.met[:1]]),
        )

        # The paired-day diagnostic uses exactly these eligible calendar dates.
        # No observed or forecast target temperature enters its historical contrasts.
        self.calendar = (t, wd, c)
        self.climate = met
        self.comparisons = {}

        def typical(offset):
            # offset=-gap for the target, 0..6 for the latest known week.
            j = 0 if offset < 0 else offset + 1
            index = offset + np.arange(1, 7) * 7
            assert index.min() >= 0 and index.max() < values.shape[1]
            available = ordinary[index] & (t[1 + index] == t[j])
            possible = index[available]
            if len(possible) < 3:
                return np.full(n, np.nan), np.zeros(met.shape[1])
            active = good[:, possible]
            take = active & (active.cumsum(1) <= 4)
            level = median(np.where(take, values[:, possible], np.nan))
            a = np.where((take.sum(1) >= 3) & (level >= 0.1), level, np.nan)
            # Covariates use the same weekday calendar even when a particular meter was missing.
            self.comparisons[offset] = (a, 1 + possible[:4])
            wx = met[j] - np.median(met[1 + possible[:4]], axis=0)
            return a, wx

        self.a, wx = typical(-gap)
        self.use = np.isfinite(self.a) & ~fr.lock
        # Define the size comparison on the latest 28 days known by issue time.
        history = np.where(good[:, :28], values[:, :28], 0)
        count = good[:, :28].sum(1)
        size = history.sum(1) / np.maximum(1, count)
        rank = top_users(np.where((count >= 18) & self.use, size, np.nan))
        self.small = self.use & ~rank
        self.wx = np.r_[wx, c[0, :4], c[0, 12:], wx[[1, 2, 7, 8]] * (t[0] >= 2)]
        self.history = []
        for i in range(7):
            if not ordinary[i]:
                continue
            old, delta = typical(i)
            seen = good[:, i] & np.isfinite(old)
            if seen.sum() < MIN_COHORT:
                continue
            marks = vector(values[:, i], old, seen)
            self.history.append(np.r_[marks, delta[[0, 1, 2, 6, 7, 8]]])
        if self.history:
            recent = np.stack(self.history)
            self.carry = recent[:, :4].mean(0)
            slow = recent.mean(0)
            fast = recent[:3].mean(0)
        else:
            self.carry = np.zeros(4)
            slow = fast = np.zeros(10)
        self.state = np.r_[slow, fast[:4], len(self.history) / 7]
        self.design = np.r_[self.wx, self.state]
        assert np.isfinite(self.design).all()


class Estimate:
    def __init__(self, x, y, dates, stop, lag):
        self.stop = stop
        self.lag = lag
        self.last = max(dates)
        assert self.last <= stop and len(set(dates)) == len(dates)
        self.mean = x.mean(0)
        self.std = x.std(0).clip(0.025)
        z = ((x - self.mean) / self.std).clip(-4, 4)
        self.linear = {}
        # One training row per delivery date and horizon. The state block is 15 columns.
        for tag, n in (("weather", z.shape[1] - 15), ("mixed", z.shape[1])):
            u = z[:, :n]
            b0 = y.mean(0)
            coef = np.linalg.solve(u.T @ u + np.eye(n) * 24, u.T @ (y - b0))
            self.linear[tag] = (b0, coef)
        self.tree = ExtraTreesRegressor(
            n_estimators=96,
            max_depth=6,
            min_samples_leaf=8,
            random_state=20261229,
            n_jobs=1,
            max_features=0.75,
        )
        self.tree.fit(x, y / np.array([0.20, 0.06, 0.08, 0.06]))
        self.scale = np.sum(y[:, 0] * y[:, 1]) / (np.sum(y[:, 0] ** 2) + 0.25)
        self.record = {
            "stop": str(stop),
            "last": str(self.last),
            "lag": lag,
            "n": len(y),
            "first": str(min(dates)),
            "scale": float(self.scale),
            "training": digest(x=x, y=y, d=np.asarray(dates, dtype=str)),
        }

    def predict(self, z):
        assert z.gap == self.lag and self.last <= self.stop <= z.dates[0] < z.day
        x = ((z.design - self.mean) / self.std).clip(-4, 4)
        q = [z.carry]
        for name in ("weather", "mixed"):
            const, coef = self.linear[name]
            q.append(const + x[: len(coef)] @ coef)
        q.append(
            self.tree.predict(z.design[None, :])[0] * np.array([0.20, 0.06, 0.08, 0.06])
        )
        u = np.stack(q)
        assert np.isfinite(u).all()
        u[:, 0] = u[:, 0].clip(-1, 1)
        return u


def fit_rows(bank, stop, lag, collect=None):
    n = len(bank["loads"])
    first = stop - (n - 1) * DAY
    assert len(bank["loads"]) == len(bank["weather"]) == n
    x, y, ds = [], [], []
    for i in range(56, n):
        day = first + i * DAY
        asof = issue(day, 11)
        if is_last(day):
            continue
        if known_day_type(day, asof) not in ("工", "一", "六", "日"):
            continue
        sl = slice(i - 56, i - lag + 1)
        # Historical observations are the training response to weather, never the target forecast input.
        fr = Frame(
            day,
            asof,
            day - lag * DAY,
            bank["ids"],
            bank["loads"][sl],
            bank["weather"][sl],
            bank["weather"][i - 1 : i + 1],
            None,
            np.zeros(len(bank["ids"]), bool),
        )
        z = Population(fr)
        actual = bank["loads"][i].sum(1)
        ok = z.use & np.isfinite(actual)
        if ok.sum() < MIN_COHORT or ok.sum() < 0.8 * z.use.sum():
            continue
        ds.append(day)
        x.append(z.design)
        y.append(vector(actual, z.a, ok))
        if collect is not None:
            collect(stop, lag, z, y[-1])
    if not ds:
        raise ValueError("Insufficient training rows")
    return np.stack(x), np.stack(y), ds


def exposure(z):
    # First temperature column equals (mean T - 22) / 6. Anchor uses the same weekday dates as Population.
    t = z.climate[0, 0] * 6 + 22
    ref = t - z.wx[0] * 6
    if -z.gap in z.comparisons:
        _, indices = z.comparisons[-z.gap]
        assert abs(ref - (np.median(z.climate[indices, 0]) * 6 + 22)) < 1e-8
    else:
        assert not z.use.any()
    return np.array([(t + ref) / 2, t])


def thermal(t):
    return np.clip((t - 17.0) / SPAN, 0, 1)


def design(key, x, t):
    if key in ("midpoint", "target", "offset"):
        h = thermal(t[..., int(key == "target")])[..., None]
        if key == "offset":
            return np.concatenate([x, 2 * h - 1], axis=-1)
        # Multiplication by the centered signed state leaves only shared slopes at the neutral midpoint.
        weather = [
            i
            for name, idx in WEATHER_GROUPS.items()
            if name != "calendar"
            for i in idx
        ]
        return np.concatenate([x, x[..., weather] * (2 * h - 1)], axis=-1)
    if key == "temp":
        return x[
            ..., WEATHER_GROUPS["temperature"] + WEATHER_GROUPS["calendar"]
        ]
    if key.startswith("no_"):
        return np.delete(x, WEATHER_GROUPS[key[3:]], axis=-1)
    assert key == "local"
    return x


def regress(x, y, weight):
    assert x.shape[0] == len(y) == len(weight) and np.all(weight > 0)
    b = np.average(y, weights=weight)
    w = weight / weight.mean()
    c = np.linalg.solve(
        (x.T * w) @ x + PENALTY * np.eye(x.shape[1]), (x.T * w) @ (y - b)
    )
    return float(b), c


class Fit:
    def __init__(self, model, rows):
        days, x, y, t = zip(*rows, strict=True)
        x, y, t = np.stack(x), np.stack(y), np.stack(t)
        assert max(days) == model.last <= model.stop and model.record[
            "training"
        ] == digest(x=x, y=y, d=np.asarray(days, dtype=str))
        b, c = model.linear["weather"]
        self.model = model
        self.x = self.scaled(x)
        self.y = y[:, 0]
        self.t = t
        assert self.x.shape[1] == len(c) == 26
        w = np.ones(len(y))
        intercept, coef = regress(self.x, self.y, w)
        np.testing.assert_allclose(intercept, b[0], rtol=0, atol=1e-11)
        np.testing.assert_allclose(coef, c[:, 0], rtol=0, atol=1e-11)
        self.coefficients = {
            tag: regress(design(tag, self.x, t), self.y, w)
            for tag in TESTS
            if tag != "local"
        }
        self.proof = dict(
            model.record,
            state=digest(t=t),
            support=np.bincount(
                np.digitize(t[:, 0], [17.0, 23.0]), minlength=3
            ).tolist(),
        )

    def scaled(self, x):
        return ((x - self.model.mean) / self.model.std).clip(-4.0, 4.0)[..., :26]

    def predict(self, z, old):
        assert self.model.lag == z.gap and self.model.stop <= z.dates[0] < z.day
        x = self.scaled(z.design)
        t = exposure(z)
        b, c = self.model.linear["weather"]
        assert abs(np.clip(b[0] + x @ c[:, 0], -1.0, 1.0) - old) < 1e-9
        values = []
        for key in TESTS:
            if key == "local":
                w = 0.25 + 0.75 * np.exp(-0.5 * ((self.t[:, 0] - t[0]) / SPAN) ** 2)
                center = np.average(self.x, axis=0, weights=w)
                offset, coef = regress(self.x - center, self.y, w)
                offset -= center @ coef
            else:
                offset, coef = self.coefficients[key]
            values.append(offset + design(key, x, t) @ coef)
        return np.clip(values, -1.0, 1.0), t
