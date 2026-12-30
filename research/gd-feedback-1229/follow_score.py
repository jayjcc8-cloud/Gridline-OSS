"""Evaluate revised hypotheses only on the original intersections. Keep dates and lags distinct."""

from __future__ import annotations

from math import ceil

import numpy as np
import review_pairs as rp
from boundary import end_day
from candidates import MEASURES
from data import DAY, save
from explain import names
from issue_follow import NAMES, load, verify_follow
from metrics import block_weights, comparison
from source_round import OUT, SECTIONS, WORK, freeze, read, workspace


def line(pair, v):
    a = pair.actual
    p = pair.fixed + v["weights"] * pair.movable
    assert np.isfinite(p).all() and p.min() > 0
    for i, k in enumerate(NAMES[:3]):
        np.testing.assert_allclose(
            p[i], pair.book()[MEASURES.index(k)], rtol=0, atol=1e-8
        )
    m = pair.z["mask"]
    if "increment" in v or pair.fr.day.month == 12:
        test = pair.fr.base[None, :, :] * np.where(
            m[None, :, None], v["weights"][:, None, :], 1.0
        )
        assert np.array_equal(
            test[:, ~m], np.broadcast_to(pair.fr.base[~m], test[:, ~m].shape)
        )
        np.testing.assert_allclose(test[:, pair.valid].sum(1), p, rtol=0, atol=1e-8)
        assert (
            abs((test[NAMES.index("timed")] - test[NAMES.index("edge")]).sum()) < 1e-8
        )
    return {
        "day": str(pair.fr.day),
        "n": int(pair.valid.sum()),
        "actual": a,
        "p": p,
        "last": end_day(pair.fr.day),
        "eve": end_day(pair.fr.day + DAY),
        "level": pair.common_ratio,
    }


def details(pair, v, record):
    fr = pair.fr
    assert record["last"] != record["eve"]
    k = "edge" if record["last"] else "eve"
    inc = v["increment"]
    hit = inc > 1e-9
    use = hit & pair.valid
    assert not (hit & ~pair.z["mask"]).any()
    top = np.argsort(-inc, kind="stable")[:2]
    assert hit[top].all()
    top_good = top[pair.valid[top]]
    gap = pair.y.sum(1) - pair.full_level
    shortfall = float(record["actual"].sum() - record["p"][1].sum())
    delta = float(
        (v["weights"][NAMES.index(k)] - v["weights"][1])
        @ fr.base[pair.z["mask"]].sum(0)
    )
    return {
        "day": str(fr.day),
        "lag": (fr.day - fr.end).days,
        "n": int(pair.valid.sum()),
        "references": v["reference_dates"].tolist(),
        "matched_mwh": float(record["actual"].sum()),
        "count": int(hit.sum()),
        "matched": int(use.sum()),
        "positive": int((gap[use] > 0).sum()),
        "gap": shortfall,
        "gap_hit": float(gap[use].sum()),
        "gap_top2": float(gap[top_good].sum()),
        "gap_others": float(gap[pair.valid & ~hit].sum()),
        "top2_covered": len(top_good),
        "proposal": float(inc.sum()),
        "top2": float(inc[top].sum()),
        "covered_proposal": float(inc[use].sum()),
        "after_cap": delta,
        "applied_scoring": float((record["p"][NAMES.index(k)] - record["p"][1]).sum()),
        "hourly": {
            name: float(
                100
                * abs(record["p"][NAMES.index(name)] - record["actual"]).sum()
                / record["actual"].sum()
            )
            for name in ("ensemble", "joint", "edge", "half", "minus2", "timed", "eve")
        },
        "improvement_mwh": float(
            abs(record["p"][1] - record["actual"]).sum()
            - abs(record["p"][NAMES.index(k)] - record["actual"]).sum()
        ),
    }


def summary(rows, full=False, methods=NAMES):
    n = len(rows)
    assert n > 0
    days = np.array([r["day"] for r in rows])
    assert (np.sort(days) == days).all() and len(set(days)) == n
    a = np.stack([r["actual"] for r in rows])
    p = np.stack([r["p"] for r in rows])
    den = a.sum()
    e = p - a[:, None, :]
    shape = p * (a.sum(1)[:, None] / p.sum(2))[:, :, None] - a[:, None, :]
    losses = abs(e).sum(-1)
    signed = e.sum(-1)
    idx = methods.index("joint")
    ref = losses[:, idx]
    result = {
        "days": n,
        "coverage": sum(r["n"] for r in rows),
        "den": float(den),
        "models": {},
    }
    if full:
        w = block_weights(days)
    for i, name in enumerate(methods):
        loss = losses[:, i]
        gain = ref - loss
        top = np.argmax(gain)
        m = {
            "hourly": float(100 * loss.sum() / den),
            "daily": float(100 * abs(signed[:, i]).sum() / den),
            "normalized": float(100 * abs(shape[:, i]).sum() / den),
            "net": float(signed[:, i].sum()),
            "tail": float(np.sort(100 * loss / a.sum(1))[-ceil(n / 10) :].mean()),
            "gain_mwh": float(gain.sum()),
            "win": int((gain > 1e-8).sum()),
            "loss": int((gain < -1e-8).sum()),
            "pp": float(100 * gain.sum() / den),
            "ex_best_pp": float(100 * (gain.sum() - gain[top]) / (den - a[top].sum()))
            if n > 1
            else None,
        }
        if full and i != idx:
            m["vs_joint"] = comparison(loss, ref, w, days)
        result["models"][name] = m
    return result


def focus(fr, z, v, labels):
    def value(i):
        history = fr.x[-7:, i].sum(1)
        return {
            "user": labels[fr.ids[i]],
            "last7": [
                None if not np.isfinite(x) else round(float(x), 4) for x in history
            ],
            "base": float(fr.base[i].sum()),
            "joint_share_total": float(fr.base[i].sum() * z["ratios"][1].mean()),
        }

    ranks = []
    for t, i in enumerate(v["new_index"][:5]):
        item = value(i)
        item.update(
            non_end_counts=v["new_counts"][t].tolist(),
            expected=float(v["new_mu"][t]),
            score=float(v["new_scores"][t]),
            low_threshold=float(0.35 * v["new_unit"][t]),
            high_threshold=float(1.3 * v["new_unit"][t]),
        )
        ranks.append(item)
    d = {
        "day": str(fr.day),
        "cutoff": fr.t.isoformat(),
        "through": str(fr.end),
        "review": ranks,
    }
    if end_day(fr.day):
        event = []
        for i in np.argsort(-v["increment"])[:5]:
            item = value(i)
            item.update(
                history=float(v["historical"][i]),
                count=int(v["count"][i]),
                hits=int(v["hits"][i]),
                proposed=float(v["increment"][i]),
                normal=float(v["typical"][i]),
            )
            event.append(item)
        d.update(
            calendar=event,
            dates=v["reference_dates"].tolist(),
            count=int((v["increment"] > 0).sum()),
            raw=float(v["increment"].sum()),
            applied=float(
                (v["weights"][NAMES.index("edge")] - v["weights"][1])
                @ fr.base[z["mask"]].sum(0)
            ),
        )
    return d


def run():
    with workspace():
        ledger = rp.validate()
        follow = verify_follow()
        raw, stable = rp.read_december()
        bank = freeze.bank_data()
        baselines = read(OUT / "metrics.json")
        result = {}
        events = {}
        for key in SECTIONS:
            allrows = []
            fixed = []
            diary = events[key] = []
            for pair, meta in zip(
                rp.matched(ledger, key, bank, raw), follow["batches"][key], strict=True
            ):
                v = load(key, pair.fr, pair.z, meta)
                rec = line(pair, v)
                allrows.append(rec)
                if key == "dec":
                    fixed.append(line(pair.restrict(stable), v))
                if rec["last"] or rec["eve"]:
                    diary.append(details(pair, v, rec))
            if key == "dec":
                assert not diary
                for k, items in (
                    ("dec23", allrows),
                    ("fixed23", fixed),
                    ("fixed18", fixed[-18:]),
                ):
                    result[k] = summary(items)
                rows = all_dec = allrows[-18:]
                result["no_fallback"] = summary(rows[:-3])
                name = "dec18"
            else:
                rows = allrows
                name = key
                result[key + "_end"] = summary([r for r in rows if r["last"]])
                result[key + "_eve"] = summary([r for r in rows if r["eve"]])
                result[key + "_others"] = summary([r for r in rows if not r["last"]])
                assert (
                    result[key + "_end"]["days"] == 6
                    and result[key + "_others"]["days"] == 179
                )
            s = result[name] = summary(rows, True)
            s["caps"] = {
                k: sum(k in x["cap"] for x in follow["batches"][key][-len(rows) :])
                for k in NAMES
            }
            np.savez(
                WORK / (key + "-extended.npz"),
                days=[r["day"] for r in rows],
                actual=[r["actual"] for r in rows],
                pred=[r["p"] for r in rows],
            )
            if key != "dec":
                s["months"] = {
                    mo: summary([r for r in rows if r["day"].startswith(mo)])
                    for mo in sorted({r["day"][:7] for r in rows})
                }
            for m in NAMES[:3]:
                assert (
                    abs(
                        s["models"][m]["hourly"]
                        - baselines[name]["models"][m]["hourly"]
                    )
                    < 1e-8
                )
            print(name, *(f"{k} {v['hourly']:.4f}" for k, v in s["models"].items()))
        extras = {(m["key"], m["day"]): m for m in follow["special"]}
        original = {}
        for key, fr, z in rp.special(ledger):
            v = load(key, fr, z, extras[key, str(fr.day)])
            r = line(rp.december(fr, z, raw), v)
            if key == "alt":
                result["alt23"] = summary(
                    [r if x["day"] == r["day"] else x for x in all_dec]
                )
            else:
                original.setdefault(r["day"], []).append((fr.t, r))
        for s, j in (("first", 0), ("last", -1)):
            result[s] = summary(
                [
                    sorted(original[d], key=lambda x: x[0])[j][1]
                    for d in sorted(original)
                ]
            )
        people = names()
        future = [
            focus(fr, z, load(key, fr, z, extras[key, str(fr.day)]), people)
            for key, fr, z in rp.special(ledger, True)
        ]
        assert len(future) == 2
        save(OUT / "extensions.json", result)
        save(OUT / "month_ends.json", {k: v for k, v in events.items() if v})
        save(OUT / "review_list.json", future)


if __name__ == "__main__":
    run()
