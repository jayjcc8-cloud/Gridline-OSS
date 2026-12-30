"""Consecutive-day breadth is distinct from a deviation from a weekday-specific anchor."""

from collections import defaultdict
from dataclasses import dataclass

import archive
import basis
import collective
import frames
import labs
import layers
import normal
import numpy as np
import population as pp
import signals
import thermal
from data import DAY, FIRST, STOP, check, digest, reader, save
from inputs_local import read
from response import kind, weather

TESTS = (
    "previous",
    "calendar",
    "weekly",
    "weather",
    "raw",
    "blend",
    "weather_week",
    "corrected",
)
METHODS = ("joint", "primary", "hour", "half", "full", "replace", "same_kind")


def kinds(day, t):
    return kind(day - DAY, t), kind(day, t)


def design(d, t, met):
    before, after = kinds(d, t)
    assert max(before, after) < 4
    cal = np.r_[np.eye(7)[d.weekday()], np.eye(16)[4 * before + after]]
    a, b = weather(met)
    return np.r_[cal, b - a]


class Shift:
    def __init__(self, stop, lag, days, x, y):
        self.stop = stop
        self.lag = lag
        assert len(days) > 60 and max(days) <= stop
        self.avg = x.mean(0)
        self.sd = x.std(0).clip(0.025)
        u = self.scale(x)
        self.coeff = [
            thermal.regress(u[:, :n], y, np.ones(len(y))) for n in (23, u.shape[1])
        ]
        self.log = {
            "first": str(min(days)),
            "last": str(max(days)),
            "n": len(days),
            "stop": str(stop),
            "lag": lag,
            "sha": digest(d=np.array(days, dtype=str), x=x, y=y),
        }

    def scale(self, x):
        return ((x - self.avg) / self.sd).clip(-4, 4)

    def predict(self, d, t, met):
        a = self.scale(design(d, t, met))
        return np.clip([b + a[: len(coef)] @ coef for b, coef in self.coeff], -1.0, 1.0)


def train(bank, *, replay=False):
    with reader() as c:
        check(c)
        _, revised, proof = normal.plan(bank, c)
        assert proof == read(basis.PRIOR)["source"]
    models = {}
    for _, _, stop in frames.FOLDS:
        n = (stop - FIRST).days + 1
        view = {
            "ids": bank["ids"],
            "loads": revised if stop == STOP else bank["loads"][:n],
            "weather": bank["weather"][:n],
        }
        for lag in (5, 6, 7) if stop == STOP else (5, 6):
            sample = {}

            def collect(end, h, z, y, stop=stop, lag=lag, sample=sample):
                assert end == stop and z.gap == h == lag and z.day <= end
                sample[z.day] = z.use

            pp.fit_rows(view, stop, lag, collect)
            x, y, days = [], [], []
            for d, current in sample.items():
                if d - DAY not in sample:
                    continue
                t = frames.issue(d, 11)
                if max(kinds(d, t)) == 4:
                    continue
                mask = current & sample[d - DAY]
                j = (d - FIRST).days
                first, second = view["loads"][j - 1 : j + 1].sum(2)
                ok = mask & np.isfinite(first) & np.isfinite(second)
                if ok.sum() < max(pp.MIN_COHORT, 0.8 * mask.sum()):
                    continue
                y.append(pp.votes(second[ok], first[ok]).mean())
                x.append(design(d, t, view["weather"][j - 1 : j + 1]))
                days.append(d)
            models[stop, lag] = Shift(stop, lag, days, np.array(x), np.array(y))
        print("paired", stop, len(days), flush=True)
    report = {f"{s}-{lag}": ft.log for (s, lag), ft in models.items()}
    path = archive.WORK / "relative/fit.json"
    if replay:
        assert read(path) == report
    else:
        save(path, report)
    return models


def week(fr, idx, model):
    points = []
    series = []
    reference = kinds(fr.day, fr.t)
    for n in range(1, 7):
        d = fr.day - n * 7 * DAY
        j = 56 - n * 7
        assert d <= fr.end and fr.day - 56 * DAY + j * DAY == d
        if (
            kinds(d, fr.t) != reference
            or signals.is_last(d)
            or signals.is_last(d - DAY)
        ):
            continue
        prev, now = fr.x[j - 1 : j + 1, idx, :].sum(2)
        keep = np.isfinite(prev) & np.isfinite(now)
        if keep.sum() < pp.MIN_COHORT:
            continue
        v = pp.votes(now[keep], prev[keep]).mean()
        w = model.predict(d, fr.t, fr.met[j - 1 : j + 1])[1]
        points.append([v, v - w])
        series.append(str(d))
        if len(series) >= 4:
            break
    if len(points) < 3:
        return None, series
    return np.median(points, axis=0), series


@dataclass
class Prior:
    day: object
    cutoff: object
    ids: np.ndarray
    active: np.ndarray
    anchor: np.ndarray
    amount: np.ndarray


def common(old, fr, z):
    assert old.day == fr.day - DAY and old.cutoff < fr.t
    _, i, j = np.intersect1d(old.ids, fr.ids, assume_unique=True, return_indices=True)
    good = z["eligible"][j]
    return i[good], j[good]


def contribution(fr, m, p, alt, old, i, j, prev, wx, z):
    alert = collective.issued("expiry", fr, m, p, alt)
    a, b, *_ = layers.parts(fr, m, p, z, alert, alt, refresh=False)
    take = m[j] & old.active[i] & (abs(a[j]) < 1e-8) & (abs(b[j]) < 1e-8)
    support = int(take.sum())
    if support < pp.MIN_COHORT:
        return support, 0.0, None
    group = collective.issued("layers", fr, m, p, alt)
    parts = dict(zip(layers.PARTS, group["parts"], strict=True))
    fraction = parts["rate"] * 0.25 * old.anchor[i[take]].sum()
    return support, fraction * (wx - prev[take].mean()), parts


def estimate(fr, m, p, alt, records, models):
    z = collective.issued("collective", fr, m, p, alt)
    t = collective.issued("temperature", fr, m, p, alt)
    if not alt and not signals.is_last(fr.day) and kind(fr.day, fr.t) < 4:
        valid = z["eligible"]
        assert fr.day not in records
        records[fr.day] = Prior(
            fr.day, fr.t, fr.ids[valid], m[valid], z["anchor"][valid], p[valid].sum(1)
        )
    hour = t["shifts"][2]
    base = t["shifts"][:3]
    shifts = np.r_[base, np.repeat(hour, 4)]
    forecasts = np.zeros(len(TESTS))
    support = 0
    impact = 0.0
    union = np.array([], dtype=str)
    ds = []
    cols = kinds(fr.day, fr.t)
    ok = False
    if not signals.is_last(fr.day) and max(cols) < 4 and fr.day - DAY in records:
        old = records[fr.day - DAY]
        i, j = common(old, fr, z)
        union = fr.ids[j]
        if len(i) >= pp.MIN_COHORT:
            ok = True
            model = models[frames.freeze_for(fr.day), (fr.day - fr.end).days]
            assert model.stop <= fr.end and old.day > fr.end
            prev = pp.votes(p[j].sum(1), old.amount[i])
            embedded = prev.mean()
            adj = fr.fc.copy()
            adj[:, :, 0] += t["temperature"][0]
            cal, wx = model.predict(fr.day, fr.t, adj)
            raw = model.predict(fr.day, fr.t, fr.fc)[1]
            levels, ds = week(fr, j, model)
            typical, bias = levels if levels is not None else (cal, 0.0)
            forecasts[:] = [
                embedded,
                cal,
                typical,
                wx,
                raw,
                (wx + embedded) / 2,
                (wx + typical) / 2,
                np.clip(wx + 0.5 * bias, -1.0, 1.0),
            ]
            support, impact, parts = contribution(fr, m, p, alt, old, i, j, prev, wx, z)
            if parts is not None:
                shifts[3:] = [
                    hour + 0.5 * impact,
                    hour + impact,
                    parts["step"] + parts["clean"] + impact,
                    hour + 0.5 * impact * (cols[0] == cols[1]),
                ]
    assert np.isfinite(shifts).all() and np.isfinite(forecasts).all()
    return {
        "shifts": shifts,
        "available": np.array(ok),
        "n": np.array(len(union)),
        "n_active": np.array(support),
        "cohort": np.array(digest(ids=union)),
        "pred": forecasts,
        "ref": np.array(ds, dtype=str),
        "pair": np.array(cols),
        "amount": np.array(impact),
    }


def run():
    with archive.workspace():
        bank = frames.load_bank()
        fits = train(bank)
        past = defaultdict(dict)
        labs.issue(
            bank,
            "relative",
            METHODS,
            lambda fr, m, p, alt: estimate(
                fr, m, p, alt, past[collective.series(fr)], fits
            ),
        )


if __name__ == "__main__":
    run()
