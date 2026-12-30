"""Compute paired WAPE, diagnostic counterfactuals and calendar-block uncertainty."""

from __future__ import annotations

from datetime import date
from math import ceil

import numpy as np
from data import digest, hashfile, save
from evaluation import sealed
from frames import load_npz
from inputs_local import RESULT, WORK, read
from predict_total import METHODS

MAIN = ("base", "ensemble", "shape", "joint")


def cube(key):
    stub = read(WORK / "score-seals.json")
    assert stub["frozen"] == hashfile(RESULT / "frozen.json")
    z = load_npz(WORK / f"{key}-scores.npz")
    assert digest(**z) == stub["scores"][key]
    return z


def subsets():
    for k in ("dec", "fixed"):
        z = cube(k)
        assert len(z["days"]) == 23
        for n in (18, 23):
            yield k + str(n), {name: v[-n:] for name, v in z.items()}
    for k in ("sim4", "sim5"):
        yield k, cube(k)


def block_weights(days, *, width=7, draws=10000):
    # Sample complete calendar blocks, keeping dates with no simulation row out of the ratio.
    ordinal = np.array([date.fromisoformat(d).toordinal() for d in days])
    assert np.all(np.diff(ordinal) > 0)
    n = ordinal[-1] - ordinal[0] + 1
    rng = np.random.default_rng(20261229)
    a = rng.integers(n, size=(draws, ceil(n / width), 1))
    ix = ((a + np.arange(width)) % n).reshape(draws, -1)[:, :n]
    w = np.zeros((draws, n))
    np.add.at(w, (np.arange(draws)[:, None], ix), 1)
    out = w[:, ordinal - ordinal[0]]
    assert (out.sum(1) > 0).all()
    return out


def counter(a, p):
    assert a.shape == p.shape and (p > 0).all() and (a > 0).all()
    e = p - a
    abs_hour = abs(e).sum(1)
    net = e.sum(1)
    daily = abs(net)
    extra = abs_hour - daily
    np.testing.assert_allclose(
        extra, 2 * np.minimum(np.maximum(e, 0).sum(1), np.maximum(-e, 0).sum(1)), atol=1e-8
    )
    scale = a.sum(1) / p.sum(1)
    matched = p * scale[:, None]
    shape = abs(matched - a).sum(1)
    preserve = a / scale[:, None]
    np.testing.assert_allclose(abs(preserve - a).sum(1), daily, rtol=0, atol=1e-8)
    # The closest curve along the predicted ray can have a different total from the actual day.
    opt = []
    for x, y in zip(p, a, strict=True):
        ratios = y / x
        ix = np.argsort(ratios)
        best = ratios[ix[np.searchsorted(np.cumsum(x[ix]), x.sum() / 2)]]
        cost = abs(x * best - y).sum()
        assert abs(cost - abs(x * ratios[:, None] - y).sum(1).min()) < 1e-8
        opt.append(cost)
    v = abs_hour.sum()
    d = daily.sum()
    s = shape.sum()
    den = a.sum()
    path = {}
    for alpha in (0.25, 0.5, 0.75, 1.0):
        path[str(alpha)] = float(100 * abs(p + alpha * (matched - p) - a).sum() / den)
    return {
        "error_mwh": float(v),
        "daily_floor_mwh": float(d),
        "intra_mwh": float(v - d),
        "pct_floor": float(100 * d / v),
        "pct_volume_symmetric": float(50 * (v + d - s) / v),
        "without_volume_pct": float(100 * s / den),
        "profile_floor_pct": float(100 * d / den),
        "no_volume_change_gain_pp": float(100 * (v - d) / den),
        "best_scalar_pct": float(100 * sum(opt) / den),
        "partial_volume_path": path,
        "sign_days": int(np.sum((e > 0).all(1) | (e < 0).all(1))),
        "underestimated": int((net < 0).sum()),
        "net_mwh": float(net.sum()),
        "net_wape_signed": float(100 * net.sum() / den),
        "same_sign_20": int((np.sum(np.sign(e) == np.sign(net)[:, None], 1) >= 20).sum()),
        "scale_only_by_block_pct": (
            100 * abs(matched - a).reshape(-1, 4, 6).sum((0, 2)) / a.reshape(-1, 4, 6).sum((0, 2))
        ).tolist(),
        "level_normalized_hour_mae": abs(matched - a).mean(0).tolist(),
        "level_normalized_hour_bias": (matched - a).mean(0).tolist(),
    }


def comparison(loss, reference, w, days):
    diff = reference - loss
    ordered = np.argsort(-diff)
    ratio = (w @ diff) / (w @ reference)
    i, j = int(ordered[0]), int(ordered[-1])
    d = np.arange(len(days))

    def omit(ix):
        return float(100 * diff[ix].sum() / reference[ix].sum())

    return {
        "gain": omit(d),
        "mwh": float(diff.sum()),
        "win": int((diff > 1e-8).sum()),
        "loss": int((diff < -1e-8).sum()),
        "tie": int((abs(diff) <= 1e-8).sum()),
        "ci95": np.quantile(100 * ratio, [0.025, 0.975]).tolist(),
        "best": [str(days[i]), float(diff[i])],
        "worst": [str(days[j]), float(diff[j])],
        "ex_best": omit(ordered[1:]),
        "ex_top2": omit(ordered[2:]),
        "ex_top3": omit(ordered[3:]),
        "min_leave_week": min(omit((d < q) | (d >= q + 7)) for q in range(len(d) - 6)),
    }


def summarize(z):
    days = z["days"]
    y = z["actual"]
    pred = z["pred"]
    n = len(days)
    den = y.sum(1)
    assert (y > 0).all()
    err = pred - y[:, None, :]
    losses = abs(err).sum(2)
    rates = 100 * losses / den[:, None]
    w = block_weights(days)
    tail = ceil(n / 10)
    out = {
        "days": n,
        "from": str(days[0]),
        "through": str(days[-1]),
        "user_days": int(z["count"].sum()),
        "matched_mwh": float(den.sum()),
        "min_users": int(z["count"].min()),
        "max_users": int(z["count"].max()),
        "models": {},
    }
    for j, k in enumerate(METHODS):
        e = err[:, j]
        q = losses[:, j]
        blocks = abs(e).reshape(n, 4, 6).sum(2)
        a = y.reshape(n, 4, 6).sum(2)
        u = comparison(q, losses[:, 0], w, days)
        m = {
            "hourly": float(100 * q.sum() / den.sum()),
            "daily": float(100 * abs(e.sum(1)).sum() / den.sum()),
            "tail": float(np.sort(rates[:, j])[-tail:].mean()),
            "customer_wape": float(100 * z["gross"][:, j].sum() / z["energy"].sum()),
            "over10_blocks": int((blocks > 0.10 * a).sum()),
            "over10_hours": int((abs(e) > 0.10 * y).sum()),
            "pair": u,
        }
        if k in MAIN or k == "raw_tree":
            m.update(
                decomposition=counter(y, pred[:, j]),
                blocks_mwh=blocks.sum(0).tolist(),
                blocks_pct=(100 * blocks.sum(0) / a.sum(0)).tolist(),
                blocks_signed=e.reshape(n, 4, 6).sum((0, 2)).tolist(),
                hour_mae=abs(e).mean(0).tolist(),
                hour_net=e.mean(0).tolist(),
                tail_days=days[np.argsort(rates[:, j])[-tail:]].tolist(),
            )
        out["models"][k] = m
    ia = METHODS.index("ensemble")
    ij = METHODS.index("joint")
    out["joint_vs_level"] = comparison(losses[:, ij], losses[:, ia], w, days)
    out["cross_checks"] = {}
    for width in (3, 5, 10):
        v = block_weights(days, width=width)
        out["cross_checks"][str(width)] = {
            k: comparison(losses[:, METHODS.index(k)], losses[:, 0], v, days)["ci95"]
            for k in ("ensemble", "joint")
        }
    out["segments"] = {}

    def segment(key, ix):
        ref = losses[ix, 0].sum()
        out["segments"][key] = {
            "days": int(ix.sum()),
            "models": {
                k: {
                    "hourly": float(100 * losses[ix, METHODS.index(k)].sum() / den[ix].sum()),
                    "gain": float(100 * (1 - losses[ix, METHODS.index(k)].sum() / ref)),
                    "days_better": int((losses[ix, METHODS.index(k)] < losses[ix, 0] - 1e-8).sum()),
                }
                for k in (*MAIN, "raw_tree")
            },
        }

    if n == 185:
        for month in sorted({d[:7] for d in days}):
            segment(month, np.array([d.startswith(month) for d in days]))
    else:
        for lo, hi in ((3, 7), (8, 14), (15, 21), (22, 25), (8, 22), (23, 25), (8, 19), (20, 25)):
            ix = np.array([lo <= int(d[-2:]) <= hi for d in days])
            if ix.any():
                segment(f"{lo:02d}-{hi}", ix)
    return out


def timeline(z):
    rows = []
    for d, n, a, p, c in zip(z["days"], z["count"], z["actual"], z["pred"], z["predicted"], strict=True):
        values = {"day": str(d), "count": int(n), "predicted": int(c), "actual": a.tolist()}
        for k in MAIN:
            x = p[METHODS.index(k)]
            e = x - a
            daily = abs(e.sum())
            q = abs(e).sum()
            values[k] = {
                "forecast": x.tolist(),
                "total": float(x.sum()),
                "signed": float(e.sum()),
                "absolute": float(q),
                "intra": float(max(0, q - daily)),
                "hourly": float(100 * q / a.sum()),
                "daily": float(100 * daily / a.sum()),
                "shape": float(100 * abs(x / x.sum() * a.sum() - a).sum() / a.sum()),
            }
        rows.append(values)
    return rows


def run():
    sealed()
    groups = {k: summarize(z) for k, z in subsets()}
    assert groups["dec18"]["user_days"] == 8831
    for k, q in groups.items():
        print(k, *(round(q["models"][m]["hourly"], 4) for m in MAIN), flush=True)
    save(RESULT / "metrics.json", groups)
    save(RESULT / "daily.json", timeline(cube("dec")))


if __name__ == "__main__":
    run()
