"""Pair new methods on the same issued forecasts, and recompute the alternative December receipt."""

import basis
import frames
import numpy as np
import signals
import trial
from archive import OUT, PREV, WORK, variant
from data import digest, pack, save
from inputs_local import read


def issue(bank, name, methods, propose):
    def regular(fr, m, p, ledger):
        extra = propose(fr, m, p, False)
        shifts = extra.pop("shifts")
        if "levels" in extra:
            np.testing.assert_allclose(
                extra.pop("levels"),
                signals.apply_level(fr, m, p, shifts),
                rtol=0,
                atol=1e-10,
            )
        return shifts, extra, []

    trial.issue(bank, name, methods, regular)
    fr = next(fr for fr, *_ in basis.december() if fr.day.day == 23)
    alt, m, p = variant(fr)
    z = propose(alt, m, p, True)
    z["levels"] = signals.apply_level(alt, m, p, z["shifts"])
    pack(WORK / name / "alt.npz", **z)
    save(
        WORK / name / "alt.json",
        {
            "inputs": alt.signature(),
            "forecast": digest(**z),
            "baseline": digest(p=p, m=m),
        },
    )


def alternate(name):
    fr = next(fr for fr, *_ in basis.december() if fr.day.day == 23)
    other, m, p = variant(fr)
    z = frames.load_npz(WORK / name / "alt.npz")
    proof = read(WORK / name / "alt.json")
    assert proof == {
        "inputs": other.signature(),
        "forecast": digest(**z),
        "baseline": digest(p=p, m=m),
    }
    return other, m, p, z


def dates(rows, methods):
    a = np.stack([r["actual"] for r in rows])
    p = np.stack([r["p"] for r in rows])
    h = abs(p - a[:, None, :]).sum(2)
    d = abs((p - a[:, None, :]).sum(2))
    days = np.array([r["day"] for r in rows])
    month = np.array([ds[:7] for ds in days])
    data = {}
    for j, k in enumerate(methods):
        gain = h[:, 0] - h[:, j]
        best = np.argsort(-gain, kind="stable")
        data[k] = {
            "ex_two_pp": float(100 * gain[best[2:]].sum() / a[best[2:]].sum()),
            "two_days": days[best[:2]].tolist(),
            "omit_month_pp": {
                str(mon): float(100 * gain[month != mon].sum() / a[month != mon].sum())
                for mon in np.unique(month)
                if np.any(month != mon)
            },
            "daily_won": int((d[:, j] < d[:, 0] - 1e-8).sum()),
            "daily_lost": int((d[:, j] > d[:, 0] + 1e-8).sum()),
        }
    return data


def assess(bank, raw, fixed, name, methods):
    samples = trial.evaluate(bank, raw, fixed, name, methods)
    path = OUT / (name + ".json")
    result = read(path)
    alt, m, p, z = alternate(name)
    y = basis.actual(alt, raw)
    r = trial.score_row(alt, m, p, np.isfinite(y).all(1), y, z)
    samples["alternate"] = [
        r if v["day"] == str(alt.day) else v for v in samples["dec18"]
    ]
    score = trial.score(samples["alternate"], methods)
    prior = read(PREV / "references.json")["alternate"]["scores"]
    assert (
        abs(score["models"]["joint"]["hourly"] - prior["models"]["joint"]["hourly"])
        < 1e-8
    )
    result["scores"]["alternate"] = score
    result["dates"] = {k: dates(samples[k], methods) for k in ("dec18", "sim4", "sim5")}
    save(path, result)
    return samples
