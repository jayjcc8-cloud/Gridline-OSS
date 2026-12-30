"""Assess withheld weather calibration decisions after issue. No feedback to prediction code."""

from datetime import date, datetime

import archive
import basis
import collective
import collective_review as cr
import frames
import freshness
import information_value
import labs
import layers
import numpy as np
import temperature
import trial
from data import DAY, FIRST, save
from inputs_local import OLD, read
from metrics import block_weights


def delta(rows, idx, base=1):
    ds = [r["day"] for r in rows]
    actual = np.stack([r["actual"] for r in rows])
    p = np.stack([r["p"] for r in rows])
    den = actual.sum(1)
    h = abs(p - actual[:, None, :]).sum(2)
    g = h[:, base] - h[:, idx]
    w = block_weights(ds)
    rest = np.argsort(-g, kind="stable")[2:]
    monthly = np.array([d[:7] for d in ds])
    sub = {}
    for v in np.unique(monthly):
        ok = monthly == v
        sub[str(v)] = float(100 * g[ok].sum() / den[ok].sum())
    tag = "primary" if base == 1 else "hour"
    return {
        f"vs_{tag}_pp": float(100 * g.sum() / den.sum()),
        f"vs_{tag}_ci": np.quantile(100 * (w @ g) / (w @ den), [0.025, 0.975]).tolist(),
        "wins": int((g > 1e-8).sum()),
        "losses": int((g < -1e-8).sum()),
        "ex_two_pp": float(100 * g[rest].sum() / den[rest].sum()),
        "monthly_pp": sub,
    }


def conditional(ds, t, b, signal, book):
    prior = cr.classes(b)
    call = cr.classes(signal)
    actual = cr.classes(t)
    out = {}
    for label, take in (
        ("new", prior == 0),
        ("same", prior * call > 0),
        ("opposite", prior * call < 0),
    ):
        yes = take & (call != 0)
        out[label] = {
            "calls": int(yes.sum()),
            "right": int((yes & (actual == call)).sum()),
            "false": int((yes & (actual == 0)).sum()),
            "reverse": int((yes & (call * actual < 0)).sum()),
            "book_agrees": int((yes & (call * book > 0)).sum()),
        }
        if len(ds) <= 23:
            out[label]["dates"] = [s for s, a in zip(ds, yes, strict=True) if a]
    assert sum(x["calls"] for x in out.values()) == np.count_nonzero(call)
    return out


def review(bank, raw, key, rows, obs, mod=temperature):
    issue_name = mod.__name__
    issued = collective.receipts("temperature", key)
    batch_info = {r["day"]: r for r in read(OLD / "inputs.json")}
    counts = []
    clocks = []
    reference = []
    for fr, m, p, g, y, z in trial.join(bank, key, raw, issue_name, mod.METHODS):
        if key == "dec" and fr.day.day < 8:
            continue
        used = issued[str(fr.day)]["used"]
        j = (fr.day - FIRST).days
        if key == "dec":
            for d in [*used, str(fr.day)]:
                r = batch_info[d]
                assert (
                    datetime.fromisoformat(r["latest_weather"])
                    <= datetime.fromisoformat(r["cutoff"])
                    <= fr.t
                )
            actual = np.stack([obs[fr.day - DAY], obs[fr.day]])
        else:
            actual = bank["weather"][j - 1 : j + 1]
        assert len(used) == len(set(used)) and all(
            str(fr.end - 20 * DAY) <= ds <= str(fr.end) for ds in used
        )
        correction = np.concatenate((np.zeros((1, 2, 24)), z["temperature"]), axis=0)
        if mod is freshness:
            turn = z["days_observed"].tolist()
            end = date.fromisoformat(turn[-1]) if turn else None
            assert turn == sorted(set(turn)) and (end is None or end < fr.t.date())
            assert len(used) >= 4 or not correction[1:3].any()
            assert len(turn) >= 4 or not correction[3:].any()
            if key == "dec":
                assert end and datetime.fromisoformat(str(z["latest_receipt"])) <= fr.t
                assert fr.day - end in (2 * DAY, 3 * DAY)
            clocks.append(
                {
                    "day": str(fr.day),
                    "through": str(fr.end),
                    "newest": str(end) if end else None,
                    "number": len(turn),
                    "latest_receipt": str(z["latest_receipt"]),
                    "proof": str(z["source"]),
                    "old": len(used),
                    "overlap": int(z["common_dates"]),
                    "revisions": int(z["wx_revisions"]),
                    "max_change": float(z["max_change"]),
                }
            )
            used = turn
        assert abs(correction).max() <= 2.0 + 1e-10 and (
            mod is freshness or len(used) >= 4 or not correction.any()
        )
        tdiff = fr.fc[:, :, 0] + correction - actual[:, :, 0]
        p0 = collective.issued("layers", fr, m, p)
        assert (
            abs(z["levels"][1] - p0["levels"][layers.METHODS.index("primary")]) < 1e-11
        )
        c = collective.issued("collective", fr, m, p)
        row = cr.day_record(fr, p, g, y, c)
        counts.append((str(fr.day), len(used), correction, tdiff, z["levels"]))
        if row:
            reference.append(
                (
                    str(fr.day),
                    row["actual"][0],
                    row["estimates"][0][0],
                    z["weather"],
                    row["residual"],
                    row["book"],
                    row["n"],
                    row["before"],
                )
            )
    assert [r["day"] for r in rows] == [x[0] for x in counts]
    ds, targets, orig, moves, residual, book, n, before = zip(*reference, strict=True)
    t, b, w, r, q, seen, prior = map(
        np.array, (targets, orig, moves, residual, book, n, before)
    )
    corr, error, levels = [np.stack([q[j] for q in counts]) for j in range(2, 5)]
    active = np.array([q[1] >= 4 for q in counts])
    out = {
        "dates": len(rows),
        "temperatures_adjustable": int(active.sum()),
        "first_adjustable": next(ds for ds, n, *_ in counts if n >= 4),
        "comparable": len(t),
        "tests": {},
    }
    if mod is freshness and key == "dec":
        out["clock"] = clocks
        out["days"] = [
            {
                "day": d,
                "actual": float(t[j]),
                "baseline": float(b[j]),
                "residual": float(r[j]),
                "predicted": w[j].tolist(),
                "gap": float(q[j]),
            }
            for j, d in enumerate(ds)
        ]
        out["order"] = list(mod.METHODS[1:])
    for i, k in enumerate(mod.METHODS[1:]):
        inc = delta(rows, i + 1)
        inc.update(
            changed=int((abs(levels[:, i + 1] - levels[:, 1]) > 1e-10).sum()),
            avg_correction=corr[active, i].mean((0, 2)).tolist(),
            avg_abs_correction=abs(corr[active, i]).mean((0, 2)).tolist(),
            temp_mae=abs(error[:, i]).mean((0, 2)).tolist(),
            temp_bias=error[:, i].mean((0, 2)).tolist(),
            change=cr.hits(ds, t, w[:, i], ref=b),
            blended=cr.hits(ds, t, (w[:, i] + b) / 2, ref=b),
            mismatch=cr.hits(ds, r, w[:, i] - b, ref=w[:, 0] - b),
        )
        if mod is freshness:
            inc["additional"] = delta(rows, i + 1, 2)
            mean = (w[:, i] + b) / 2
            inc["calls"] = conditional(ds, t, b, mean, q)
            inc["difference"] = conditional(ds, r, np.zeros_like(b), w[:, i] - b, q)
            lower = cr.classes((t * seen - prior + seen) / prior)
            upper = cr.classes((t * seen + prior - seen) / prior)
            flags = cr.classes(mean)
            inc["certain"] = int(
                ((lower == upper) & (flags == lower) & (flags != 0)).sum()
            )
            inc["possible"] = int(
                ((flags >= lower) & (flags <= upper) & (flags != 0)).sum()
            )
        out["tests"][k] = inc
    for k in mod.METHODS[1:] if mod is freshness else ("primary", "hour", "full"):
        a = out["tests"][k]
        print(
            key,
            k,
            "n",
            a["changed"],
            "versus primary",
            round(a["vs_primary_pp"], 4),
            np.round(a["vs_primary_ci"], 4),
            "mae",
            np.round(a["temp_mae"], 3),
            "share",
            round(a["change"]["mae"], 3),
            "hit",
            a["change"]["hit"],
            "resid",
            a["mismatch"]["hit"],
            flush=True,
        )
    return out


def run(mod=temperature):
    with archive.workspace():
        bank = frames.load_bank()
        raw, fixed = basis.labels()
        samples = labs.assess(bank, raw, fixed, mod.__name__, mod.METHODS)
        obs = information_value.readings()
        cases = {
            key: review(
                bank, raw, key, samples["dec18" if key == "dec" else key], obs, mod
            )
            for key in trial.KEYS
        }
        save(
            archive.OUT
            / ("weather_check.json" if mod is temperature else "early_check.json"),
            cases,
        )


if __name__ == "__main__":
    run()
    run(freshness)
