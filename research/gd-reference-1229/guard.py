"""Disagreement between the final breadth adjustment and recently observed portfolio errors."""

from dataclasses import dataclass, replace

import archive
import collective
import frames
import labs
import layers
import numpy as np
import population as pp
import signals
from data import digest
from inputs_local import read

WEATHER_GROUPS = {
    "temperature": (0, 1, 2, 3, 4, 10, 11, 12, 22, 23),
    "humidity": (5,),
    "solar": (6, 7, 13, 24),
    "precipitation": (8, 9, 25),
    "calendar": tuple(range(14, 22)),
}
TESTS = ("both", "half", "load", "quiet", "same", "fragile", "less", "quorum")
BASE = ("primary", "hour")
METHODS = ("joint", "references", *BASE, *(b + "_" + q for b in BASE for q in TESTS))


@dataclass(frozen=True)
class Issued:
    day: object
    cutoff: object
    ids: np.ndarray
    predicted: np.ndarray
    eligible: np.ndarray
    anchor: np.ndarray


def remember(fr, m, p, z, t):
    daily = p.sum(1)
    q = daily[None, :] * np.where(m[None, :], t["levels"][1:3, None], 1.0)
    return Issued(fr.day, fr.t, fr.ids, q, z["eligible"], z["anchor"])


def recent(past, fr):
    rows = []
    dates = []
    for old in past:
        age = (fr.end - old.day).days
        if not 0 <= age < 14:
            continue
        assert old.day < fr.day and old.cutoff < fr.t and not signals.is_last(old.day)
        j = 56 + (old.day - fr.day).days
        assert j == len(fr.x) - 1 - age and 0 <= j < len(fr.x)
        _, li, ri = np.intersect1d(
            old.ids, fr.ids, assume_unique=True, return_indices=True
        )
        y = fr.x[j, ri].sum(1)
        g = np.isfinite(y)
        voters = g & old.eligible[li]
        if g.sum() < max(100, 0.8 * len(old.ids)) or voters.sum() < max(
            100, 0.8 * old.eligible.sum()
        ):
            continue
        p = old.predicted[:, li]
        err = y[None, :] - p
        ratio = err[:, g].sum(1) / p[:, g].sum(1)
        a = old.anchor[li[voters]]
        assert np.isfinite(a).all()
        vote = pp.votes(a + err[:, voters], a).mean(1)
        rows.append(np.r_[ratio, vote])
        dates.append(str(old.day))
    assert dates == sorted(set(dates)) and all(s <= str(fr.end) for s in dates)
    values = np.asarray(rows).reshape(-1, 4)
    if len(rows) >= 4:
        center = np.median(values, axis=0).reshape(2, 2).T
    else:
        center = np.zeros((2, 2))
    return center, dates, digest(d=np.asarray(dates, dtype=str), v=values)


def attribution(z, model):
    b, coef = model.linear["weather"]
    assert len(coef) == len(z.wx) == 26
    assert sorted(j for indices in WEATHER_GROUPS.values() for j in indices) == list(
        range(len(coef))
    )
    u = ((z.design - model.mean) / model.std).clip(-4, 4)
    w = u[: len(coef)] * coef[:, 0]
    terms = np.array([w[list(ix)].sum() for ix in WEATHER_GROUPS.values()])
    terms[-1] += b[0]
    assert abs(terms.sum() - (b[0] + u[: len(coef)] @ coef[:, 0])) < 1e-10
    return terms


def decisions(net, embedded, overall, history, terms):
    amount, breadth = history
    gap = net - embedded
    flag = amount * gap < 0
    both = flag and amount * breadth > 0
    quiet = abs(net + overall) / 2 < pp.WIDTH - 1e-10
    same = net * overall > 0
    removal = np.clip(terms.sum() - terms[:-1], -1, 1) - embedded
    weak = bool((removal * gap < 0).any())
    quorum = (np.array([overall, terms[0], terms[1:].sum()]) * gap > 0).sum() >= 2
    return np.array(
        [
            not both,
            1 - 0.5 * both,
            not flag,
            not (both and quiet),
            same,
            not weak,
            1 - 0.5 * weak,
            quorum,
        ],
        float,
    )


def policy(fr, m, p, alt, history, models):
    t = collective.issued("temperature", fr, m, p, alt)
    z = collective.issued("collective", fr, m, p, alt)
    group = collective.issued("layers", fr, m, p, alt)
    parts = dict(zip(layers.PARTS, group["parts"], strict=True))
    ref = parts["step"] + parts["clean"]
    scale = 0.25 * parts["rest_size"] * parts["rate"]
    emb = parts["embedded"]
    original = float(z["embedded"][0, 0])
    wx = t["weather"][:2]
    hist, days, sign = recent(history, fr)
    model = models[frames.freeze_for(fr.day), (fr.day - fr.end).days]
    assert model.last <= model.stop <= fr.end < fr.t.date()
    adj = fr.fc.copy()
    adj[:, :, 0] += t["temperature"][0]
    breakdown = np.zeros((2, 5))
    if z["eligible"].sum() >= pp.MIN_COHORT:
        for j, fc in enumerate((fr.fc, adj)):
            pop = pp.Population(replace(fr, fc=fc))
            breakdown[j] = attribution(pop, model)
            assert np.array_equal(pop.use, z["eligible"])
        np.testing.assert_allclose(breakdown.sum(1).clip(-1, 1), wx, atol=1e-9, rtol=0)
        np.testing.assert_allclose(
            breakdown[0, 1:], breakdown[1, 1:], atol=1e-10, rtol=0
        )
    else:
        assert not scale and not wx.any()
    decisions_now = np.stack(
        [
            decisions(x, emb, original, h, v)
            for x, h, v in zip(wx, hist, breakdown, strict=True)
        ]
    )
    increments = scale * (wx - emb)
    shifts = np.r_[
        0.0, ref, ref + increments, (ref + decisions_now * increments[:, None]).ravel()
    ]
    np.testing.assert_allclose(shifts[2:4], t["shifts"][1:3], atol=1e-8, rtol=0)
    assert abs(shifts[1] - group["shifts"][layers.METHODS.index("clean_prior")]) < 1e-8
    if not alt and not signals.is_last(fr.day):
        assert not history or history[-1].day < fr.day
        history.append(remember(fr, m, p, z, t))
    return {
        "shifts": shifts,
        "terms": breakdown,
        "signals": hist,
        "first": np.array(days[0] if days else ""),
        "last": np.array(days[-1] if days else ""),
        "records": np.array(len(days)),
        "proof": np.array(sign),
        "ratio": decisions_now,
        "embedded": np.array([emb, original]),
        "third": increments,
    }


if __name__ == "__main__":
    with archive.workspace():
        bank = frames.load_bank()
        models = pp.prepare(bank)
        assert {f"{s}-{lag}": f.record for (s, lag), f in models.items()} == read(
            archive.WORK / "collective/fit.json"
        )
        states = {}
        labs.issue(
            bank,
            "guard",
            METHODS,
            lambda fr, m, p, alt: policy(
                fr, m, p, alt, states.setdefault(collective.series(fr), []), models
            ),
        )
