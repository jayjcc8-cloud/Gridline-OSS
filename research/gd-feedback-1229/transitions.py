"""Changes that are visible before delivery. Timestamps are relative to the last usable meter day."""

from __future__ import annotations

import numpy as np
from levels import percentile


def calendar_reference(history, valid, kinds, weekdays, target_kinds, target_weekdays):
    """Shrink sparse weekday medians toward the broader day type, then the meter median."""
    value = np.where(valid, history, np.nan)
    fallback = percentile(value, 50)
    typical = np.zeros((len(value), len(target_kinds)))
    for code in np.unique(10 * target_kinds + target_weekdays):
        k, w = divmod(code, 10)
        group = valid & (kinds == k)
        dow = group & (weekdays == w)
        estimate = fallback
        for m, prior in ((group, 3.0), (dow, 2.0)):
            count = m.sum(1)
            mid = percentile(np.where(m, history, np.nan), 50)
            estimate = np.where(
                count,
                (np.nan_to_num(mid) * count + prior * estimate) / (count + prior),
                estimate,
            )
        typical[:, (10 * target_kinds + target_weekdays) == code] = estimate[:, None]
    return typical


def persistent(info, active, predicted):
    idx = np.where(active)[0]
    y = info.x[idx, :42, :].sum(2)
    valid = info.reg[idx, :42]
    k = info.kind[1:43]
    w = info.wd[1:43]
    today = (info.kind[0], info.wd[0])
    out = {
        name: np.zeros(len(predicted))
        for name in ("change", "days", "strength", "raw", "age", "move", "reference")
    }
    best = np.zeros(len(idx))
    for length in (3, 7, 14):
        prior = slice(length, length + 28)
        p_valid = valid[:, prior]
        sample = np.where(p_valid, y[:, prior], np.nan)
        level = percentile(sample, 75)
        enough = (p_valid.sum(1) >= 18) & (level >= 0.10)
        scale = np.where(enough, level, 1.0)
        # Old days use their own weekday location solely to estimate ordinary dispersion.
        loc = calendar_reference(
            y[:, prior],
            p_valid,
            k[prior],
            w[prior],
            np.r_[today[0], k[: length + 28]],
            np.r_[today[1], w[: length + 28]],
        )
        typical = np.nan_to_num(loc[:, 0])
        deviation = (y[:, : length + 28] - np.nan_to_num(loc[:, 1:])) / scale[:, None]
        use = valid[:, : length + 28]
        common = percentile(np.where(use & enough[:, None], deviation, np.nan).T, 50)
        de = np.where(use, deviation - np.nan_to_num(common).clip(-0.30, 0.30), np.nan)
        old = percentile(de[:, prior], 50)
        noise = 1.4826 * percentile(abs(de[:, prior] - old[:, None]), 50)
        limit = np.maximum(0.22, 1.75 * noise)
        delta = de[:, :length] - old[:, None]
        size = percentile(delta, 50)
        direction = np.sign(size)
        counts = use[:, :length].sum(1)
        votes = ((delta * direction[:, None]) > 0.45 * limit[:, None]).sum(1)
        ok = (
            enough
            & (counts >= max(3, np.ceil(0.7 * length)))
            & (votes >= 0.75 * counts)
        )
        ok &= use[:, :2].any(1) & (abs(size) > limit)
        strength = (abs(size) / limit) * np.sqrt(counts)
        # When the target weekday usually shuts down, shrink any positive carry-over.
        weekday_factor = np.where(
            size > 0, np.minimum(1.0, typical / (0.45 * scale)), 1.0
        )
        movement = np.nan_to_num(size * scale * weekday_factor)
        target = np.maximum(0.0, typical + movement)
        uncovered = direction * (target - predicted[idx])
        amount = direction * np.minimum(np.maximum(0, uncovered), np.abs(movement))
        take = ok & (strength > best)
        best[take] = strength[take]
        for name, data in (
            ("change", amount),
            ("days", np.full(len(y), length)),
            ("strength", strength),
            ("age", use.argmax(1)),
            ("move", movement),
            ("reference", typical),
        ):
            out[name][idx[take]] = data[take]
        if length == 3:
            med = percentile(sample, 50)
            simple = (
                enough
                & (med > 0.10)
                & valid[:, :3].all(1)
                & (
                    ((y[:, :3] > 1.15 * med[:, None]).all(1))
                    | ((y[:, :3] < 0.85 * med[:, None]).all(1))
                )
            )
            out["raw"][idx] = np.where(
                simple, np.median(y[:, :3], axis=1) - predicted[idx], 0.0
            )
    assert all(np.isfinite(v).all() and not v[~active].any() for v in out.values())
    return out
