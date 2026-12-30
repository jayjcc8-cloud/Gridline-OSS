"""Dated follow-up hypotheses from the observed failures. No target matching is possible here."""

from __future__ import annotations

import numpy as np
from boundary import end_day, recurring
from candidates import MEASURES
from data import DAY
from levels import LevelPanel
from predict_total import CORE, MAX_LEVEL, Window

NAMES = (
    "ensemble",
    "joint",
    "change_joint",
    "split",
    "week",
    "edge",
    "half",
    "timed",
    "minus2",
    "eve",
    "split_edge",
    "priority",
)


def shortlist(fr, z):
    v = LevelPanel(fr)
    np.testing.assert_array_equal(v.idx, z["complete_idx"])
    np.testing.assert_array_equal(v.means, z["complete_means"])
    usable = v.ok & np.array([not end_day(fr.end - i * DAY) for i in range(42)])
    counts = np.stack([(usable & (v.state == c)).sum(1) for c in range(3)], 1)
    permitted = counts >= 2
    p = z["complete_p"].copy()
    for j in (0, 2):
        p[:, 1] += np.where(permitted[:, j], 0.0, p[:, j])
        p[:, j] *= permitted[:, j]
    expected = (p * v.means).sum(1)
    score = (abs(v.means - expected[:, None]) * p).sum(1)
    # Require a recent meter reading. Holidays can all be valid but excluded from regular-day bands.
    fresh = np.isfinite(fr.x[-3:, v.idx]).all(-1).any(0)
    recent_regular = (v.f.kind[1:43] < 4).cumsum()[v.first] <= 3
    eligible = (
        fresh
        & recent_regular
        & (permitted[:, 0] | permitted[:, 2])
        & (fr.base[v.idx].sum(1) > 1e-8)
    )
    assert eligible.sum() >= 20 and np.isfinite(score).all()
    order = np.argsort(-np.where(eligible, score, -np.inf), kind="stable")[:20]
    return {
        "new_index": v.idx[order],
        "new_counts": counts[order],
        "new_scores": score[order],
        "new_prob": z["complete_p"][order],
        "new_mu": expected[order],
        "new_last": v.recent[order],
        "new_age": v.first[order],
        "new_unit": v.unit[order],
        "new_means": v.means[order],
    }


def budget(win, mask, work):
    if not mask.any():
        return 0.0
    values = win.pair(mask)
    values["kernel"] = win.kernel(mask)
    return 0.5 * (work[mask].sum() + sum(values[k].sum() for k in CORE) / len(CORE))


def predict_follow(fr, z, model, bank):
    a = z["mask"]
    work = fr.base.sum(1)
    raw = fr.base[a].sum(0)
    size = raw.sum()
    assert (raw > 0).all() and not (a & fr.lock).any()
    ratios = {k: z["ratios"][MEASURES.index(k)] for k in NAMES[:3]}
    old = ratios["joint"]
    level = float(ratios["ensemble"].mean())
    np.testing.assert_allclose(old @ raw, size * level, atol=1e-8, rtol=0)
    cap = []

    def adjust(name, amount):
        proposed = amount / size
        if abs(proposed - 1) > MAX_LEVEL + 1e-12:
            cap.append(name)
        return old * (float(np.clip(proposed, 1 - MAX_LEVEL, 1 + MAX_LEVEL)) / level)

    win = Window(fr, fr.fc, model)
    for tag, minimum in [("split", 3), ("week", 7)]:
        chosen = a & (abs(z["change"]) > 1e-9) & (z["days"] >= minimum)
        if not chosen.any():
            ratios[tag] = old
            continue
        other = budget(win, a & ~chosen, work)
        group = work[chosen] * level + 0.5 * z["change"][chosen]
        assert group.min() >= -1e-7
        ratios[tag] = adjust(tag, other + group.sum())
    extra = shortlist(fr, z)
    j = extra["new_index"]
    ratios["priority"] = adjust(
        "priority", size * level + np.sum(extra["new_mu"] - level * work[j])
    )
    for k in ("edge", "half", "timed", "minus2", "eve"):
        ratios[k] = old
    ratios["split_edge"] = ratios["split"]
    if end_day(fr.day) or end_day(fr.day + DAY):
        effect = recurring(fr, z, bank)
        extra.update(effect)
        increment = effect["increment"]
        amount = increment.sum()
        if end_day(fr.day):
            ratios["edge"] = adjust("edge", size * level + amount)
            ratios["half"] = adjust("half", size * level + 0.5 * amount)
            ratios["minus2"] = adjust(
                "minus2", size * level + np.sort(increment)[:-2].sum()
            )
            ratios["split_edge"] = adjust("split_edge", ratios["split"] @ raw + amount)
            applied = max(0.0, (ratios["edge"] - old) @ raw)
            if amount > 0 and applied > 0:
                expected = old * raw + effect["impulse"] * (applied / amount)
                guard = (expected / raw).clip(0.45, 1.55)
                ratios["timed"] = guard * ((ratios["edge"] @ raw) / (guard @ raw))
            else:
                ratios["timed"] = ratios["edge"]
        else:
            ratios["eve"] = adjust("eve", size * level + amount)
    w = np.stack([ratios[k] for k in NAMES])
    assert (w > 0).all() and np.isfinite(w).all()
    assert (abs(w @ raw / size - 1) <= MAX_LEVEL + 1e-10).all()
    assert abs((ratios["edge"] - ratios["timed"]) @ raw) < 1e-8
    if not end_day(fr.day):
        assert all(
            np.array_equal(ratios[q], old) for q in ("edge", "half", "timed", "minus2")
        )
    return dict(**extra, weights=w), cap
