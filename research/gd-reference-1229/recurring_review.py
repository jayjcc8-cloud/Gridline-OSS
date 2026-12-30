"""Compare the apparent group benefit with the actual paired portfolio impact."""

import anchor_review
import archive
import basis
import collective
import collective_review as cr
import cool_review
import event_review as ev
import frames
import labs
import numpy as np
import recurring as rc
import thermal_review
import trial
from data import digest, save
from inputs_local import read


def review(bank, raw, key, rows):
    proof = []
    details = []
    warnings = []
    for fr, m, p, g, y, z in trial.join(bank, key, raw, "recurring", rc.METHODS):
        proof.append(str(z["proof"]))
        if key == "dec" and fr.day.day < 8:
            continue
        assert 0 <= int(z["n"]) <= 7 and (
            not str(z["last"]) or str(z["last"]) <= str(fr.end)
        )
        if int(z["n"]) < 4:
            assert not z["moves"].any()
        r = rows[len(details)]
        assert r["day"] == str(fr.day)
        pop = collective.issued("collective", fr, m, p)
        t = collective.issued("temperature", fr, m, p)
        row = ev.observation(fr, p, g, y, pop, t["weather"])
        miss = False
        if row:
            assert abs(z["calls"][0] - row["values"][2]) < 1e-10
            flags = cr.classes([row["truth"], z["calls"][0]])
            miss = bool(flags[0] == 1 and flags[1] == 0)
            warnings.append(dict(row, calls=z["calls"]))
        residual = (y[g] - p[g]).sum(1)
        d = z["moves"][g]
        hit = d * residual > 0
        assert abs(z["moves"].sum() - z["parts"].sum()) < 1e-7
        xi = rc.METHODS.index("hour")
        xj = rc.METHODS.index("repeat")
        err = r["actual"] - r["p"][[xi, xj]]
        shift = float((err[0] - err[1]).sum())
        gain = float(abs(err[0]).sum() - abs(err[1]).sum())
        detail = {
            "day": str(fr.day),
            "last": str(z["last"]),
            "n": int(z["n"]),
            "miss": miss,
            "before": float(err[0].sum()),
            "applied": shift,
            "gain": gain,
            "proposed": z["parts"].tolist(),
            "counts": [int(a.sum()) for a in (d > 0, d < 0, hit)],
            "group_gain": float((abs(residual) - abs(residual - d)).sum()),
            "marked_gap": float(residual[d != 0].sum()),
        }
        details.append(detail)
    assert (
        digest(d=np.array(proof)) == read(archive.OUT / "origins.json")[key]["receipt"]
    )
    pred = np.array([r["calls"] for r in warnings])
    info = {
        k: thermal_review.alert(warnings, x, "hour")
        for k, x in zip(("hour", *rc.TESTS), pred.T, strict=True)
    }
    paired = anchor_review.increments(rows, rc.METHODS)
    for tag, k in (("primary", "primary_repeat"), ("hour_blend", "blend_repeat")):
        paired[k] = anchor_review.increments(rows, [*rc.METHODS], tag)[k]
    x = np.stack([r["p"] for r in rows])
    y = np.stack([r["actual"] for r in rows])
    subset = {}
    miss = np.array([r["miss"] for r in details])
    for k, g in (("all", np.ones(len(x), bool)), ("miss", miss), ("other", ~miss)):
        q = cool_review.component(
            x[g], y[g], rc.METHODS.index("hour"), rc.METHODS.index("repeat")
        )
        selected = [r for r, b in zip(details, g, strict=True) if b]
        for col in ("counts", "proposed", "group_gain", "marked_gap"):
            q[col] = np.sum([r[col] for r in selected], axis=0).tolist()
        assert abs(q["gain"] - sum(r["gain"] for r in selected)) < 1e-7
        subset[k] = q
    print(key, subset["all"], subset["miss"], flush=True)
    return {
        "warnings": info,
        "paired": paired,
        "subsets": subset,
        "days": details if key == "dec" else [],
    }


def run():
    with archive.workspace():
        bank = frames.load_bank()
        raw, fixed = basis.labels()
        samples = labs.assess(bank, raw, fixed, "recurring", rc.METHODS)
        info = {
            k: review(bank, raw, k, samples[s])
            for k, s in zip(trial.KEYS, ("dec18", "sim4", "sim5"), strict=True)
        }
        save(archive.OUT / "recurring_check.json", info)


if __name__ == "__main__":
    run()
