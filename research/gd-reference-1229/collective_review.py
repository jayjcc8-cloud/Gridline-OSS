"""Test advance signals on comparable measured firms. Do not rebuild the signals on the scored subset."""

from datetime import date
from itertools import groupby

import archive
import basis
import collective
import frames
import labs
import numpy as np
import population as pp
import trial
from data import DAY, save
from inputs_local import read

NAMES = ("embedded", *pp.FAMILY)


def classes(a, b=pp.WIDTH):
    a = np.asarray(a)
    return (np.sign(a) * (abs(a) >= b - 1e-10)).astype(int)


def corr(a, b):
    if np.std(a) * np.std(b) < 1e-12:
        return None
    return float(np.corrcoef(a, b)[0, 1])


def streaks(ds, mask):
    chosen = [date.fromisoformat(d) for d, v in zip(ds, mask, strict=True) if v]
    runs = [
        list(g)
        for _, g in groupby(enumerate(chosen), lambda pair: pair[1] - pair[0] * DAY)
    ]
    top = max(runs, key=len, default=[])
    return {"longest": len(top), "start": str(top[0][1]) if top else None}


def hits(ds, actual, pred, width=pp.WIDTH, ref=None):
    t = classes(actual, width)
    p = classes(pred, width)
    yes = t != 0
    call = p != 0
    hit = yes & (p == t)
    false = ~yes & call
    wrong = p * t < 0
    missed = yes & ~call
    assert (hit | wrong | missed).sum() == yes.sum() and (
        hit | wrong | false
    ).sum() == call.sum()
    info = {
        "n": len(ds),
        "actual": int(yes.sum()),
        "up": int((t > 0).sum()),
        "down": int((t < 0).sum()),
        "guesses": int(call.sum()),
        "hit": int(hit.sum()),
        "up_hit": int((hit & (t > 0)).sum()),
        "down_hit": int((hit & (t < 0)).sum()),
        "false": int(false.sum()),
        "reverse": int(wrong.sum()),
        "miss": int(missed.sum()),
        "quiet": int((~yes & ~call).sum()),
        "precision": float(hit.sum() / call.sum()) if call.any() else None,
        "recall": float(hit.sum() / yes.sum()) if yes.any() else None,
        "mae": float(abs(actual - pred).mean()),
        "corr": corr(actual, pred),
        "wrong_run": streaks(ds, false | wrong),
    }
    if ref is not None:
        b = classes(ref, width)
        prev = yes & (b == t)
        info.update(incremental=int((hit & ~prev).sum()), lost=int((~hit & prev).sum()))
    return info


def day_record(fr, p, g, y, z, subset="eligible"):
    u = z[subset]
    ok = u & g
    if ok.sum() < pp.MIN_COHORT:
        return None
    a = z["anchor"][ok]
    vol = y[ok].sum(1)
    base = p[ok].sum(1)
    shift = pp.votes(vol, a)
    residual = pp.votes(vol - base + a, a)
    embedded = z["embedded"][int(subset == "small")]
    forecasts = z["modeled"]
    truth = pp.vector(y.sum(1), z["anchor"], ok)
    assert np.isclose(truth[0], shift.mean()) and np.isfinite(embedded).all()
    # Forecast shares must remain determined by the as-issued universe.
    np.testing.assert_array_equal(embedded, pp.vector(p.sum(1), z["anchor"], u))
    return {
        "day": str(fr.day),
        "through": str(fr.end),
        "n": int(ok.sum()),
        "before": int(u.sum()),
        "gainers": int((shift > 0).sum()),
        "decliners": int((shift < 0).sum()),
        "actual": truth.tolist(),
        "low": int((residual > 0).sum()),
        "high": int((residual < 0).sum()),
        "residual": float(residual.mean()),
        "estimates": np.vstack([embedded, forecasts]).tolist(),
        "book": float((y[g] - p[g]).sum()),
        "seen": float((vol - base).sum()),
        "size": float(a.sum()),
        "recent": round(z["design"][-1] * 7),
        "prior": float(z["previous"]),
    }


def summarize(rows):
    ds = [r["day"] for r in rows]
    t = np.array([r["actual"] for r in rows])
    e = np.array([r["estimates"] for r in rows])
    b = e[:, 0, 0]
    r = np.array([d["residual"] for d in rows])
    q = np.array([d["book"] for d in rows])
    strength = t[:, 0]
    assert len(set(ds)) == len(ds)
    core = {
        "n": len(ds),
        "coverage": sum(row["n"] for row in rows),
        "possible": sum(row["before"] for row in rows),
        "minimum": min(row["n"] for row in rows),
        "maximum": max(row["n"] for row in rows),
        "no_history": [row["day"] for row in rows if row["recent"] == 0],
        "observed_to_gap": corr(strength, q),
        "residual_to_gap": corr(r, q),
        "mae_no_change": float(abs(strength).mean()),
        "residual_mae_silent": float(abs(r).mean()),
        "actual_residual_same": int((r * q > 0).sum()),
    }
    for width in (0.05, pp.WIDTH, 0.15):
        key = str(round(width * 100))
        core[key] = {}
        for i, tag in enumerate(NAMES):
            f = e[:, i, 0]
            u = hits(ds, strength, f, width, b)
            inc = hits(ds, r, f - b, width)
            inc["book_same"] = int(((classes(f - b, width) * q) > 0).sum())
            inc["book_corr"] = corr(f - b, q)
            inc["volume_gap_corr"] = corr(
                (e[:, i, 1] - e[:, 0, 1]) * np.array([d["size"] for d in rows]), q
            )
            core[key][tag] = {
                "move": u,
                "residual": inc,
                "surprise": hits(ds, strength - b, f - b, width),
            }
    return core


def audit(bank, raw, fixed):
    bench = read(archive.PREV / "breadth.json")["scores"]
    verdict = read(archive.OUT / "collective.json")["scores"]
    for k, v in bench.items():
        assert v["models"]["weekday_breadth"] == verdict[k]["models"]["prior"]
    out = {"training": read(archive.WORK / "collective" / "fit.json")}
    alt, _, p2, z2 = labs.alternate("collective")
    y2 = basis.actual(alt, raw)
    other = day_record(alt, p2, np.isfinite(y2).all(1), y2, z2)
    for key in trial.KEYS:
        main, small, miss, stable = [], [], [], []
        for fr, m, p, g, y, z in trial.join(
            bank, key, raw, "collective", collective.METHODS
        ):
            if key == "dec" and fr.day.day < 8:
                continue
            row = day_record(fr, p, g, y, z)
            if row is None:
                assert z["eligible"].sum() < pp.MIN_COHORT and not z["modeled"].any()
                miss.append(str(fr.day))
                continue
            main.append(row)
            small.append(day_record(fr, p, g, y, z, "small"))
            if key == "dec":
                stable.append(
                    day_record(fr, p, g & np.isin(fr.ids, sorted(fixed)), y, z)
                )
        assert len(main) + len(miss) == (18 if key == "dec" else 179)
        line = {
            "overall": summarize(main),
            "without_large": summarize(small),
            "skipped": miss,
        }
        if key == "dec":
            line.update(
                dates=main,
                alternate=summarize(
                    [other if d["day"] == other["day"] else d for d in main]
                ),
                fixed=summarize(stable),
            )
        out[key] = line
        info = line["overall"]
        print(
            key,
            len(main),
            "scorable dates",
            "skipped",
            miss,
            "no past",
            info["no_history"],
        )
        for k, v in info["10"].items():
            print(
                k,
                *[
                    tuple(
                        round(u[a], 3) if isinstance(u[a], float) else u[a]
                        for a in (
                            "actual",
                            "guesses",
                            "hit",
                            "reverse",
                            "false",
                            "miss",
                            "mae",
                            "corr",
                        )
                    )
                    for u in (v["move"], v["residual"])
                ],
            )
    save(archive.OUT / "breadth_score.json", out)


def run(score=True):
    with archive.workspace():
        bank = frames.load_bank()
        raw, fixed = basis.labels()
        if score:
            labs.assess(bank, raw, fixed, "collective", collective.METHODS)
        audit(bank, raw, fixed)


if __name__ == "__main__":
    run()
