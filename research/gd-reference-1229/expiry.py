"""Issue-time reference expiry. No settlement labels or future availability enter this module."""

from dataclasses import dataclass

import numpy as np
from levels import percentile
from signals import apply_level
from weights_view import evidence

TESTS = ("two", "three", "strict", "five", "unscaled", "kept", "same", "point")
METHODS = ("joint", *TESTS, "full", "both")
TIE_MARGIN = 1e-10


@dataclass
class Alert:
    length: np.ndarray
    direction: np.ndarray
    factor: np.ndarray
    n: np.ndarray


def empty(n):
    return Alert(np.zeros(n, int), np.zeros(n, int), np.ones(n), np.zeros(n, int))


def moments(x, good):
    sample = np.where(good, x, np.nan)
    center = percentile(sample, 50)
    spread = percentile(abs(sample - center[:, None]), 50)
    enough = good.sum(1) >= 4
    return np.where(enough, center, np.nan), np.maximum(
        0.05, np.maximum(0.20 * abs(center), 3 * spread)
    )


def detect(v, m):
    """Compare recent daily values to their own prior day types, optionally net of peer movement."""
    n = len(m)
    rules = (
        ("two", 2, 1),
        ("three", 3, 1),
        ("strict", 3, 0),
        ("five", 5, 1),
        ("unscaled", 3, 1),
    )
    out = {k: empty(n) for k, _, _ in rules}
    x = v.values
    good = v.use & (x >= 0) & v.regular
    if not v.regular[0]:
        return out
    for k in range(2, 15):
        if np.count_nonzero(~v.regular[:k]) > 1:
            break
        ok = good[:, :k]
        counts = ok.sum(1)
        possible = m & ok[:, 0] & ok[:, -1] & (counts >= k - 1)
        if not possible.any():
            continue
        old = slice(k, k + 42)
        scale = np.full((n, k), np.nan)
        band = np.full_like(scale, np.nan)
        for daytype in np.unique(v.kind[:k][v.regular[:k]]):
            choose = good[:, old] & (v.kind[old] == daytype)
            center, width = moments(x[:, old], choose)
            match = v.kind[:k] == daytype
            scale[:, match] = center[:, None]
            band[:, match] = width[:, None]
        recent = x[:, :k]
        known = ok & (scale > 0.05)
        raw = np.divide(recent, scale, out=np.zeros_like(scale), where=known)
        peers = known & m[:, None] & (scale >= 0.1)
        factor = percentile(np.where(peers, raw, np.nan).T, 50)
        factor = np.where(peers.sum(0) >= 100, np.clip(factor, 0.8, 1.2), 1.0)
        possible &= (known == ok).all(1)
        for adjusted in (True, False):
            ref = recent / factor if adjusted else recent
            up = ((ref > scale + band + TIE_MARGIN) | ~ok).all(1)
            down = ((ref < scale - band - TIE_MARGIN) | ~ok).all(1)
            changed = (up | down) & possible
            if not changed.any():
                continue
            ratio = raw / factor if adjusted else raw
            measure = percentile(np.where(known, ratio, np.nan)[changed], 50).clip(
                0.5, 2
            )
            level = np.ones(n)
            level[changed] = measure
            for tag, minimum, holes in rules:
                if (tag == "unscaled") == adjusted:
                    continue
                use = changed & (counts >= minimum) & (counts >= k - holes)
                info = out[tag]
                info.length[use] = k
                info.direction[use] = np.where(up[use], 1, -1)
                info.factor[use] = level[use]
                info.n[use] = counts[use]
    return out


def renew(v, info, backup):
    # Only discard dates strictly older than the oldest observed day of the run.
    idx = np.arange(len(v.dates))
    after = idx < info.length[:, None]
    remove = (~after) & (info.length[:, None] > 0)
    fallback = (v.weights * v.volume).sum(1)
    original = fallback.copy()
    same = after & (v.kind == v.target) & v.regular & v.use
    if backup == "relative":
        fallback *= info.factor[:, None]
    if backup in ("relative", "same"):
        available = same.any(1)
        if available.any():
            vals = np.where(same[available, :, None], v.volume[available], np.nan)
            fallback[available] = np.nanmedian(vals, axis=1)
    delta, lost = v.recalc(remove, fallback)
    # Only movement toward the confirmed direction. Keep zero and missing distinct.
    delta = np.where((delta * info.direction > 1e-8) & (lost > 1e-9), delta, 0.0)
    assert (original.sum(1) + delta >= -1e-8).all()
    return delta, lost, same.any(1)


def recovery_mask(v, m, *, normalize=False, tie_margin=TIE_MARGIN):
    x = v.values
    having = v.use & (x >= 0) & v.regular & (v.kind == v.target) & m[:, None]
    center, band = moments(x, having)
    if normalize:
        peers = having & (center[:, None] >= 0.1)
        raw = np.divide(x, center[:, None], out=np.full_like(x, np.nan), where=peers)
        factor = percentile(raw.T, 50)
        factor = np.where(peers.sum(0) >= 100, factor.clip(0.8, 1.2), 1.0)
        x = x / factor
        center, band = moments(x, having)
    # Avoid treating mathematically equal values as extremes after a change of summation order.
    abnormal = (abs(x - center[:, None]) > band[:, None] + tie_margin) & having
    normal = having & ~abnormal
    interior = (normal.cumsum(1) > 0) & (normal[:, ::-1].cumsum(1)[:, ::-1] > 0)
    return having, normal, interior & abnormal


def recovered(having, normal, interior, count=3):
    recent = having & (np.cumsum(having, axis=1) <= count)
    clear = (normal & recent).sum(1) == count
    return interior & clear[:, None]


def isolated(v, m, *, tie_margin=TIE_MARGIN):
    # An outlying period flanked by ordinary comparables on both sides.
    remove = recovered(*recovery_mask(v, m, tie_margin=tie_margin))
    delta, lost = v.recalc(remove, (v.weights * v.volume).sum(1))
    return np.where(abs(delta) > 1e-8, delta, 0.0), lost


def propose(fr, m, p, alt=False, *, tie_margin=TIE_MARGIN):
    v = evidence(fr, m, alt)
    series = detect(v, m)
    moves = []
    lost = []
    for tag in TESTS:
        if tag == "point":
            change, share = isolated(v, m, tie_margin=tie_margin)
        else:
            backup = {"kept": "keep", "same": "same"}.get(tag, "relative")
            change, share, fresh = renew(v, series.get(tag, series["three"]), backup)
            if tag == "three":
                typed = fresh
        moves.append(change)
        lost.append(share)
    changes = np.stack(moves)
    assert not changes[:, ~m].any()
    assert np.isfinite(changes).all()
    central = changes[TESTS.index("three")]
    combo = np.where(series["three"].length > 0, central, changes[-1])
    shifts = np.r_[0, changes.sum(1) * 0.5, central.sum(), combo.sum() * 0.5]
    levels = apply_level(fr, m, p, shifts)
    assert len(levels) == len(METHODS)
    return {
        "moves": changes,
        "lost": np.stack(lost),
        "streak": np.stack([s.length for s in series.values()]),
        "count": series["three"].n,
        "direction": series["three"].direction,
        "typed": typed,
        "mode": v.mode,
        "levels": levels,
        "shifts": shifts,
    }
