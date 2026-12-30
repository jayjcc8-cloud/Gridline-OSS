"""Calendar-end diagnostics based on repeated visible consumption increments, with no metering inference."""

from __future__ import annotations

import warnings
from dataclasses import dataclass

import numpy as np
from data import DAY, FIRST, STOP, dates, known_day_type
from levels import percentile


def end_day(d):
    return (d + DAY).day == 1


def visible(fr, bank):
    """A dated bank is used only for the older portion. Always honor holes in the current vintage."""
    until = min(STOP, fr.end)
    if fr.day > STOP:
        assert fr.t.date() >= STOP + 6 * DAY
    n = (until - FIRST).days + 1
    earlier = bank["loads"][:n]
    ids, i, j = np.intersect1d(
        bank["ids"], fr.ids, assume_unique=True, return_indices=True
    )
    assert len(ids) > 0 and earlier.shape[0] == n
    hist = np.full(((fr.end - FIRST).days + 1, len(fr.ids), 24), np.nan)
    hist[:n, j] = earlier[:, i]
    assert fr.day - 56 * DAY == fr.end - (len(fr.x) - 1) * DAY
    hist[-len(fr.x) :] = fr.x
    return hist


@dataclass
class Reference:
    use: np.ndarray
    center: np.ndarray
    shape: np.ndarray
    scale: np.ndarray
    noise: np.ndarray


def baseline(x, kind, wday, edge, k, w):
    assert len(x) == len(kind) == len(wday) == len(edge) == 28
    values = x.sum(2).T
    ok = np.isfinite(values) & (kind < 4) & ~edge
    group = ok & (kind == k)
    dow = group & (wday == w)
    use = np.where((dow.sum(1) >= 2)[:, None], dow, group)
    v = np.where(use, values, np.nan)
    typ = percentile(v, 50)
    unit = percentile(np.where(ok, values, np.nan), 75)
    # Estimate ordinary dispersion on the broader day group if available.
    same = np.where((group.sum(1) >= 4)[:, None], group, ok)
    y = np.where(same, values, np.nan)
    mad = 1.4826 * percentile(abs(y - percentile(y, 50)[:, None]), 50)
    eligible = (ok.sum(1) >= 14) & (use.sum(1) >= 2) & (unit >= 0.1) & (typ > 0.05)
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore", message="All-NaN slice encountered", category=RuntimeWarning
        )
        h = np.nanmedian(np.where(use.T[:, :, None], x, np.nan), axis=0).clip(min=0)
    amount = h.sum(1)
    eligible &= amount > 1e-8
    h = np.where(eligible[:, None], np.nan_to_num(h), 1.0)
    return Reference(
        eligible,
        np.where(eligible, typ, 0.0),
        h / h.sum(1)[:, None],
        np.where(eligible, unit, 1.0),
        np.where(eligible, mad, 0.0),
    )


def recurring(fr, z, bank):
    assert end_day(fr.day) or end_day(fr.day + DAY)
    x = visible(fr, bank)
    calendar = dates(FIRST, fr.end)
    types = ("一", "工", "六", "日")

    def dtype(d):
        t = known_day_type(d, fr.t)
        return types.index(t) if t in types else 4

    kind = np.array([dtype(d) for d in calendar])
    wd = np.array([d.weekday() for d in calendar])
    edge = np.array([end_day(d) for d in calendar])
    selected = np.flatnonzero(edge & (np.arange(len(x)) >= 28))[-6:]
    assert len(selected) >= 3
    past = []
    enough = []
    elevated = []
    references = []
    for i in selected:
        d = calendar[i]
        assert d < fr.day and d <= fr.end
        window = slice(i - 28, i)
        b = baseline(x[window], kind[window], wd[window], edge[window], kind[i], wd[i])
        valid = b.use & np.isfinite(x[i]).all(1) & (kind[i] < 4)
        delta = x[i].sum(1) - b.center
        sample = valid & (b.center >= 0.25 * b.scale)
        if sample.sum() < 30:
            continue
        common = np.median(delta[sample] / b.center[sample]).clip(-0.35, 0.35)
        adjusted = x[i] - b.shape * (b.center * (1 + common))[:, None]
        rise = adjusted.sum(1) > np.maximum(0.25 * b.scale, 2 * b.noise)
        past.append(np.where(valid[:, None], adjusted, np.nan))
        enough.append(valid)
        elevated.append(valid & rise)
        references.append(str(d))
    cur = baseline(
        x[-28:], kind[-28:], wd[-28:], edge[-28:], dtype(fr.day), fr.day.weekday()
    )
    assert len(past) >= 3
    eligible = np.stack(enough).sum(0)
    hits = np.stack(elevated).sum(0)
    increments = np.stack(past)
    pred = fr.base.sum(1) * z["ratios"][1].mean()
    accepted = (
        cur.use
        & z["mask"]
        & (eligible >= 3)
        & (hits >= 0.75 * eligible)
        & (pred > 1e-8)
    )
    historical = percentile(increments.sum(2).T, 50)
    # Never deduct expected electric use on a decline, or count a rise already in the existing book.
    uncovered = np.minimum(historical, 1.25 * cur.scale) - np.maximum(
        0, pred - cur.center
    )
    amount = np.where(accepted, uncovered.clip(min=0), 0.0)
    assert np.isfinite(amount).all()
    profile = np.zeros((len(fr.ids), 24))
    for i in np.flatnonzero(amount > 0):
        h = np.nanmedian(increments[:, i], axis=0).clip(min=0)
        if h.sum() <= 0:
            h = cur.shape[i]
        profile[i] = amount[i] * h / h.sum()
    np.testing.assert_allclose(profile.sum(1), amount, rtol=0, atol=1e-8)
    return {
        "increment": amount,
        "count": eligible,
        "hits": hits,
        "historical": historical,
        "typical": cur.center,
        "impulse": profile.sum(0),
        "reference_dates": np.array(references),
    }
