"""Backtest a constrained interpolation, then remove its mean effect as a timing diagnostic."""

from collections import defaultdict
from datetime import date, datetime
from types import SimpleNamespace

import archive
import basis
import collective
import collective_review as cr
import cool
import event_review as ev
import frames
import guard
import labs
import numpy as np
import signals
import temperature_review as tr
import thermal_review
import trial
from data import digest, save
from inputs_local import read
from predict_total import MAX_LEVEL

CORE = ("hour_midpoint", "hour_blend")


def inputs(fr, m, p, g, y, z, feature):
    r = trial.score_row(fr, m, p, g, y, z)
    w = ev.observation(fr, p, g, y, feature, z["net"][:2])
    if w:
        w["calls"] = (w["values"][0] + z["net"]) / 2
    h = cool.METHODS.index("hour")
    use = p[g & m].sum(0) * z["levels"][h]
    amount = float(p[m].sum() * z["levels"][h])
    ratio = amount / fr.base[m].sum()
    assert abs(ratio - 1.0) <= MAX_LEVEL + 1e-9
    r.update(
        w=w,
        temp=z["temps"],
        move=z["levels"] / z["levels"][h] - 1,
        weight=amount,
        ratio=ratio,
        variable=use,
        weekend=fr.day.weekday() >= 5,
    )
    return r


def component(x, y, i, j):
    e = y[:, None, :] - x[:, [i, j]]
    d = e.sum(2)
    hourly = abs(e).sum(2)
    before, after = hourly.T
    gain = before - after
    return {
        "n": len(x),
        "gain": float(gain.sum()),
        "daily_gain": float((abs(d[:, 0]) - abs(d[:, 1])).sum()),
        "positive": int((gain > 1e-8).sum()),
        "negative": int((gain < -1e-8).sum()),
        "net": d.sum(0).tolist(),
        "extra": float((d[:, 0] - d[:, 1]).sum()),
        "change": int((abs(d[:, 0] - d[:, 1]) > 1e-8).sum()),
    }


def timing(rows, tag):
    """Ex post only. Keep each day's protected part fixed, even for placebos."""
    i = cool.METHODS.index("hour")
    j = cool.METHODS.index(tag)
    amounts = np.array([r["weight"] for r in rows])
    ratio = np.array([r["ratio"] for r in rows])
    x = np.stack([r["p"] for r in rows])
    y = np.stack([r["actual"] for r in rows])
    h = x[:, i]
    scale = np.stack([r["variable"] for r in rows])
    relative = np.array([r["move"][j] for r in rows])
    np.testing.assert_allclose(
        h + scale * relative[:, None], x[:, j], atol=1e-8, rtol=0
    )
    avg = np.average(relative, weights=amounts)

    def move(r):
        change = np.clip((1 + r) * ratio, 1 - MAX_LEVEL, 1 + MAX_LEVEL) / ratio - 1
        pred = h + scale * change[:, None]
        return (
            float((abs(h - y) - abs(pred - y)).sum()),
            float(100 * abs(pred - y).sum() / y.sum()),
            float(change @ amounts),
            int((abs(change - r) > 1e-9).sum()),
        )

    own = move(relative)
    flat = move(np.full(len(x), avg))
    rotations = [move(np.roll(relative, k)) for k in range(1, len(x))]
    perm = np.array(rotations)
    assert (
        own[3] == 0 and abs(own[0] - (abs(x[:, i] - y) - abs(x[:, j] - y)).sum()) < 1e-7
    )
    return {
        "avg": float(avg),
        "issued": own,
        "flat": flat,
        "shift_gain_range": np.quantile(perm[:, 0], [0, 0.5, 1]).tolist(),
        "shift_total_range": [float(perm[:, 2].min()), float(perm[:, 2].max())],
        "shift_wins": int((perm[:, 0] > own[0] + 1e-8).sum()),
        "shift_count": len(perm),
        "shift_clipped": int((perm[:, 3] > 0).sum()),
        "extra_over_flat": float(own[0] - flat[0]),
    }


def info(rows, key):
    eligible = [r["w"] for r in rows if r["w"]]
    calls = np.array([r["calls"] for r in eligible])
    out = {}
    for i, ref in enumerate(guard.BASE, 1):
        data = {}
        for j, k in enumerate(cool.METHODS[1:], 1):
            if k.startswith(ref + "_") or k == ref:
                data[k] = {
                    "paired": tr.delta(rows, j, i),
                    "warning": thermal_review.alert(eligible, calls[:, j - 1], ref),
                    "changed": int(
                        sum(abs(r["move"][j] - r["move"][i]) > 1e-10 for r in rows)
                    ),
                }
        out[ref] = data
    month = np.array([r["day"][:7] for r in rows])
    weekend = np.array([r["weekend"] for r in rows])
    missed = np.array(
        [
            bool(
                r["w"]
                and cr.classes(r["w"]["truth"]) == 1
                and not cr.classes(r["w"]["values"][2])
            )
            for r in rows
        ]
    )
    x = np.stack([r["p"] for r in rows])
    y = np.stack([r["actual"] for r in rows])
    out["slices"] = {}
    i = cool.METHODS.index("hour")
    for name in CORE:
        j = cool.METHODS.index(name)
        parts = {
            "all": np.ones(len(x), bool),
            "weekdays": ~weekend,
            "sat_sun": weekend,
            "misses": missed,
        }
        if key == "dec":
            parts.update(
                {
                    "excluding_" + str(k): np.array(
                        [not k <= int(r["day"][-2:]) < k + 7 for r in rows]
                    )
                    for k in range(8, 20)
                }
            )
        else:
            parts.update({str(k): month == k for k in np.unique(month)})
        out["slices"][name] = {k: component(x[g], y[g], i, j) for k, g in parts.items()}
        if key == "dec":
            out["slices"][name]["timing"] = timing(rows, name)
    if key == "dec":
        j = [cool.METHODS.index(k) for k in ("hour", *CORE)]
        out["days"] = [
            {
                "day": r["day"],
                "through": r["through"],
                "mwh": r["p"][j].sum(1).tolist(),
                "actual": float(r["actual"].sum()),
                "error": abs(r["p"][j] - r["actual"]).sum(1).tolist(),
                "member_net": r["w"]["calls"][np.array(j) - 1].tolist(),
                "change_share": float(1 - np.clip((r["temp"][1, 0] - 17) / 6, 0, 1)),
            }
            for r in rows
        ]
    return out


def originals(raw):
    docs = read(archive.WORK / "cool/vintages.json")
    known = read(archive.OUT / "vintages.json")["records"]
    base = read(archive.OUT / "vintage_weather.json")["results"]
    cards = defaultdict(list)
    for j, (card, old) in enumerate(zip(docs, known, strict=True)):
        assert card["time"] == old["cutoff"] and card["proof"] == old["batch"]
        z = frames.load_npz(archive.WORK / f"cool/vintage_{j}.npz")
        assert digest(**z) == card["digest"]
        f = SimpleNamespace(
            day=date.fromisoformat(card["day"]),
            end=date.fromisoformat(card["through"]),
            t=datetime.fromisoformat(card["time"]),
            ids=z["ids"],
            base=z["workbench"],
            lock=z["locked"],
        )
        y = basis.actual(f, raw)
        g = np.isfinite(y).all(1)
        np.testing.assert_allclose(
            signals.apply_level(f, z["m"], z["p"], z["shifts"]),
            z["levels"],
            atol=1e-10,
            rtol=0,
        )
        r = inputs(f, z["m"], z["p"], g, y, z, z)
        r["cutoff"] = f.t
        cards[f.day].append(r)
    assert len(cards) == 8
    out = {"issued": digest(issued=np.array([r["digest"] for r in docs]))}
    for name, idx in (("first", 0), ("last", -1)):
        rows = [sorted(cards[k], key=lambda r: r["cutoff"])[idx] for k in sorted(cards)]
        tags = ("joint", "primary", "hour", *CORE)
        cols = [cool.METHODS.index(k) for k in tags]
        q = trial.score([dict(r, p=r["p"][cols]) for r in rows], tags)
        for k in tags[:3]:
            for field in ("daily", "hourly", "net", "tail"):
                assert (
                    abs(q["models"][k][field] - base[name]["models"][k][field]) < 1e-8
                )
        dayvals = [r["w"] for r in rows]
        warnings = {
            k: thermal_review.alert(
                dayvals,
                np.array([r["calls"][cool.METHODS.index(k) - 1] for r in dayvals]),
                "hour",
            )
            for k in tags[2:]
        }
        out[name] = {
            "score": q,
            "warning": warnings,
            "paired": {k: tr.delta(rows, cool.METHODS.index(k), 2) for k in CORE},
        }
    return out


def run():
    with archive.workspace():
        bank = frames.load_bank()
        raw, fixed = basis.labels()
        samples = labs.assess(bank, raw, fixed, "cool", cool.METHODS)
        extra = {"vintages": originals(raw)}
        for key, sub in zip(trial.KEYS, ("dec18", "sim4", "sim5"), strict=True):
            rows = []
            for fr, m, p, g, y, z in trial.join(bank, key, raw, "cool", cool.METHODS):
                if key == "dec" and fr.day.day < 8:
                    continue
                pop = collective.issued("collective", fr, m, p)
                rows.append(inputs(fr, m, p, g, y, z, pop))
            assert [r["day"] for r in rows] == [r["day"] for r in samples[sub]]
            extra[key] = info(rows, key)
            for k in CORE:
                print(
                    key,
                    k,
                    extra[key]["slices"][k]["all"],
                    extra[key]["slices"][k].get("timing"),
                    flush=True,
                )
        save(archive.OUT / "cool_check.json", extra)


if __name__ == "__main__":
    run()
