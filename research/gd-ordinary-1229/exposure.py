"""Accounting for the audited portfolio gap, not estimates of an independent user model."""

import basis
import explain
import frames
import normal
import numpy as np
import signals
import trial
from basis import OUT, PRIOR, read
from data import hashfile, save

EPS = 1e-7


def count(a):
    return int(np.count_nonzero(a))


def signed(x):
    return {
        "under": count(x > EPS),
        "over": count(x < -EPS),
        "even": count(abs(x) <= EPS),
        "short": float(x[x > EPS].sum()),
        "excess": float(-x[x < -EPS].sum()),
        "net": float(x.sum()),
    }


def panel(db, raw):
    ids = db[5][0].ids
    assert len(ids) == 520 and all(np.array_equal(r[0].ids, ids) for r in db[5:])
    assert all(len(r[0].ids) == 499 for r in db[:5])
    size = (len(db), len(ids))
    ds = np.array([str(fr.day) for fr, *_ in db])
    y, p, o, b = [np.full(size, np.nan) for _ in range(4)]
    mask, lock = [np.zeros(size, bool) for _ in range(2)]
    for i, (fr, m, pred, old, base) in enumerate(db):
        col = np.searchsorted(ids, fr.ids)
        assert np.array_equal(ids[col], fr.ids)
        y[i, col] = basis.actual(fr, raw).sum(1)
        mask[i, col] = m
        lock[i, col] = fr.lock
        for dest, src in zip((p, o, b), (pred, old, base), strict=True):
            dest[i, col] = src.sum(1)
    assert np.all(np.isfinite(p) | ~np.isfinite(y))
    return ids, ds, y, p, o, b, mask, lock


def fixed_groups(fr):
    info = signals.statistics(signals.daily(fr))
    order = np.argsort(-info["size"], kind="stable")
    assert np.isfinite(info["size"][order[:100]]).all()
    groups = {k: signals.rank(v) for k, v in info.items()}
    groups["mid"] = np.isin(np.arange(len(order)), order[20:100])
    groups["tail"] = np.isin(np.arange(len(order)), order[100:])
    assert np.all(groups["size"].astype(int) + groups["mid"] + groups["tail"] == 1)
    return info, groups


def attribution(y, p, groups, include=True, details=False):
    g = np.isfinite(y) & np.isfinite(p) & include
    observed = g.any(0)
    # Contributions sum only over the observed records. Missing days retain their own flag.
    err = np.where(g, y - p, np.nan)
    e = np.nansum(err, 0)
    d = np.nansum(err, 1)
    assert abs(d.sum() - e.sum()) < EPS
    net = signed(e[observed])
    result = {
        "cases": int(g.sum()),
        "entities": int(observed.sum()),
        "all_days": count(g.all(0)),
        "actual": float(y[g].sum()),
        "predicted": float(p[g].sum()),
        "customers": net,
        "by_day": signed(d),
        "records": signed(err[g]),
        "daily_majority": int(((err > EPS).sum(1) > (err < -EPS).sum(1)).sum()),
    }
    order = np.argsort(-np.where(observed, e, -np.inf), kind="stable")[
        : count(observed)
    ]
    assert len(order) > 100 and e[order[49]] > 0 and e[order[-20]] < 0

    def group(use):
        t = g & use
        z = np.nansum(np.where(t, err, np.nan), 1)
        a = float(y[t].sum())
        v = t.any(0)
        pos = float(e[v & (e > EPS)].sum())
        out = {
            "n": int(v.sum()),
            "cases": int(t.sum()),
            "actual": a,
            "net": float(z.sum()),
            "under": count(v & (e > EPS)),
            "net_share": float(100 * z.sum() / d.sum()),
            "positive_share": 100 * pos / net["short"],
            "gap_rate_pct": 100 * float(z.sum()) / a if a else None,
            "days_short": count(z > EPS),
            "on_short_days": float(z[d > 0].sum()),
            "on_excess_days": float(z[d < 0].sum()),
            "share_of_short_days": 100
            * float(z[d > 0].sum())
            / result["by_day"]["short"],
        }
        if details:
            out.update(
                daily=z.tolist(),
                both_halves=count(
                    v & (np.nansum(err[:9], 0) > EPS) & (np.nansum(err[9:], 0) > EPS)
                ),
                first=float(z[:9].sum()),
                second=float(z[9:].sum()),
                post20=count(v[order[:20]]),
            )
        return out

    selected = {}
    for n in (1, 5, 10, 20, 50):
        selected["top" + str(n)] = np.isin(np.arange(len(e)), order[:n])
    selected.update(
        no10=~selected["top10"],
        no20=~selected["top20"],
        trim20=np.isin(np.arange(len(e)), order[20:-20]),
        bottom20=np.isin(np.arange(len(e)), order[-20:]),
    )
    bunch = selected | groups
    result["groups"] = {
        k: group(v)
        for k, v in bunch.items()
        if details
        or k in ("top10", "top20", "no20", "size", "volatility", "rise", "mid", "tail")
    }
    chosen = result["groups"]
    assert abs(sum(chosen[k]["net"] for k in ("size", "mid", "tail")) - d.sum()) < EPS
    assert abs(chosen["top20"]["net"] + chosen["no20"]["net"] - d.sum()) < EPS
    if details:
        result.update(
            daily=d.tolist(),
            counts=(err > EPS).sum(1).tolist(),
            higher=(err < -EPS).sum(1).tolist(),
            daily_cases=g.sum(1).tolist(),
            majority_short=count(((err > EPS).sum(1) > (err < -EPS).sum(1)) & (d > 0)),
            always_low=count(g.all(0) & (err > EPS).all(0)),
            always_high=count(g.all(0) & (err < -EPS).all(0)),
        )
        for n in (10, 20, 50):
            risk = np.argsort(-abs(e), kind="stable")[:n]
            result["groups"][f"absolute{n}"] = group(np.isin(np.arange(len(e)), risk))
    return result, order


def december(raw, fixed, db=None):
    if db is None:
        db = list(basis.december())
    ids, ds, y, p, o, b, active, lock = panel(db, raw)
    fr = db[5][0]
    start = fr.day
    assert str(start) == "2026-12-08" and str(fr.end) == "2026-12-03"
    info, groups = fixed_groups(fr)
    nm = explain.names()
    assert len(set(nm.values())) == len(ids) == len(nm)
    assert hashfile(normal.PLAN) == normal.PLAN_SHA
    codes = {row["c"] for row in read(normal.PLAN)["rows"]}
    groups["metering"] = np.isin(ids, list(codes))
    groups["unknown_size"] = ~np.isfinite(info["size"])
    assert groups["metering"].sum() == 8
    result = {}
    main = slice(5, None)
    for tag, slc, base, include in (
        ("dec18", main, p, True),
        ("fixed18", main, p, np.isin(ids, list(fixed))),
        ("complete18", main, p, np.isfinite(y[main]).all(0)),
        ("dec23", slice(None), p, True),
        ("dec15", slice(5, -3), p, True),
        ("uncorrected", main, o, True),
        ("workbench", main, b, True),
    ):
        # First-day ranking is unavailable for the first five days. Use the 3rd for the extended comparison.
        pick = groups
        if tag == "dec23":
            initial = db[0][0]
            _, sets = fixed_groups(initial)
            pick = {k: np.isin(ids, initial.ids[v]) for k, v in sets.items()}
            pick["tail"] = ~(pick["size"] | pick["mid"])
        s, order = attribution(
            y[slc], base[slc], pick, include, details=(tag == "dec18")
        )
        if tag in ("dec18", "dec23", "dec15", "fixed18"):
            ref = read(PRIOR)["scores"][tag]
            assert s["cases"] == ref["coverage"] and abs(s["actual"] - ref["den"]) < EPS
            assert abs(s["customers"]["net"] + ref["models"]["both"]["net"]) < EPS
        if tag == "dec18":
            main_order = order
        result[tag] = s
    y, p, o, b, active, lock = (a[5:] for a in (y, p, o, b, active, lock))
    g = np.isfinite(y)
    e = y - p
    assert count(~g) == 529 and count(~g.any(0)) == 24
    assert (
        count((abs(np.nansum(e, 0)) <= EPS) & g.any(0))
        == count((p == 0).all(0) & (y == 0).all(0))
        == 12
    )
    result["check"] = {
        k: {"n": count(g & v), "net": float(e[g & v].sum())}
        for k, v in {
            "protected": ~active,
            "lock": lock,
            "pred_zero": p == 0,
            "actual_zero": y == 0,
            "actual_negative": y < 0,
            "unknown": ~np.isfinite(info["size"]),
        }.items()
    }
    k = 5
    result["dates"] = [
        {
            "day": ds[j + k],
            "through": str(item[0].end),
            "gap": (item[0].day - item[0].end).days,
            "revision": basis.jobs()[j + k]["revision"],
        }
        for j, item in enumerate(db[5:])
    ]
    ranks = {
        k: np.argsort(np.argsort(-a, kind="stable"), kind="stable") + 1
        for k, a in info.items()
    }

    def person(i):
        ix = g[:, i]
        d = e[ix, i]
        target = dict(
            name=nm[ids[i]],
            observed=int(ix.sum()),
            actual=float(y[ix, i].sum()),
            forecast=float(p[ix, i].sum()),
            net=float(d.sum()),
            old=float((y[ix, i] - o[ix, i]).sum()),
            workbench=float((y[ix, i] - b[ix, i]).sum()),
            under=count(d > EPS),
            first=float(np.nansum(e[:9, i])),
            second=float(np.nansum(e[9:, i])),
            **{
                k + "_rank": int(a[i]) if np.isfinite(info[k][i]) else None
                for k, a in ranks.items()
            },
        )
        if i in main_order[:3]:
            previous = fr.x[-31:-4, i].sum(1)
            target.update(
                previous_median=float(np.nanmedian(previous)),
                previous_max=float(np.nanmax(previous)),
                first3=fr.x[-3:, i].sum(1).tolist(),
                expected=p[ix, i].tolist(),
                observed_mwh=y[ix, i].tolist(),
            )
        return target

    result["positive"] = [person(i) for i in main_order[:20]]
    result["negative"] = [person(i) for i in main_order[-5:][::-1]]
    result["daily_gap"] = {
        str(v): signed(np.nansum(e, 1)[[r["gap"] == v for r in result["dates"]]])
        for v in (5, 6, 7)
    }
    result["delayed"] = []
    for j in (9, 14):
        f = db[5 + j][0]
        prev = [d[0].day for d in db[5 : 5 + j] if d[0].day <= f.end]
        ix = [(d - f.day).days + 56 for d in prev]
        earlier = f.x[ix].sum(2) - p[: len(ix)]
        s = np.nansum(earlier, 0)
        pick = signals.rank(
            np.where((s > 0) & (np.isfinite(earlier).sum(0) >= 3), s, np.nan)
        )
        assert pick.sum() == 20
        gaps = np.nansum(e[j:, pick], 0)
        result["delayed"].append(
            {
                "start": str(f.day),
                "through": str(f.end),
                "n": len(ix),
                "prior": float(s[pick].sum()),
                "later": signed(gaps),
                "book": float(np.nansum(e[j:])),
            }
        )
    return result


def movement_scores(key, bank, raw):
    """Separate the selected group's gaps from the remainder. All oracle rows use labels."""
    methods = ("joint", "size", "volatility", "rise", "lag20", "step", "up")
    dates = []
    state = {k: [] for k in methods[1:]}
    oracle = []
    for fr, m, p, g, y, z in trial.join(bank, key, raw, "changes", signals.FIRST_ROUND):
        if key == "dec" and fr.day.day < 8:
            continue
        dates.append(str(fr.day))
        total = p[g].sum(0)
        truth = y[g].sum(0)
        e = (y - p).sum(1)
        curves = [total]
        for k, entries in state.items():
            if k == "step":
                selected = abs(z["move"]) > 1e-8
            elif k == "up":
                selected = z["move"] > 1e-8
            else:
                selected = z[k]
            chosen = g & selected
            gap = e[chosen].sum()
            # Counterfactual on the scored intersection only, never a forecast.
            corrected = chosen & m & (p.sum(1) > 1e-8) & (y.sum(1) >= 0)
            rescaled = (
                p[corrected] * (y[corrected].sum(1) / p[corrected].sum(1))[:, None]
            )
            q = total + rescaled.sum(0) - p[corrected].sum(0)
            assert abs(q.sum() - total.sum() - e[corrected].sum()) < EPS
            assert q.min() > 0
            curves.append(q)
            adjustment = (z["levels"][signals.FIRST_ROUND.index(k)] - 1) * p[
                g & m
            ].sum()
            entries.append(
                [
                    selected.sum(),
                    chosen.sum(),
                    corrected.sum(),
                    y[chosen].sum(),
                    gap,
                    e[g & ~selected].sum(),
                    e[g].sum(),
                    adjustment,
                    abs(e[g]).sum(),
                    (e[chosen] > EPS).sum(),
                    (e[chosen] < -EPS).sum(),
                    (e[g] > EPS).sum(),
                    (e[g] < -EPS).sum(),
                ]
            )
        oracle.append(
            {
                "day": str(fr.day),
                "n": int(g.sum()),
                "actual": truth,
                "p": np.stack(curves),
            }
        )
    s = trial.score(oracle, methods)
    out = {}
    for k, rows in state.items():
        x = np.array(rows)
        delta = x[:, 7]
        gap = x[:, 4]
        other = x[:, 5]
        all_gap = x[:, 6]
        np.testing.assert_allclose(gap + other, all_gap, rtol=0, atol=EPS)
        r = s["models"][k]
        out[k] = {
            "days": len(x),
            "selected_days": count(x[:, 0] > 0),
            "selected": int(x[:, 0].sum()),
            "scored": int(x[:, 1].sum()),
            "rescaled": int(x[:, 2].sum()),
            "actual": float(x[:, 3].sum()),
            "net": float(gap.sum()),
            "other": float(other.sum()),
            "positive_group_days": count(gap > EPS),
            "adjustment": float(delta.sum()),
            "corr_selected": float(np.corrcoef(delta, gap)[0, 1]),
            "corr_rest": float(np.corrcoef(delta, other)[0, 1]),
            "corr_book": float(np.corrcoef(delta, all_gap)[0, 1]),
            "rest_opposite": count(gap * other < -EPS),
            "selected_savings": float((abs(gap) - abs(gap - delta)).sum()),
            "oracle_hourly": r["hourly"],
            "oracle_daily": r["daily"],
            "oracle_tail": r["tail"],
        }
    vote = x[:, 11] / np.maximum(1, x[:, 11] + x[:, 12])
    out["book"] = {
        "under_days": count(all_gap > EPS),
        "short": float(all_gap.sum()),
        "hourly": s["models"]["joint"]["hourly"],
        "daily": s["models"]["joint"]["daily"],
        "corr_same_day": float(np.corrcoef(vote, all_gap)[0, 1]),
        "gross": float(x[:, 8].sum()),
        "absolute": float(abs(all_gap).sum()),
        "daily_votes_short": float(vote[all_gap > EPS].mean()),
        "daily_votes_over": float(vote[all_gap < -EPS].mean()),
    }
    return out


def run():
    with basis.workspace():
        bank = frames.load_bank()
        raw, fixed = basis.labels()
        result = december(raw, fixed)
        result["moving"] = {k: movement_scores(k, bank, raw) for k in trial.KEYS}
        for k, summary in result["moving"].items():
            label = "dec18" if k == "dec" else k
            ref = read(OUT / "changes.json")["scores"][label]["models"]
            assert abs(summary["book"]["short"] + ref["joint"]["net"]) < 1e-7
            for tag, v in summary.items():
                if tag == "book":
                    continue
                assert abs(v["adjustment"] - ref[tag]["total_change"]) < EPS
                assert abs(v["net"] + v["other"] - summary["book"]["short"]) < EPS
            print(k, summary["book"])
        save(OUT / "exposure.json", result)


if __name__ == "__main__":
    run()
