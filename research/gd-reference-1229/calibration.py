"""Issue-vintage amplitude calibration. No target data or final settlement records are accepted."""

from collections import deque
from dataclasses import dataclass

import archive
import collective
import frames
import layers
import numpy as np
import population as pp
import signals
import trial
from data import digest, pack, save

METHODS = (
    "joint",
    "primary",
    "amplitude",
    "spread",
    "residual",
    "intercept",
    "step_guard",
    "both_guard",
    "smooth",
    "saturation",
    "fit_gap",
)
PRIOR = 7 * 0.20**2


@dataclass(frozen=True)
class Known:
    day: object
    ids: np.ndarray
    p: np.ndarray
    anchor: np.ndarray
    rate: float
    embedded: float


def remember(fr, p, prior):
    eligible = prior["eligible"]
    if signals.is_last(fr.day) or eligible.sum() < pp.MIN_COHORT:
        return None
    return Known(
        fr.day,
        fr.ids[eligible],
        p[eligible].sum(1),
        prior["anchor"][eligible],
        float(prior["modeled"][pp.FAMILY.index("weather"), 0]),
        float(prior["embedded"][0, 0]),
    )


def evidence(past, fr):
    ds = []
    values = []
    for it in past:
        assert it.day < fr.day
        age = (fr.end - it.day).days
        if not 0 <= age < 42:
            continue
        j = 56 + (it.day - fr.day).days
        assert 0 <= j < len(fr.x) and j == len(fr.x) - 1 - age
        _, a, b = np.intersect1d(
            it.ids, fr.ids, assume_unique=True, return_indices=True
        )
        observed = fr.x[j, b].sum(1)
        good = np.isfinite(observed)
        if good.sum() < max(pp.MIN_COHORT, 0.8 * len(it.ids)):
            continue
        old = it.anchor[a[good]]
        y = observed[good]
        net = pp.votes(y, old).mean()
        missed = pp.votes(y - it.p[a[good]] + old, old).mean()
        ds.append(str(it.day))
        values.append([age, good.sum(), it.rate, it.embedded, net, missed])
    assert ds == sorted(set(ds)) and all(s <= str(fr.end) for s in ds)
    return ds, np.asarray(values, float).reshape(-1, 6)


def corrections(x):
    if len(x) < 7:
        return np.r_[1.0, 1.0, 1.0, 0.0, 1.0]
    age, _n, y, b, t, u = x.T
    w = 2 ** (-age / 21.0)

    def slope(signal, observed):
        return (PRIOR + w @ (signal * observed)) / (PRIOR + w @ (signal**2))

    amp = slope(y, t)
    spread = slope(y - b, t - b)
    gap = slope(y - b, u)
    offset = np.clip((w @ (t - y)) / (7 + w.sum()), -0.10, 0.10)
    return np.r_[np.clip([amp, spread, gap], 0.0, 1.0), offset, np.clip(gap, 0.0, 1.5)]


def policy(fr, m, p, past, base):
    days, x = evidence(past, fr)
    coef = corrections(x)
    amp, spread, gap, offset, both = coef
    parts = dict(zip(layers.PARTS, base["parts"], strict=True))
    step = parts["step"]
    known = step + parts["clean"]
    wx = parts["modeled"]
    b = parts["embedded"]
    diff = wx - b
    den = 0.25 * parts["rate"] * parts["rest_size"]
    assert np.isclose(parts["weather"], den * diff)
    wind = amp * wx
    damp = np.tanh(wx)
    small = 0.5 * np.tanh(wx / 0.5)
    vals = {
        "joint": 0.0,
        "primary": known + den * diff,
        "amplitude": known + den * (wind - b),
        "spread": known + den * diff * spread,
        "residual": known + den * diff * gap,
        "intercept": known + den * (np.clip(wx + offset, -1.0, 1.0) - b),
        "step_guard": known + den * diff - step * (step * diff <= 0),
        "both_guard": known + den * (wind - b) - step * (step * (wind - b) <= 0),
        "smooth": known + den * (damp - b),
        "saturation": known + den * (small - b),
        "fit_gap": known + den * diff * both,
    }
    assert abs(vals["primary"] - base["shifts"][layers.METHODS.index("primary")]) < 1e-8
    assert tuple(vals) == METHODS
    extra = {
        "coefficients": coef,
        "n": np.array(len(x)),
        "matched": np.array(digest(evidence=x, dates=np.array(days, dtype=str))),
        "changes": np.array([wx, wind, wx + offset, damp, small]),
    }
    return np.array(list(vals.values())), extra, days


def issue(bank):
    collective.receipts.cache_clear()
    states = {key: deque(maxlen=56) for key in trial.KEYS}

    def action(fr, m, p, ledger):
        key = collective.series(fr)
        prior = collective.issued("collective", fr, m, p)
        base = collective.issued("layers", fr, m, p)
        before = states[key]
        if key == "dec" and fr.day.day == 23:
            alt, ma, pa = archive.variant(fr)
            ex = collective.issued("layers", alt, ma, pa, True)
            shifts, extra, _ds = policy(alt, ma, pa, before, ex)
            card = dict(
                **extra, shifts=shifts, levels=signals.apply_level(alt, ma, pa, shifts)
            )
            pack(archive.WORK / "calibration/alt.npz", **card)
            save(
                archive.WORK / "calibration/alt.json",
                {
                    "inputs": alt.signature(),
                    "baseline": digest(m=ma, p=pa),
                    "forecast": digest(**card),
                },
            )
        result = policy(fr, m, p, before, base)
        new = remember(fr, p, prior)
        if new is not None:
            before.append(new)
        return result

    trial.issue(bank, "calibration", METHODS, action)


if __name__ == "__main__":
    with archive.workspace():
        issue(frames.load_bank())
