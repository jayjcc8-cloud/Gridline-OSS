"""Only after issuance compare real consecutive-day outcomes, keeping the as-issued denominator separate."""

import anchor_review
import archive
import basis
import collective
import collective_review as cr
import frames
import labs
import numpy as np
import population as pp
import relative as rel
import trial
from data import DAY, digest, save
from inputs_local import read


def cases(bank, key, raw):
    out = []
    old = None
    for fr, m, p, g, y, z in trial.join(bank, key, raw, "relative", rel.METHODS):
        if key == "dec" and fr.day.day < 8:
            continue
        pop = collective.issued("collective", fr, m, p)
        use = pop["eligible"]
        now = (fr.day, fr.ids[use], y[use].sum(1), p[use].sum(1))
        last, old = old, now
        if not z["available"] or not last:
            continue
        assert last[0] + DAY == fr.day
        ids, i, j = np.intersect1d(
            last[1], now[1], assume_unique=True, return_indices=True
        )
        assert len(ids) == int(z["n"]) and digest(ids=ids) == str(z["cohort"])
        assert all(d <= str(fr.end) for d in z["ref"]) and len(z["ref"]) <= 4
        assert abs(pp.votes(now[3][j], last[3][i]).mean() - z["pred"][0]) < 1e-10
        a, b = last[2][i], now[2][j]
        ok = np.isfinite(a) & np.isfinite(b)
        if ok.sum() < pp.MIN_COHORT:
            continue
        v = pp.votes(b[ok], a[ok])
        truth = float(v.mean())
        gap = int((~ok).sum())
        lo, hi = (v.sum() - gap) / len(ids), (v.sum() + gap) / len(ids)
        obs = float((b[ok] - a[ok]).sum())
        out.append(
            {
                "date": str(fr.day),
                "through": str(fr.end),
                "n": int(ok.sum()),
                "before": len(ids),
                "missing": gap,
                "stable": bool(cr.classes(lo) == cr.classes(hi)),
                "bounds": [float(lo), float(hi)],
                "actual": truth,
                "up": int((v > 0).sum()),
                "down": int((v < 0).sum()),
                "type": z["pair"].tolist(),
                "same": bool(z["pair"][0] == z["pair"][1]),
                "n_prior": len(z["ref"]),
                "net_mwh": obs,
                "pred": z["pred"].tolist(),
                "proposed": float(z["amount"]),
            }
        )
    return out


def scores(rows, width=pp.WIDTH):
    if not rows:
        return {"n": 0}
    days = [r["date"] for r in rows]
    pred = np.array([r["pred"] for r in rows])
    actual = np.array([r["actual"] for r in rows])
    delta = np.array([r["net_mwh"] for r in rows])
    bounds = cr.classes(np.array([r["bounds"] for r in rows]), width)
    stable = bounds[:, 0] == bounds[:, 1]
    truth = cr.classes(actual, width)
    result = {
        "n": len(rows),
        "observed": sum(r["n"] for r in rows),
        "possible": sum(r["before"] for r in rows),
        "stable": int(stable.sum()),
        "unresolved": [d for d, s in zip(days, stable, strict=True) if not s],
        "same_net": int((truth * delta > 0).sum()),
        "history": sum(r["n_prior"] >= 3 for r in rows),
        "methods": {},
    }
    for tag, q in zip(rel.TESTS, pred.T, strict=True):
        alarm = cr.classes(q, width)
        correct = (truth == alarm) & (alarm != 0)
        h = cr.hits(days, actual, q, width, ref=pred[:, 0])
        h["aligned"] = int((alarm * delta > 0).sum())
        h["hit_stable"] = int((stable & correct).sum())
        h["could_hit"] = int(
            ((alarm != 0) & (alarm >= bounds[:, 0]) & (alarm <= bounds[:, 1])).sum()
        )
        assert h["hit_stable"] <= h["hit"] <= h["could_hit"]
        result["methods"][tag] = h
    return result


def review(bank, raw, key, batch):
    rows = cases(bank, key, raw)
    prior = read(archive.OUT / "origins.json")[key]
    assert len(rows) == prior["adjacent"]
    partitions = {
        "all": rows,
        "same": [r for r in rows if r["same"]],
        "different": [r for r in rows if not r["same"]],
    }
    report = {k: scores(a) for k, a in partitions.items()}
    report["stable_only"] = scores([r for r in rows if r["stable"]])
    report["looser"] = scores(rows, 0.05)
    report["stricter"] = scores(rows, 0.15)
    report["paired"] = anchor_review.increments(batch, rel.METHODS)
    if key == "dec":
        report["dates"] = rows
        by = {r["date"]: r for r in rows}
        for obs in prior["adjacent_cases"]:
            r = by[obs["day"]]
            assert r["n"] == obs["n"] and abs(r["actual"] - obs["direct"]) < 1e-10
            assert abs(r["net_mwh"] - obs["delta_mwh"]) < 1e-7
    for tag in partitions:
        h = report[tag]
        print(
            key,
            tag,
            h["n"],
            [
                (k, r["actual"], r["hit"], r["false"], r["reverse"])
                for k, r in h["methods"].items()
            ],
        )
    return report


def run():
    with archive.workspace():
        bank = frames.load_bank()
        raw, fixed = basis.labels()
        batch = labs.assess(bank, raw, fixed, "relative", rel.METHODS)
        report = {
            k: review(bank, raw, k, batch[s])
            for k, s in zip(trial.KEYS, ("dec18", "sim4", "sim5"), strict=True)
        }
        report["fits"] = read(archive.WORK / "relative/fit.json")
        save(archive.OUT / "relative_check.json", report)


if __name__ == "__main__":
    run()
