"""Validate changes after a dropped reference, matched by segment support and firm."""

import anchor_review
import archive
import basis
import frames
import labs
import numpy as np
import remainder as rm
import trial
from data import save


def reviews(bank, raw, key):
    count = np.zeros((3, 2), int)
    users = [set(), set(), set()]
    work = []
    prior = []
    changed = []
    for fr, m, p, g, y, z in trial.join(bank, key, raw, "remainder", rm.METHODS):
        if key == "dec" and fr.day.day < 8:
            continue
        a = z["flags"]
        for i, flag in enumerate(a):
            count[i] += [flag.sum(), (flag & g).sum()]
            users[i].update(fr.ids[flag & g].tolist())
        d = z["moves"][:, g]
        w = (y[g] - fr.base[g]).sum(1)
        b = (y[g] - p[g]).sum(1)
        # The per-firm comparisons are diagnostics; the business score uses the portfolio.
        work.append(abs(w - 2 * d[0]) - abs(w - 2 * d))
        prior.append(abs(b - d[0]) - abs(b - d))
        changed.append(abs(d - d[0]) > 1e-8)
    summary = {"units": count.tolist(), "users": [len(v) for v in users]}
    work, prior, changed = [np.hstack(v) for v in (work, prior, changed)]
    assert changed[1].sum() <= count[0, 1]
    for j, name in enumerate(rm.VARIANTS):
        u = changed[j]
        summary[name] = {
            "cases": int(u.sum()),
            "better": int((work[j, u] > 1e-8).sum()),
            "worse": int((work[j, u] < -1e-8).sum()),
            "workbench": float(work[j, u].sum()),
            "half": float(prior[j, u].sum()),
        }
    return summary


def run():
    with archive.workspace():
        bank = frames.load_bank()
        raw, fixed = basis.labels()
        samples = labs.assess(bank, raw, fixed, "remainder", rm.METHODS)
        summary = {}
        for key, s in zip(trial.KEYS, ("dec18", "sim4", "sim5"), strict=True):
            data = reviews(bank, raw, key)
            data["paired"] = anchor_review.increments(samples[s], rm.METHODS, "primary")
            summary[key] = data
            print(key, data["units"], data["one"], data["paired"]["one"])
        save(archive.OUT / "remainder_check.json", summary)


if __name__ == "__main__":
    run()
