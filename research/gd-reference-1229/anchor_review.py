"""Measure warning onset, misses and same-cohort load impacts after all proposals are issued."""

import anchor_test as at
import archive
import basis
import collective
import collective_review as cr
import event_review as ev
import frames
import labs
import numpy as np
import trial
from data import save
from inputs_local import read
from metrics import block_weights


def increments(rows, methods, ref="hour"):
    y = np.stack([r["actual"] for r in rows])
    p = np.stack([r["p"] for r in rows])
    h = abs(p - y[:, None, :]).sum(2)
    a = y.sum(1)
    w = block_weights([r["day"] for r in rows])
    i = methods.index(ref)
    out = {}
    for k in methods:
        gain = h[:, i] - h[:, methods.index(k)]
        best = np.argsort(-gain, kind="stable")[2:]
        out[k] = {
            "pp": float(100 * gain.sum() / a.sum()),
            "without_two_pp": float(100 * gain[best].sum() / a[best].sum()),
            "interval_pp": np.quantile(
                100 * (w @ gain) / (w @ a), [0.025, 0.975]
            ).tolist(),
            "wins": int((gain > 1e-8).sum()),
            "losses": int((gain < -1e-8).sum()),
        }
    return out


def warning(rows, pred):
    dates = [str(r["date"]) for r in rows]
    truth = np.array([r["truth"] for r in rows])
    book = np.array([r["shortage"] for r in rows])
    ref = np.array([r["values"][2] for r in rows])
    data = [
        dict(r, values=np.r_[r["values"][:2], v])
        for r, v in zip(rows, pred, strict=True)
    ]
    h = cr.hits(dates, truth, pred, ref=ref)
    t, b, p = cr.classes(truth), cr.classes(ref), cr.classes(pred)
    miss = (t == 1) & (b == 0)
    added = (p != 0) & (b == 0)
    h.update(
        up_recovered=int(((p == 1) & miss).sum()),
        up_lost=int(((p != 1) & (b == 1) & (t == 1)).sum()),
        added=int(added.sum()),
        added_agree=int((added & (p * book > 0)).sum()),
    )
    out = {"all": h}
    for label, shared in (("main", False), ("same", True)):
        g = ev.assess(data, shared)["groups"]
        out[label] = {k: v["corrected"] for k, v in g.items()}
        if not shared:
            assert sum(z["hit"] for z in out[label].values()) == h["hit"]
    return out


def review(bank, raw, key):
    rows, pred, cases = [], [], []
    for fr, m, p, g, y, z in trial.join(bank, key, raw, "anchor", at.METHODS):
        if key == "dec" and fr.day.day < 8:
            continue
        features = collective.issued("collective", fr, m, p)
        t = collective.issued("temperature", fr, m, p)
        r = ev.observation(fr, p, g, y, features, t["weather"])
        if not r:
            continue
        b = r["values"][0]
        v = (b + z["net"]) / 2
        assert abs(v[0] - r["values"][2]) < 1e-10
        rows.append(r)
        pred.append(v)
        if key == "dec":
            cases.append(
                {
                    "day": str(fr.day),
                    "through": str(fr.end),
                    "count": z["count"].tolist(),
                    "history": z["signals"].tolist(),
                    "estimates": v.tolist(),
                    "truth": float(r["truth"]),
                }
            )
    by = {k: warning(rows, v) for k, v in zip(at.TESTS, np.stack(pred).T, strict=True)}
    old = read(archive.OUT / "events.json")[key]["full"]["groups"]
    assert by["hour"]["main"] == {k: x["corrected"] for k, x in old.items()}
    return {"methods": by, "details": cases}


def run():
    with archive.workspace():
        bank = frames.load_bank()
        raw, fixed = basis.labels()
        scores = labs.assess(bank, raw, fixed, "anchor", at.METHODS)
        report = {}
        for key, sample in zip(trial.KEYS, ("dec18", "sim4", "sim5"), strict=True):
            q = review(bank, raw, key)
            q["paired"] = increments(scores[sample], at.METHODS)
            report[key] = q
            for k, r in q["methods"].items():
                h = r["all"]
                g = r["main"]["onset"]
                print(
                    key,
                    k,
                    *[
                        h[x]
                        for x in ("hit", "false", "reverse", "up_recovered", "up_lost")
                    ],
                    g["up_hit"],
                    g["down_hit"],
                    round(h["mae"] * 100, 2),
                    round(q["paired"][k]["pp"], 4),
                )
        report["training"] = read(archive.WORK / "anchor/fit.json")
        save(archive.OUT / "anchor_check.json", report)


if __name__ == "__main__":
    run()
