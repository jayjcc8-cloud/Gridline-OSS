"""Retrospective latency and seven-day actionability. Never expose subsequent flags at issuance."""

from collections import Counter, deque
from dataclasses import dataclass

import anchor_review
import archive
import basis
import frames
import labs
import numpy as np
import trial
import watchlist as wl
from data import DAY, save
from inputs_local import read


@dataclass
class Status:
    day: object
    tag: set
    used: set
    removed: set
    frame: object
    pos: dict


def state(fr, z):
    masks = np.unpackbits(z["flags"], axis=2, count=len(fr.x)).astype(bool)
    dates = np.array([fr.end - i * DAY for i in range(len(fr.x))])
    groups = [wl.entries(fr.ids, dates, z["kind"], wl.indexes(a)) for a in masks]
    assert groups[2] <= groups[0] & groups[1]
    assert np.array_equal(wl.indexes(masks[2]), z["actual"])
    return Status(fr.day, *groups, fr, {u: i for i, u in enumerate(fr.ids)})


def available(row, firm, day, record):
    j = (row.frame.end - day).days
    return (
        firm in row.pos
        and 0 <= j < len(row.frame.x)
        and np.array_equal(row.frame.x[-1 - j, row.pos[firm]], record)
    )


def lookback(window, z):
    current = window[-1]
    previous = window[:-1]
    assert current.day - previous[0].day == 7 * DAY
    ever = set().union(*(q.removed for q in previous))
    seen = set().union(*(q.used for q in previous))
    fr = current.frame
    assert (z["third"] >= 0).all() and (z["third"] < z["actual"][1]).all()
    results = []
    for (i, j), age in zip(z["actual"].T, z["third"], strict=True):
        u = str(fr.ids[i])
        old, confirmation = (fr.end - int(k) * DAY for k in (j, age))
        pair = u, old, str(z["kind"][j])
        assert pair in current.removed
        if pair in ever:
            continue
        lead = 0
        for earlier in reversed(previous):
            if pair not in earlier.tag:
                break
            lead += 1
        prior_use = pair in seen
        rec = fr.x[-1 - age, i]
        assert np.isfinite(rec).all()
        first = next(
            k.frame.t.date() for k in window if available(k, u, confirmation, rec)
        )
        assert confirmation <= first <= fr.t.date()
        results.append(
            [
                lead,
                int(prior_use),
                int(first == previous[0].frame.t.date()),
                (first - confirmation).days,
                (fr.t.date() - first).days,
                (fr.t.date() - confirmation).days,
            ]
        )
    assert len(results) == len(current.removed - ever)
    return results


def forward(window):
    now = window[7]
    assert window[-1].day - window[0].day == 14 * DAY
    tagged = set().union(*(t.tag for t in window[:7]))
    seen = set().union(*(t.used for t in window[:7]))
    novel = now.tag - now.used - tagged
    later = set().union(*(t.removed for t in window[8:]))
    stable = set()
    keep = novel.copy()
    for t in window[8:]:
        keep &= t.tag
        stable |= keep & t.removed
    assert stable <= novel & later
    return np.array(
        [[len(s), len(s & later), len(s & stable)] for s in (novel, novel & seen)]
    )


def summarize(buf):
    a = np.asarray(buf)
    ok = a[:, 2] == 0
    return {
        "fresh": len(a),
        "ahead": int((a[:, 0] > 0).sum()),
        "used_before": int(a[:, 1].sum()),
        "used_and_ahead": int(((a[:, 0] > 0) & (a[:, 1] > 0)).sum()),
        "distribution": np.bincount(a[:, 0], minlength=8).tolist(),
        "exact": int(ok.sum()),
        "left": int((~ok).sum()),
        "same_issue": int((ok & (a[:, 4] == 0)).sum()),
        "days": np.quantile(a[ok, 3:], [0.1, 0.5, 0.9], axis=0).tolist(),
        "sums": a[ok, 3:].sum(0).tolist(),
    }


def review(bank, raw, key):
    past = deque(maxlen=15)
    all_events = Counter()
    timing = []
    ahead = []
    warm = all_warm = 0
    statuses = []
    movements = []
    for fr, m, p, g, y, z in trial.join(bank, key, raw, "watchlist", wl.METHODS):
        if past and fr.day - past[-1].day != DAY:
            past.clear()
        row = state(fr, z)
        past.append(row)
        if key == "dec" and fr.day.day < 8:
            continue
        all_events.update(row.removed)
        statuses.append(z["counts"])
        movements.append(z["changed"])
        if len(past) >= 8:
            window = list(past)[-8:]
            warm += 1
            all_warm += len(row.removed)
            timing.extend(lookback(window, z))
        if len(past) == 15:
            ahead.append(forward(list(past)))
    ref = read(archive.OUT / "diagnostics.json")[key]["timing"]
    assert (
        sum(all_events.values()) == ref["references"]
        and len(all_events) == ref["distinct"]
    )
    assert sum(a > 1 for a in all_events.values()) == ref["repeated"]
    a = summarize(timing)
    assert sum(a["sums"][:2]) == a["sums"][2] and a["left"] + a["exact"] == a["fresh"]
    return {
        "days": len(statuses),
        "eligible_days": warm,
        "eligible_uses": all_warm,
        "window": a,
        "full_days": len(ahead),
        "forward": np.sum(ahead, axis=0).tolist(),
        "reselected": np.sum(statuses, axis=0).tolist(),
        "changed": np.sum(movements, axis=0).tolist(),
    }


def run():
    with archive.workspace():
        bank = frames.load_bank()
        raw, fixed = basis.labels()
        samples = labs.assess(bank, raw, fixed, "watchlist", wl.METHODS)
        report = {}
        for key, s in zip(trial.KEYS, ("dec18", "sim4", "sim5"), strict=True):
            d = review(bank, raw, key)
            print(key, d)
            d["paired"] = anchor_review.increments(samples[s], wl.METHODS, "primary")
            report[key] = d
        save(archive.OUT / "watch_check.json", report)


if __name__ == "__main__":
    run()
