"""Pair weather-response models and compare both leading warnings and billed energy."""

import archive
import basis
import collective
import collective_review as cr
import event_review as ev
import frames
import guard
import labs
import numpy as np
import temperature_review as tr
import thermal
import trial
from data import save
from inputs_local import read


def alert(rows, pred, ref):
    t = np.array([r["truth"] for r in rows])
    v = np.array([r["values"][1 if ref == "primary" else 2] for r in rows])
    score = cr.hits([str(r["date"]) for r in rows], t, pred, ref=v)
    p, u, b = cr.classes(pred), cr.classes(t), cr.classes(v)
    flag = ev.assess(
        [
            dict(r, values=np.r_[r["values"][:2], q])
            for r, q in zip(rows, pred, strict=True)
        ]
    )["groups"]["onset"]["corrected"]
    score.update(
        up_recovered=int(((u == 1) & (p == 1) & (b == 0)).sum()),
        up_lost=int(((u == 1) & (p != 1) & (b == 1)).sum()),
        first=flag["hit"],
        first_up=flag["up_hit"],
        first_down=flag["down_hit"],
    )
    return score


def regimes(rows, source, ref):
    i = guard.BASE.index(ref)
    band = np.digitize([r["temp"][i, 0] for r in source], [17.0, 23.0])
    valid = np.array([r["available"] for r in source])
    band[~valid] = 3
    err = np.array([abs(r["actual"][None, :] - r["p"]).sum(1) for r in rows])
    base = np.array([r["ref_loss"] for r in source])
    truth = np.array([r["actual"] for r in source])
    net = np.array([r["net"] for r in source])
    b = thermal.METHODS.index(ref)
    j = thermal.METHODS.index(ref + "_midpoint")
    amount = np.array(
        [r["p"][b].sum() - q["ref_load"] for r, q in zip(rows, source, strict=True)]
    )
    out = {}
    for k, key in enumerate(("cold", "mild", "warm", "unavailable")):
        a = band == k
        if not a.any():
            continue
        down = a & (amount < -1e-8)
        out[key] = {
            "days": int(a.sum()),
            "months": sorted({r["day"][:7] for r, c in zip(rows, a, strict=True) if c}),
            "gain": float((base[a] - err[a, b]).sum()),
            "down": int(down.sum()),
            "down_gain": float((base[down] - err[down, b]).sum()),
            "mid_gain": float((err[a, b] - err[a, j]).sum()),
            "mae": abs(net[a][:, [b - 1, j - 1]] - truth[a, None]).mean(0).tolist()
            if k != 3
            else None,
        }
    return out


def review(bank, raw, key, rows):
    evidence = []
    eligible = []
    details = []
    for fr, m, p, g, y, z in trial.join(bank, key, raw, "thermal", thermal.METHODS):
        if key == "dec" and fr.day.day < 8:
            continue
        r = rows[len(evidence)]
        assert r["day"] == str(fr.day)
        pop = collective.issued("collective", fr, m, p)
        old = collective.issued("guard", fr, m, p)
        ref = trial.score_row(fr, m, p, g, y, old)["p"][1]
        row = ev.observation(fr, p, g, y, pop, z["net"][:2])
        truth = 0.0
        if row:
            truth = float(row["truth"])
            calls = (row["values"][0] + z["net"]) / 2
            np.testing.assert_allclose(calls[:2], row["values"][1:], rtol=0, atol=1e-9)
            eligible.append(dict(row, all_calls=calls))
            if key == "dec":
                cases = [
                    thermal.METHODS.index(k) - 1
                    for k in ("primary", "hour", "primary_midpoint", "hour_midpoint")
                ]
                details.append(
                    {
                        "day": r["day"],
                        "t": z["temps"].tolist(),
                        "truth": truth,
                        "calls": calls[cases].tolist(),
                    }
                )
        else:
            assert not z["net"].any()
        evidence.append(
            {
                "available": bool(row),
                "actual": truth,
                "net": z["net"],
                "temp": z["temps"],
                "ref_loss": abs(r["actual"] - ref).sum(),
                "ref_load": ref.sum(),
            }
        )
    assert len(evidence) == len(rows)
    forecasts = np.array([v["all_calls"] for v in eligible])
    out = {"details": details}
    for i, ref in enumerate(guard.BASE, 1):
        u = regimes(rows, evidence, ref)
        stats = {}
        for j, tag in enumerate(thermal.METHODS[1:], 1):
            if tag == ref or tag.startswith(ref + "_"):
                stats[tag] = {
                    "paired": tr.delta(rows, j, i),
                    "warning": alert(eligible, forecasts[:, j - 1], ref),
                }
        out[ref] = {"bands": u, "models": stats}
        print(key, ref, "bands", u, flush=True)
    return out


def run():
    with archive.workspace():
        bank = frames.load_bank()
        raw, fixed = basis.labels()
        data = labs.assess(bank, raw, fixed, "thermal", thermal.METHODS)
        result = {"training": read(archive.WORK / "thermal/fit.json")}
        for key, s in zip(trial.KEYS, ("dec18", "sim4", "sim5"), strict=True):
            result[key] = review(bank, raw, key, data[s])
        save(archive.OUT / "thermal_check.json", result)


if __name__ == "__main__":
    run()
