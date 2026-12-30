"""Allow a smooth change in the net-breadth response between cool and warm conditions."""

from collections import defaultdict
from dataclasses import replace

import archive
import collective
import frames
import guard
import labs
import layers
import numpy as np
import population as pp
from data import digest, save
from inputs_local import read

TESTS = ("midpoint", "target", "offset", "local", "temp", "no_humidity", "no_solar")
METHODS = ("joint", *guard.BASE, *(tag + "_" + k for tag in guard.BASE for k in TESTS))
SPAN = 6.0
PENALTY = 24.0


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
            for name, idx in guard.WEATHER_GROUPS.items()
            if name != "calendar"
            for i in idx
        ]
        return np.concatenate([x, x[..., weather] * (2 * h - 1)], axis=-1)
    if key == "temp":
        return x[
            ..., guard.WEATHER_GROUPS["temperature"] + guard.WEATHER_GROUPS["calendar"]
        ]
    if key.startswith("no_"):
        return np.delete(x, guard.WEATHER_GROUPS[key[3:]], axis=-1)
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


def train(bank, *, replay=False):
    rows = defaultdict(list)

    def take(stop, lag, z, y):
        assert z.day <= stop and z.gap == lag
        rows[stop, lag].append((z.day, z.design, y, exposure(z)))

    trained = pp.prepare(bank, take)
    assert {f"{s}-{lag}": f.record for (s, lag), f in trained.items()} == read(
        archive.WORK / "collective/fit.json"
    )
    fits = {k: Fit(ft, rows[k]) for k, ft in trained.items()}
    path = archive.WORK / "thermal/fit.json"
    signature = {f"{s}-{lag}": ft.proof for (s, lag), ft in fits.items()}
    if replay:
        assert read(path) == signature
    else:
        save(path, signature)
    return fits


def issue(fr, m, p, alt, fits):
    temp = collective.issued("temperature", fr, m, p, alt)
    orig = collective.issued("collective", fr, m, p, alt)
    base = collective.issued("layers", fr, m, p, alt)
    pieces = dict(zip(layers.PARTS, base["parts"], strict=True))
    scale = 0.25 * pieces["rate"] * pieces["rest_size"]
    fit = fits[frames.freeze_for(fr.day), (fr.day - fr.end).days]
    forecasts = np.zeros((2, len(TESTS)))
    levels = np.zeros((2, 2))
    previous = temp["weather"][:2]
    if orig["eligible"].sum() >= pp.MIN_COHORT:
        adj = fr.fc.copy()
        adj[:, :, 0] += temp["temperature"][0]
        for j, fc in enumerate((fr.fc, adj)):
            z = pp.Population(replace(fr, fc=fc))
            np.testing.assert_array_equal(z.a, orig["anchor"])
            np.testing.assert_array_equal(z.use, orig["eligible"])
            forecasts[j], levels[j] = fit.predict(z, previous[j])
            assert abs(fc[1, :, 0].mean() - levels[j, 1]) < 1e-10
    else:
        assert scale == 0 and not previous.any()
    net = np.r_[previous, forecasts.flatten()]
    changes = pieces["step"] + pieces["clean"] + scale * (net - pieces["embedded"])
    np.testing.assert_allclose(changes[:2], temp["shifts"][1:3], rtol=0, atol=1e-8)
    return {
        "shifts": np.r_[temp["shifts"][:3], changes[2:]],
        "net": net,
        "temps": levels,
    }


if __name__ == "__main__":
    with archive.workspace():
        bank = frames.load_bank()
        fits = train(bank)
        labs.issue(
            bank, "thermal", METHODS, lambda fr, m, p, alt: issue(fr, m, p, alt, fits)
        )
