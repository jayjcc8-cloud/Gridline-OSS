"""Evaluate expiry decisions first against individual references, then against portfolio outcomes."""

from collections import defaultdict

import archive
import basis
import expiry
import explain
import frames
import labs
import numpy as np
import trial
from data import save
from inputs_local import read
from weights_view import evidence


def stats(rows):
    q = np.array(rows)
    (
        eligible,
        expired,
        requested,
        seen,
        correct,
        better,
        worse,
        base_error,
        new_error,
        net,
        request,
        has_pre,
        forecastable,
        remaining,
        loss0,
        loss1,
    ) = q.sum(0)
    match = np.abs(q[:, 9]) > 1e-8
    return {
        "alert": int(eligible),
        "expired": int(expired),
        "changed": int(requested),
        "scored": int(seen),
        "direction": int(correct),
        "better": int(better),
        "worse": int(worse),
        "reference_mae_mwh": float(base_error / max(1, seen)),
        "saved_mwh": float(base_error - new_error),
        "before_abs": float(base_error),
        "after_abs": float(new_error),
        "net": float(net),
        "shift": float(request),
        "stale_with_signal": int(has_pre),
        "eligible": int(forecastable),
        "rest": float(remaining),
        "opposed": int(((q[:, 9] * q[:, 13] < 0) & match).sum()),
        "direct_half_saved": float(loss0 - loss1),
    }


def review(bank, raw, key):
    entries = defaultdict(list)
    why = []
    if key == "dec":
        names = explain.names()
        leader = read(archive.PREV / "exposure.json")["positive"][0]["name"]
        code = next(u for u, v in names.items() if v == leader)
    active = 0
    for fr, m, p, g, y, z in trial.join(bank, key, raw, "expiry", expiry.METHODS):
        if key == "dec" and fr.day.day < 8:
            continue
        active += int(m.sum())
        obs = y.sum(1)
        orig = fr.base.sum(1)
        err = obs - orig
        assigned = obs - p.sum(1)

        def collect(
            tag, delta, lost, alert, group, *, m=m, g=g, err=err, assigned=assigned
        ):
            expired = (lost > 1e-9) & alert
            hit = (abs(delta) > 1e-8) & group
            scored = hit & g
            assert np.all(m[hit])
            ch = delta[scored]
            e = err[scored]
            dif = abs(e) - abs(e - ch)
            v = assigned[scored]
            entries[tag].append(
                [
                    int((alert & group).sum()),
                    int((expired & group).sum()),
                    int(hit.sum()),
                    int(scored.sum()),
                    int((e * ch > 0).sum()),
                    int((dif > 1e-8).sum()),
                    int((dif < -1e-8).sum()),
                    abs(e).sum(),
                    abs(e - ch).sum(),
                    v.sum(),
                    ch.sum() * 0.5,
                    int((expired & group & g).sum()),
                    int((alert & group & g).sum()),
                    assigned[g & ~hit].sum(),
                    abs(v).sum(),
                    abs(v - ch * 0.5).sum(),
                ]
            )

        for i, tag in enumerate(expiry.TESTS):
            delta = z["moves"][i]
            share = z["lost"][i]
            alert = (
                z["streak"][i if i < 5 else 1] > 0 if tag != "point" else share > 1e-9
            )
            collect(tag, delta, share, alert, m)
            if tag != "three":
                continue
            for sub, subgroup in {
                "old_only": share > 1 - 1e-9,
                "mixed": (share > 1e-9) & (share < 1 - 1e-9),
                "no_old": share <= 1e-9,
                "fresh": z["typed"],
                "no_same": ~z["typed"],
                "up": z["direction"] > 0,
                "down": z["direction"] < 0,
                "weighted": z["mode"] == "weighted",
                "fallback": z["mode"] != "weighted",
                "gap": z["streak"][1] > z["count"],
                "only3": z["count"] == 3,
                "seven": z["count"] >= 7,
                "two_only": (z["streak"][0] > 0) & ~alert,
            }.items():
                if sub == "two_only":
                    collect(
                        sub, z["moves"][0], z["lost"][0], z["streak"][0] > 0, subgroup
                    )
                else:
                    collect(sub, delta, share, alert, subgroup)
        if key == "dec":
            i = np.flatnonzero(fr.ids == code)[0]
            v = evidence(fr, m)
            days = np.flatnonzero(v.weights[i].sum(1) > 0)
            why.append(
                {
                    "day": str(fr.day),
                    "through": str(fr.end),
                    "days": [str(v.dates[j]) for j in days],
                    "observations": int(z["count"][i]),
                    "eligibility": bool(m[i]),
                    "usable": bool(g[i]),
                    "mode": str(z["mode"][i]),
                    "expired_fraction": float(z["lost"][1, i]),
                    "base": float(orig[i]),
                    "updated": float(orig[i] + z["moves"][1, i]),
                    "applied_half": float(0.5 * z["moves"][1, i]),
                    "actual": float(obs[i]) if g[i] else None,
                    "book_adjust": float((z["levels"][2] - 1) * p[m].sum()),
                    "book_gap": float(assigned[g].sum()),
                }
            )
    out = {k: stats(v) for k, v in entries.items()}
    assert (
        out["old_only"]["changed"] + out["mixed"]["changed"] == out["three"]["changed"]
    )
    assert (
        out["weighted"]["scored"] + out["fallback"]["scored"] == out["three"]["scored"]
    )
    return {"active": active, "stats": out, "example": why}


def run(issue=True):
    with archive.workspace():
        bank = frames.load_bank()
        if issue:
            labs.issue(bank, "expiry", expiry.METHODS, expiry.propose)
        raw, fixed = basis.labels()
        labs.assess(bank, raw, fixed, "expiry", expiry.METHODS)
        rows = {k: review(bank, raw, k) for k in trial.KEYS}
        save(archive.OUT / "retired.json", rows)


if __name__ == "__main__":
    run()
