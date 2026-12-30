"""Explain gains without changing a forecast. All shuffles and omissions are post-hoc tests."""

from __future__ import annotations

import numpy as np
import review_pairs as rp
from candidates import MEASURES as M
from data import DAY, ROOT, hashfile, save
from predict_total import MAX_LEVEL as LIMIT
from source_round import OUT, SECTIONS, freeze, read, workspace

ROSTER = ROOT / "private-data/guangdong/users/2026-12/roster.json"
CHECK = ("change", "increase", "decrease", "simple", "risk", "mad", "double")


def names():
    roster = read(ROSTER)
    assert roster["known_at"] == "2026-12-01T16:31:00+08:00"
    g = {v["user_code"]: v["profile"]["source_names"][0] for v in roster["records"]}
    assert len(g) == 520
    return g


def adjustments(pair):
    z = pair.z
    active = z["mask"]
    bracket = pair.fr.base.sum(1)
    mean = (z["probability"] * z["means"]).sum(-1)
    a = z["change"] * 0.5
    out = {
        "change": a,
        "increase": a.clip(min=0),
        "decrease": a.clip(max=0),
        "simple": 0.5 * z["raw"],
        "double": (pair.common_ratio - 1) * active * bracket,
    }
    for i, k in enumerate(("risk", "mad")):
        shift = out[k] = np.zeros_like(a)
        sel = z["idx"][i]
        shift[sel] = mean[i] - pair.full_level[sel]
    assert set(out) == set(CHECK)
    return out


def observation(pair, people=None):
    fr, z = pair.fr, pair.z
    y = pair.y.sum(1)
    old = pair.full_level
    curve = pair.book()
    residual = pair.actual - pair.fixed - pair.movable * pair.common_ratio
    moves = adjustments(pair)
    errors = abs(curve - pair.actual).sum(1)
    output = {
        "day": str(fr.day),
        "end": (fr.day + DAY).day == 1,
        "exposure": pair.exposure,
        "actual": pair.actual.sum(),
        "residual": residual,
        "movable": pair.movable,
        "common": pair.common_ratio,
        "loss": errors,
        "signals": {},
    }
    for name in CHECK:
        amt = moves[name]
        ratio = pair.common_ratio + amt.sum() / pair.exposure
        j = M.index(name)
        assert abs(z["ratios"][j].mean() - np.clip(ratio, 1 - LIMIT, 1 + LIMIT)) < 1e-10
        ok = (abs(amt) > 1e-9) & pair.valid
        miss = (abs(amt) > 1e-9) & ~pair.valid
        diff = y[ok] - old[ok]
        adjustment = amt[ok]
        residuals = diff - adjustment
        output["signals"][name] = np.array(
            [
                amt.sum(),
                ok.sum(),
                miss.sum(),
                adjustment.sum(),
                diff.sum(),
                abs(diff).sum(),
                abs(residuals).sum(),
                abs(diff.sum()),
                abs(residuals.sum()),
                (diff * adjustment > 0).sum(),
                abs(amt[miss]).sum(),
                (adjustment > 0).sum(),
                abs(adjustment).sum(),
            ]
        )
        if people is not None and name in people:
            ix = np.flatnonzero(abs(amt) > 1e-9)
            remove = (ratio - amt[ix] / pair.exposure).clip(1 - LIMIT, 1 + LIMIT)
            deleted = pair.fixed + remove[:, None] * pair.movable
            uplift = abs(deleted - pair.actual).sum(1) - errors[j]
            for i, change in zip(ix, uplift, strict=True):
                available = pair.valid[i]
                people[name].setdefault(fr.ids[i], np.zeros(7))[:] += np.array(
                    [
                        1,
                        available,
                        amt[i],
                        (y[i] - old[i]) if available else 0,
                        change,
                        abs(y[i] - old[i]) - abs(y[i] - old[i] - amt[i])
                        if available
                        else 0,
                        float(available and (y[i] - old[i]) * amt[i] > 0),
                    ]
                )
    return output


def compare(rows):
    n = len(rows)
    den = sum(r["actual"] for r in rows)
    exposures = np.array([r["exposure"] for r in rows])
    common = np.array([r["common"] for r in rows])
    residual = np.array([r["residual"] for r in rows])
    movable = np.array([r["movable"] for r in rows])
    losses = np.stack([r["loss"] for r in rows])
    assert np.max(abs(abs(residual).sum(1) - losses[:, 1])) < 1e-7
    gap = residual.sum(1)
    out = {
        "days": n,
        "actual": float(den),
        "shortfall": float(gap.sum()),
        "level": float(100 * losses[:, 1].sum() / den),
        "joint": float(100 * losses[:, 3].sum() / den),
        "signals": {},
    }
    for k in CHECK:
        sig = np.stack([r["signals"][k] for r in rows])
        rate = sig[:, 0] / exposures

        # Exact mean over all date permutations. Every date receives every rate once.
        # Use the same cap on each date. Neither comparison is an executable forecast.
        def loss(shift):
            adjusted = (common[:, None] + shift).clip(1 - LIMIT, 1 + LIMIT) - common[
                :, None
            ]
            return abs(
                residual[:, None, :] - adjusted[:, :, None] * movable[:, None, :]
            ).sum(-1)

        permutation = loss(rate[None, :])
        fixed = loss(rate.mean())
        np.testing.assert_allclose(
            permutation.diagonal(), losses[:, M.index(k)], rtol=0, atol=1e-7
        )
        totals = dict(
            zip(
                [
                    "delta",
                    "matched",
                    "absent",
                    "delta_matched",
                    "gap_matched",
                    "before_l1",
                    "after_l1",
                    "group_abs_before",
                    "group_abs_after",
                    "right_direction",
                    "delta_abs_absent",
                    "up",
                    "absolute_matched",
                ],
                sig.sum(0).tolist(),
                strict=True,
            )
        )
        centered_gap = gap / exposures
        corr = (
            float(np.corrcoef(rate, centered_gap)[0, 1])
            if min(rate.std(), centered_gap.std()) > 1e-10
            else None
        )
        value = float(100 * permutation.trace() / den)
        out["signals"][k] = {
            "actual": value,
            "constant": float(100 * fixed.sum() / den),
            "permuted": float(100 * permutation.mean(1).sum() / den),
            "rate_mean": float(rate.mean()),
            "corr": corr,
            "gain_mwh": float(losses[:, 1].sum() - permutation.trace()),
            "selected": totals,
        }
    return out


def influential(people, labels, stats):
    out = {}
    for method, records in people.items():

        def row(code, records=records):
            a = dict(
                zip(
                    [
                        "days",
                        "matched",
                        "shift",
                        "shortfall",
                        "if_removed_extra_mwh",
                        "local_mae_gain",
                        "correct",
                    ],
                    records[code].tolist(),
                    strict=True,
                )
            )
            return dict(name=labels[code], **a)

        ranked = sorted(records, key=lambda u: records[u][4], reverse=True)
        out[method] = {
            "unique": len(records),
            "positive": sum(1 for u in ranked if records[u][4] > 1e-7),
            "first": [row(c) for c in ranked[:5]],
            "last": [row(c) for c in ranked[-3:]],
            "without_most_helpful": stats["signals"][method]["actual"]
            + 100 * records[ranked[0]][4] / stats["actual"],
        }
    return out


def run():
    with workspace():
        ledger = rp.validate()
        raw, _ = rp.read_december()
        bank = freeze.bank_data()
        labels = names()
        result = {"roster": hashfile(ROSTER)}
        for key in SECTIONS:
            people = (
                {x: {} for x in ("change", "increase", "decrease", "risk", "simple")}
                if key == "dec"
                else None
            )
            rows = [
                observation(pair, people)
                for pair in rp.matched(ledger, key, bank, raw)
                if key != "dec" or pair.fr.day.day >= 8
            ]
            name = "dec18" if key == "dec" else key
            score = result[name] = compare(rows)
            if people:
                result["omissions"] = influential(people, labels, score)
            else:
                result[name + "-end"] = compare([r for r in rows if r["end"]])
                result[name + "-ordinary"] = compare([r for r in rows if not r["end"]])
            print(
                name,
                "actual | constant | shuffled | corr | shift on matched | shortfall on matched | abs improvement firm use | abs improvement group",
            )
            for k, x in score["signals"].items():
                s = x["selected"]
                print(
                    k,
                    *[
                        round(v, 3)
                        for v in (
                            x["actual"],
                            x["constant"],
                            x["permuted"],
                            x["corr"],
                            s["delta_matched"],
                            s["gap_matched"],
                            s["before_l1"] - s["after_l1"],
                            s["group_abs_before"] - s["group_abs_after"],
                        )
                    ],
                )
        save(OUT / "attribution.json", result)


if __name__ == "__main__":
    run()
