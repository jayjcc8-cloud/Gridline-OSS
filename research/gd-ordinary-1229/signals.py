"""Dated company observations for a portfolio-only level adjustment. No target information."""

from collections import deque

import numpy as np
from data import DAY, dates, known_day_type
from levels import percentile
from predict_total import MAX_LEVEL


def is_last(day):
    return (day + DAY).day == 1


def daily(fr):
    ds = dates(fr.day - 56 * DAY, fr.end)[::-1]
    regular = [
        not is_last(d) and known_day_type(d, fr.t) in ("工", "一", "六", "日")
        for d in ds
    ]
    x = fr.x[::-1].sum(2).T
    x[:, ~np.asarray(regular)] = np.nan
    return x


def rank(score, k=20):
    idx = np.argsort(-score, kind="stable")[:k]
    take = np.zeros(len(score), bool)
    take[idx] = np.isfinite(score[idx])
    return take


def statistics(x):
    old = x[:, :28]
    obs = np.isfinite(old)
    n = obs.sum(1)
    mean = np.nansum(old, 1) / np.maximum(n, 1)
    std = (np.nansum((old - mean[:, None]) ** 2, 1) / np.maximum(n, 1)) ** 0.5
    recent = np.median(x[:, :3], 1)
    reference = x[:, 3:31]
    jump = recent - percentile(reference, 50)
    return {
        "size": np.where(n >= 18, mean, np.nan),
        "volatility": np.where(n >= 18, std, np.nan),
        "rise": np.where(np.isfinite(reference).sum(1) >= 18, jump, np.nan),
    }


class Ledger:
    """Compute prior gaps against the current vintage only, never later labels."""

    def __init__(self):
        self.records = deque(maxlen=28)

    def update(self, fr, p):
        count = np.zeros(len(p), int)
        prev = np.zeros(len(p))
        used = []
        for d, ids, old in self.records:
            assert d < fr.day
            if not 0 <= (fr.end - d).days < 14:
                continue
            j = 56 + (d - fr.day).days
            assert 0 <= j < len(fr.x)
            _, a, b = np.intersect1d(
                ids, fr.ids, assume_unique=True, return_indices=True
            )
            y = fr.x[j, b].sum(1)
            ok = np.isfinite(y)
            count[b[ok]] += 1
            prev[b[ok]] += y[ok] - old[a[ok]]
            used.append(str(d))
        if not is_last(fr.day):
            self.records.append((fr.day, fr.ids, p))
        return np.where(count >= 3, prev / np.maximum(count, 1), np.nan), used


def steps(x, p, active):
    # Longest sustained change, including the first three complete observations.
    n = len(p)
    change = np.zeros(n)
    days = np.zeros(n, dtype=int)
    latest = active & np.isfinite(x[:, :3]).all(1)
    for length in range(3, 15):
        old = x[:, length : length + 28]
        new = x[:, :length]
        v = np.isfinite(new).sum(1)
        enough = latest & (np.isfinite(old).sum(1) >= 18) & (v >= 0.8 * length)
        upper = np.max(old, 1, initial=-np.inf, where=np.isfinite(old))
        lower = np.min(old, 1, initial=np.inf, where=np.isfinite(old))
        up = (new > upper[:, None] + 1e-8).sum(1) >= 0.9 * v
        down = (new < lower[:, None] - 1e-8).sum(1) >= 0.9 * v
        take = enough & (up | down)
        if not take.any():
            continue
        s = np.where(up[take], 1.0, -1.0)
        target = np.maximum(0, percentile(new[take], 50))
        change[take] = s * np.maximum(0, s * (target - p[take]))
        days[take] = length
    return change, days


FIRST_ROUND = (
    "joint",
    "step",
    "full",
    "up",
    "down",
    "ex_max",
    "size",
    "volatility",
    "rise",
    "lag20",
    "lag_all",
    "up1pct",
)


def propose(fr, active, pred, ledger):
    p = pred.sum(1)
    x = daily(fr)
    stats = statistics(x)
    prev, used = ledger.update(fr, p)
    group = {k: rank(v) for k, v in stats.items()}
    group["lag20"] = rank(np.where(prev > 0, prev, np.nan))
    move, days = steps(x, p, active)
    half = move * 0.5
    tail = half.copy()
    tail[np.argmax(abs(half))] = 0
    early = np.nan_to_num(np.median(x[:, :3], 1) - p) * active
    lag = np.nan_to_num(prev) * active
    shift = {
        "joint": 0.0,
        "step": half.sum(),
        "full": move.sum(),
        "up": half.clip(0).sum(),
        "down": half.clip(max=0).sum(),
        "ex_max": tail.sum(),
    }
    for tag in stats:
        shift[tag] = early[group[tag]].sum() * 0.5
    shift.update(
        lag20=lag[group["lag20"]].sum() * 0.5,
        lag_all=lag.sum() * 0.5,
        up1pct=0.01 * p[active].sum(),
    )
    assert (
        tuple(shift) == FIRST_ROUND
        and np.isfinite(move).all()
        and not move[~active].any()
    )
    return np.array(list(shift.values())), dict(**group, move=move, days=days), used


def apply_level(fr, m, pred, shift):
    assert not (fr.lock & m).any() and np.array_equal(pred[~m], fr.base[~m])
    raw = fr.base[m].sum()
    den = pred[m].sum()
    assert den > 0 and raw > 0 and abs(den / raw - 1) < MAX_LEVEL + 1e-9
    qty = np.clip(den + shift, raw * (1 - MAX_LEVEL), raw * (1 + MAX_LEVEL))
    changed = qty / den
    assert (
        np.isfinite(changed).all()
        and (changed > 0).all()
        and abs(changed[0] - 1) < 1e-10
    )
    changed[0] = 1.0
    assert abs(changed * den / raw - 1).max() <= MAX_LEVEL + 1e-10
    return changed
