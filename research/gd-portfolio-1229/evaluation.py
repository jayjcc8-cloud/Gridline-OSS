"""Independent post-forecast join. Keep settlement data out of forecast construction."""

from __future__ import annotations

from datetime import date, datetime

import numpy as np
from data import (
    ASOF,
    BOOK,
    FIRST,
    M,
    check,
    digest,
    f,
    fingerprint,
    hashfile,
    pack,
    reader,
    save,
)
from frames import load_npz
from freeze import KEYS, bank_data, entries, versions
from inputs_local import OLD, RESULT, WORK, outputs, read
from predict_total import METHODS


def sealed():
    outputs()
    record = read(RESULT / "frozen.json")
    assert record["code"] == versions() and record["methods"] == list(METHODS)
    assert hashfile(OLD / "sealed.json") == record["old"]
    return record


def forecasts(key, day, rec, fr):
    assert rec["day"] == day == str(fr.day)
    assert rec["inputs"] == fr.signature() and rec["anchor"] == digest(p=fr.base)
    assert str(fr.end) == rec["through"] and rec["universe"] == digest(ids=fr.ids)
    assert rec["train"] <= rec["through"] < rec["day"]
    z = load_npz(WORK / key / (day + ".npz"))
    m, w = z["mask"], z["ratios"]
    assert rec["active"] == m.sum() and rec["protected"] == (~m).sum() and not (m & fr.lock).any()
    assert rec["mask"] == digest(m=m) and rec["pred"] == digest(ratios=w)
    assert w.shape == (len(METHODS), 24)
    return m, w


def december_labels():
    labels = {}
    eligible = []
    with reader() as c:
        check(c)
        for info in read(OLD / "inputs.json"):
            day = info["day"]
            d = date.fromisoformat(day)
            if d > ASOF.date():
                continue
            t = datetime.fromisoformat(info["cutoff"])
            src, roster = f.pattern_inputs._inputs(c, M, BOOK, d, t, None)
            users = set(roster["members"])
            assert len(users) == info["roster"] == 520 and src["revision"] == info["revision"]
            assert datetime.fromisoformat(src["available_at"]) <= t
            lab, ys, issues = f.similar_pairs.received_labels(c, M, d, ASOF, "settlement_user", users)
            assert (
                lab["revision"] == 28 and users == ys.keys() | issues.keys() and not issues.keys() & ys.keys()
            )
            labels[day] = (users, ys)
            ids = load_npz(WORK / "inputs" / f"{day}.npz")["ids"]
            assert set(ids) <= users and len(ids) == info["predicted"]
            eligible.append(set(ids) & ys.keys())
    fixed = set.intersection(*eligible)
    assert len(fixed) == 448
    return labels, fixed


def information_probes(fr, m, g, y):
    # A per-user thought experiment. Choose users using only the forecast and its history.
    act = y[g].sum(0)
    p = fr.base[g].sum(0)
    total = fr.base.sum(1)
    err = (fr.base[g] - y[g]).sum(1)
    signed = np.sign(err.sum())
    history = fr.x[-28:].sum(2)
    center = np.nanmedian(history[:, m], axis=0)
    variability = np.zeros(len(m))
    variability[m] = np.nanmedian(abs(history[:, m] - center), axis=0)
    out = {}
    for key, rank in (("volume", total), ("variability", variability)):
        order = np.argsort(-np.where(m & (total > 1e-8), rank, -np.inf), kind="stable")
        for k in (1, 5, 10, 20, 50, 100):
            top = order[:k]
            assert m[top].all() and (total[top] > 0).all()
            sel = np.isin(np.flatnonzero(g), top)
            obs = top[g[top]]
            # Forecast the same shares for positive profiles. Unusable actual daily totals stay unchanged.
            valid = obs[y[obs].sum(1) >= 0]
            delta = y[valid].sum(1) - total[valid]
            profiles = fr.base[valid] / total[valid, None]
            corrected = p + delta @ profiles
            out[f"{key}_{k}"] = [
                float(abs(corrected - act).sum()),
                float(abs(corrected.sum() - act.sum())),
                float(total[g][sel].sum()),
                float(signed * err[sel].sum()),
                len(valid),
            ]
    return out


def row(fr, g, y, m, w, r, *, test=False):
    # Everyone on the scored set is shared. The denominator is absolute aggregate actual per hour.
    assert int(g.sum()) == r["n"] and fingerprint(fr.ids[g].tolist()) == r["users_sha"]
    assert np.isfinite(y[g]).all() and not fr.lock[m].any()
    a = y[g].sum(0)
    p = fr.base[g]
    active = m[g]
    move = p[active].sum(0)
    fixed = p[~active].sum(0)
    pred = w * move + fixed
    assert np.isfinite(pred).all() and a.min() > 0 and pred.min() > 0
    assert abs(abs(a).sum() - r["energy"]) < 1e-7
    assert abs(abs(pred[0] - a).sum() - r["scores"]["base"]["absolute"]) < 1e-7
    assert abs(abs(p - y[g]).sum() - r["scores"]["base"]["gross"]) < 1e-7
    if "actual_hour" in r:
        np.testing.assert_allclose(a, r["actual_hour"], rtol=0, atol=1e-8)
        np.testing.assert_allclose(pred[0] - a, r["err_hour"]["base"], rtol=0, atol=1e-8)
    if test:
        # Independent materialization of the per-user transport.
        for i in range(len(w)):
            q = fr.base.copy()
            q[m] *= w[i]
            np.testing.assert_array_equal(q[~m], fr.base[~m])
            np.testing.assert_allclose(q[g].sum(0), pred[i], rtol=0, atol=1e-8)
            if METHODS[i].endswith("shape"):
                assert abs(q.sum() - fr.base.sum()) < 1e-8
    gross = (
        np.abs(w[:, None, :] * p[None, active] - y[g][None, active]).sum((1, 2))
        + abs(p[~active] - y[g][~active]).sum()
    )
    return (str(fr.day), int(g.sum()), a, pred, gross, float(abs(y[g]).sum()), len(fr.ids))


def join():
    ledger = sealed()
    labels, fixed = december_labels()
    bank = bank_data()
    pos = {v: k for k, v in enumerate(bank["ids"])}
    results = {}
    probes = []
    old_fixed = read(OLD / "measured-fixed.json")
    results["fixed"] = []
    for key in KEYS:
        rows = []
        control = read(OLD / f"measured-{key}.json")
        for j, ((fr, common), info, r) in enumerate(
            zip(entries(key, bank), ledger["records"][key], control, strict=True)
        ):
            day = r["day"]
            m, w = forecasts(key, day, info, fr)
            if key == "dec":
                users, ys = labels[day]
                assert users.issuperset(fr.ids)
                y = np.array([ys.get(u, [np.nan] * 24) for u in fr.ids], float)
                g = np.isfinite(y).all(1)
                assert fingerprint([[u, list(map(str, ys[u]))] for u in fr.ids[g]]) == r["label_digest"]
                same = np.isin(fr.ids, list(fixed))
                assert (same <= g).all() and same.sum() == 448
                assert digest(ids=fr.ids[same], y=y[same]) == old_fixed[j]["label_digest"]
                results["fixed"].append(row(fr, same, y, m, w, old_fixed[j]))
                probes.append({"day": day, "signals": information_probes(fr, m, g, y)})
            else:
                y = bank["loads"][(fr.day - FIRST).days, [pos[u] for u in fr.ids]]
                g = common & np.isfinite(y).all(1)
                assert digest(ids=fr.ids[g], actual=y[g]) == r["label_digest"]
            rows.append(row(fr, g, y, m, w, r, test=key == "dec" or j % 20 == 0))
        results[key] = rows
        print("paired", key, len(rows), sum(t[1] for t in rows), flush=True)
    names = ["days", "count", "actual", "pred", "gross", "energy", "predicted"]
    sigs = {}
    for k, rows in results.items():
        cube = dict(zip(names, map(np.array, zip(*rows, strict=True)), strict=True))
        sigs[k] = digest(**cube)
        pack(WORK / f"{k}-scores.npz", **cube)
    save(WORK / "plans.json", probes)
    save(
        WORK / "score-seals.json",
        {"frozen": hashfile(RESULT / "frozen.json"), "scores": sigs, "probes": hashfile(WORK / "plans.json")},
    )
    return sigs


if __name__ == "__main__":
    join()
