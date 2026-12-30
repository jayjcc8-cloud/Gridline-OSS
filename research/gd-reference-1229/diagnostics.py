"""Post-issuance warnings, latency and performance on the exact same observations."""

from collections import Counter, defaultdict
from datetime import date

import archive
import basis
import calibration
import collective
import collective_review as cr
import explain
import frames
import labs
import layers
import numpy as np
import polling
import trial
from data import DAY, FIRST, save
from inputs_local import read
from metrics import block_weights
from weights_view import evidence

import recovery


def confirm(a, b, width):
    return np.where(
        cr.classes(a, width) * cr.classes(b, width) > 0,
        np.sign(a) * np.minimum(abs(a), abs(b)),
        0.0,
    )


def advice(rows):
    days = [d["day"] for d in rows]
    t = np.array([d["actual"][0] for d in rows])
    r = np.array([d["residual"] for d in rows])
    b = np.array([d["estimates"][0][0] for d in rows])
    w = np.array([d["estimates"][2][0] for d in rows])
    direct = np.array([d["direct"] for d in rows])
    volume = np.array([d["book"] for d in rows])
    week = np.array([d["amplitude"] for d in rows])
    observed = np.array([d["n"] for d in rows])
    total = np.array([d["before"] for d in rows])
    missing = total - observed
    out = {}
    for cutoff in (0.05, 0.1, 0.15):
        group = {}
        for target, y, a, c in (("move", t, b, w), ("residual", r, w - b, direct)):
            pred = {
                "original": a,
                "secondary": c,
                "mean": (a + c) / 2,
                "confirm": confirm(a, c, cutoff),
                "calibration": week if target == "move" else week - b,
            }
            low = cr.classes((y * observed - missing) / total, cutoff)
            high = cr.classes((y * observed + missing) / total, cutoff)
            line = {
                "stable": int((low == high).sum()),
                "unresolved": [
                    ds for ds, lo, hi in zip(days, low, high, strict=True) if lo != hi
                ],
            }
            for tag, u in pred.items():
                z = cr.hits(days, y, u, cutoff, a)
                flags = cr.classes(u, cutoff)
                z.update(
                    correct_book=int((flags * volume > 0).sum()),
                    certain_hits=int(
                        ((flags == low) & (low == high) & (flags != 0)).sum()
                    ),
                    possible_hits=int(
                        ((flags >= low) & (flags <= high) & (flags != 0)).sum()
                    ),
                )
                if tag == "confirm":
                    # A rule that abstains does not give a continuous point forecast.
                    z.pop("corr")
                    z.pop("mae")
                    if len(days) <= 23:
                        z["calls"] = [
                            d for d, flag in zip(days, flags, strict=True) if flag
                        ]
                line[tag] = z
            group[target] = line
        out[str(round(cutoff * 100))] = group
    return out


def pairwise(rows):
    a = np.stack([r["actual"] for r in rows])
    err = np.stack([r["p"] for r in rows]) - a[:, None, :]
    hours = abs(err).sum(2)
    daily = abs(err.sum(2))
    ds = [r["day"] for r in rows]
    w = block_weights(ds)
    den = a.sum(1)
    result = {}
    j = layers.METHODS.index("primary")
    for k in (
        "joint",
        "prior",
        "point",
        "clean_prior",
        "breadth",
        "point_breadth",
        "step_breadth",
        "replace",
        "strong",
    ):
        i = layers.METHODS.index(k)
        h = hours[:, i] - hours[:, j]
        d = daily[:, i] - daily[:, j]
        result[k] = {
            "pp": float(100 * h.sum() / den.sum()),
            "daily_pp": float(100 * d.sum() / den.sum()),
            "paired_ci_pp": np.quantile(
                100 * (w @ h) / (w @ den), [0.025, 0.975]
            ).tolist(),
            "rel_ci_pct": np.quantile(
                100 * (w @ h) / (w @ hours[:, i]), [0.025, 0.975]
            ).tolist(),
            "wins": int((h > 1e-8).sum()),
            "losses": int((h < -1e-8).sum()),
        }
    gain = hours[:, 0] - hours[:, j]
    ords = np.array([date.fromisoformat(x).toordinal() for x in ds])
    skipped = []
    for x in range(ords.min(), ords.max() - 5):
        ok = (ords < x) | (ords >= x + 7)
        skipped.append(
            [
                float(100 * gain[ok].sum() / den[ok].sum()),
                str(date.fromordinal(x)),
                float(100 * gain[ok].sum() / hours[ok, 0].sum()),
            ]
        )
    hrs = abs(err[:, 0]) - abs(err[:, j])
    ordered = np.argsort(-gain, kind="stable")
    return {
        "vs": result,
        "worst_ex_week": min(skipped),
        "best_ex_week": max(skipped),
        "ex_two_pct": float(
            100 * gain[ordered[2:]].sum() / hours[ordered[2:], 0].sum()
        ),
        "block4_mwh": hrs.reshape(-1, 6, 4).sum((0, 2)).tolist(),
        "hourly_mwh": hrs.sum(0).tolist(),
        "improved_hours": int((hrs.sum(0) > 1e-8).sum()),
        "largest_loss_mwh": float(gain.min()),
        "largest_gain_mwh": float(gain.max()),
        "best": ds[ordered[0]],
        "worst": ds[ordered[-1]],
    }


def subset(delta, g, err, pred_error):
    active = abs(delta) > 1e-8
    use = g & active
    e = err[use]
    shift = 2 * delta[use]
    saved = abs(e) - abs(e - shift)
    half = abs(pred_error[use]) - abs(pred_error[use] - delta[use])
    return np.array(
        [
            active.sum(),
            use.sum(),
            (saved > 1e-8).sum(),
            (saved < -1e-8).sum(),
            saved.sum(),
            half.sum(),
            (shift > 0).sum(),
            (shift < 0).sum(),
            delta.sum(),
        ]
    )


def tidy(vals):
    r = np.sum(vals, axis=0)
    return {
        "changed": int(r[0]),
        "scored": int(r[1]),
        "better": int(r[2]),
        "worse": int(r[3]),
        "saved_workbench_mwh": float(r[4]),
        "saved_half_mwh": float(r[5]),
        "up": int(r[6]),
        "down": int(r[7]),
        "shift_mwh": float(r[8]),
    }


def trace(fr, m, g, p, y, card, names):
    leader = np.argmax(abs(card["moves"][2]))
    v = evidence(fr, m)
    i = leader
    idx = np.flatnonzero(v.weights[i].sum(-1) > 0)
    valid = v.regular & (v.kind == v.target) & v.use[i]
    display = np.flatnonzero(valid)[:3]
    return {
        "name": names[fr.ids[i]],
        "mode": str(v.mode[i]),
        "references": {str(v.dates[j]): float(v.values[i, j]) for j in idx},
        "removed": [str(v.dates[j]) for j in card["lag"][card["idx"] == i]],
        "latest": {str(v.dates[j]): float(v.values[i, j]) for j in display},
        "workbench": float(v.original[i]),
        "half": float(card["moves"][2, i]),
        "allocated": float(p[i].sum()),
        "actual": float(y[i].sum()) if g[i] else None,
    }


def bound(y, p, m, g, factor):
    a = y[g].sum(0)
    before = p.sum(0)
    after = before + p[m].sum(0) * (factor - 1)
    d = abs(a - before) - abs(a - after)
    far = after - before
    if g.all():
        return np.repeat(d.sum(), 4)
    return np.r_[
        -abs(far).sum(),
        abs(far).sum(),
        np.minimum(d, far).sum(),
        np.maximum(d, far).sum(),
    ]


def review(bank, raw, key):
    clock = []
    flips = Counter()
    metrics = defaultdict(list)
    extra = []
    active_days = 0
    paired = []
    signals = []
    unknown = []
    month = defaultdict(list)
    dec = []
    decomp = []
    names = explain.names() if key == "dec" else {}
    times = read(archive.WORK / "calibration/issued.json")["records"][key]
    records = {r["day"]: r for r in times}
    dates = 0
    for fr, m, p, g, y, z in trial.join(bank, key, raw, "layers", layers.METHODS):
        if key == "dec" and fr.day.day < 8:
            continue
        dates += 1
        e = collective.issued("recovery", fr, m, p)
        c = collective.issued("collective", fr, m, p)
        v = collective.issued("polling", fr, m, p)
        a = collective.issued("calibration", fr, m, p)
        labels = records[str(fr.day)]["used"]
        assert len(labels) == int(a["n"]) and all(s <= str(fr.end) for s in labels)
        np.testing.assert_allclose(
            a["levels"][1],
            z["levels"][layers.METHODS.index("primary")],
            atol=1e-12,
            rtol=0,
        )
        r = cr.day_record(fr, p, g, y, c)
        parts = dict(zip(layers.PARTS, z["parts"].tolist(), strict=True))
        if r:
            r["direct"] = float(v["forecasts"][polling.TAGS.index("direct"), 1])
            r["amplitude"] = float(a["changes"][1])
            signals.append(r)
        if len(labels) >= 7:
            active_days += 1
        base = trial.score_row(fr, m, p, g, y, z)
        paired.append(base)
        actual = base["actual"]
        curves = base["p"]
        h = abs(curves - actual).sum(1)
        xx = [
            layers.METHODS.index(n)
            for n in ("joint", "prior", "clean_prior", "primary")
        ]
        gains = -np.diff(h[xx])
        adjusted = z["levels"][xx[-1]]
        nominal = np.array([parts[k] for k in ("step", "clean", "weather")])
        applied = (adjusted - 1) * p[m].sum()
        observed = (curves[xx[-1]] - curves[0]).sum()
        decomp.append(
            np.r_[
                nominal,
                gains,
                applied,
                observed,
                float(abs(applied - nominal.sum()) > 1e-7),
                parts["steps"],
                parts["affected"],
                parts["residual"],
            ]
        )
        if r:
            q = float(c["modeled"][1, 0])
            b = float(c["embedded"][0, 0])
            t = r["actual"][0]
            month[fr.day.month].append(
                np.r_[gains, abs(q - t), abs(b - t), t, q, b, abs(r["amplitude"] - t)]
            )
        for j, tag in enumerate(recovery.NAMES[:4]):
            move = e["moves"][j]
            err = y.sum(1) - fr.base.sum(1)
            diff = y.sum(1) - p.sum(1)
            metrics[tag].append(subset(move, g, err, diff))
            if j < 3:
                later = e["moves"][j + 1]
                assert (abs(later) <= abs(move) + 1e-8).all()
                metrics[tag + "_only"].append(
                    subset(np.where(abs(later) < 1e-8, move, 0), g, err, diff)
                )
        for i, j, k, n in zip(
            e["idx"], e["lag"], e["recovery"], e["extra_days"], strict=True
        ):
            old = fr.end - int(j) * DAY
            flips[str(fr.ids[i]), old] += 1
            clock.append([(fr.day - old).days, int(k), int(n)])
        if key == "dec":
            unknown.append(bound(y, p, m, g, adjusted))
            rec = {
                "day": str(fr.day),
                "end": str(fr.end),
                "cutoff": fr.t.isoformat(),
                "scored": int(g.sum()),
                "eligible": int(c["eligible"].sum()),
                "actual": float(actual.sum()),
                "baseline": float(curves[0].sum()),
                "trial": float(curves[xx[-1]].sum()),
                "gain": float(gains.sum()),
                "component_gain": gains.tolist(),
                "all_effect": float(applied),
                "parts": parts,
                "gaps": int((~g).sum()),
                "matched_count": int(a["n"]),
                "example": trace(fr, m, g, p, y, e, names),
            }
            dec.append(rec)
        elif fr.day.month == 6:
            ix = (fr.day - FIRST).days
            measured = bank["weather"][ix]
            extra.append(
                {
                    "day": str(fr.day),
                    "actual": float(actual.sum()),
                    "gap": float((actual - curves[0]).sum()),
                    "modeled": r["estimates"][2][0],
                    "embedded": r["estimates"][0][0],
                    "share": r["actual"][0],
                    "t_forecast": float(fr.fc[-1, :, 0].mean()),
                    "t_actual": float(measured[:, 0].mean()),
                    "radiation_forecast": float(fr.fc[-1, :, 2].mean()),
                    "radiation_observed": float(measured[:, 2].mean()),
                    "change": nominal.tolist(),
                    "gain": gains.tolist(),
                }
            )
    assert len(paired) == dates == (18 if key == "dec" else 179)
    latency = np.array(clock)
    count = sum(flips.values())
    assert count == len(clock)
    delay = {
        "references": count,
        "distinct": len(flips),
        "firms": len({u for u, d in flips}),
        "repeated": int(sum(n > 1 for n in flips.values())),
        "max_uses": max(flips.values()),
        "distribution": np.quantile(latency, [0.1, 0.5, 0.9], axis=0).tolist(),
    }
    o = np.stack(decomp)
    component = {
        "shifts": o[:, :3].sum(0).tolist(),
        "gains": o[:, 3:6].sum(0).tolist(),
        "applied": float(o[:, 6].sum()),
        "observed": float(o[:, 7].sum()),
        "limited": int(o[:, 8].sum()),
        "group_counts": o[:, 9:].sum(0).astype(int).tolist(),
        "act_days": (abs(o[:, :3]) > 1e-8).sum(0).tolist(),
    }
    by_month = {}
    for num, rows in month.items():
        line = np.stack(rows)
        by_month[str(num)] = {
            "eligible": len(rows),
            "gains": line[:, :3].sum(0).tolist(),
            "mae_weather": float(line[:, 3].mean()),
            "mae_baseline": float(line[:, 4].mean()),
            "mae_amplitude": float(line[:, 8].mean()),
        }
    study = {
        "components": component,
        "conditional": by_month,
        "weekly": pairwise(paired),
        "direction": advice(signals),
        "updates": active_days,
        "timing": delay,
        "early": {k: tidy(v) for k, v in metrics.items()},
    }
    if key == "dec":
        study["days"] = dec
        study["missing_bounds"] = np.sum(unknown, axis=0).tolist()
    else:
        study["june_largest_losses"] = sorted(extra, key=lambda r: sum(r["gain"]))[:3]
    main = read(archive.OUT / "layers.json")["scores"][
        "dec18" if key == "dec" else key
    ]["models"]["primary"]
    assert abs(sum(component["gains"]) - main["gain_mwh"]) < 1e-7
    assert abs(component["observed"] - main["total_change"]) < 1e-7
    print(key, component, delay, flush=True)
    return study


def run(score=True):
    with archive.workspace():
        collective.receipts.cache_clear()
        bank = frames.load_bank()
        raw, fixed = basis.labels()
        if score:
            for mod in (layers, calibration, recovery):
                labs.assess(bank, raw, fixed, mod.__name__, mod.METHODS)
        result = {k: review(bank, raw, k) for k in trial.KEYS}
        save(archive.OUT / "diagnostics.json", result)


if __name__ == "__main__":
    run()
