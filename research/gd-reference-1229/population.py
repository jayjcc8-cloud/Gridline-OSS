"""Learn aggregate changes in customer counts and energy against a forecast-independent anchor."""

import basis
import frames
import normal
import numpy as np
import signals
from data import DAY, FIRST, STOP, check, digest, known_day_type, reader
from inputs_local import read
from levels import percentile
from response import calendar, weather

FAMILY = ("carry", "weather", "mixed", "forest")
MIN_COHORT = 100
WIDTH = 0.1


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
        ordinary = (t[1:] < 4) & np.array([not signals.is_last(d) for d in days])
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
            level = percentile(np.where(take, values[:, possible], np.nan), 50)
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
        rank = signals.rank(np.where((count >= 18) & self.use, size, np.nan))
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
        from sklearn.ensemble import ExtraTreesRegressor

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
    n = (stop - FIRST).days + 1
    assert len(bank["loads"]) == len(bank["weather"]) == n
    x, y, ds = [], [], []
    for i in range(56, n):
        day = FIRST + i * DAY
        asof = frames.issue(day, 11)
        if signals.is_last(day):
            continue
        if known_day_type(day, asof) not in ("工", "一", "六", "日"):
            continue
        sl = slice(i - 56, i - lag + 1)
        # Historical observations are the training response to weather, never the target forecast input.
        fr = frames.Frame(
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
    return np.stack(x), np.stack(y), ds


def prepare(bank, collect=None):
    with reader() as conn:
        check(conn)
        _, revised, proof = normal.plan(bank, conn)
        assert proof == read(basis.PRIOR)["source"]
    out = {}
    for first, _, stop in frames.FOLDS:
        n = (stop - FIRST).days + 1
        data = {
            "ids": bank["ids"],
            "loads": revised if stop == STOP else bank["loads"][:n],
            "weather": bank["weather"][:n],
        }
        for lag in (5, 6, 7) if stop == STOP else (5, 6):
            ft = Estimate(*fit_rows(data, stop, lag, collect), stop, lag)
            out[stop, lag] = ft
            print("trained", stop, lag, ft.record["n"], round(ft.scale, 3), flush=True)
    return out


def assess_rows(fr, p, models):
    z = Population(fr)
    fit = models[frames.freeze_for(fr.day), z.gap]
    available = z.use.sum() >= MIN_COHORT
    embedded = (
        np.stack([vector(p.sum(1), z.a, elig) for elig in (z.use, z.small)])
        if available
        else np.zeros((2, 4))
    )
    modeled = fit.predict(z) if available else np.zeros((len(FAMILY), 4))
    return z, fit.scale, embedded, modeled
