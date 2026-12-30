"""Joint risks of adding the same evidence twice. No tuning on the scored dates."""

from datetime import date

import anchor_review
import archive
import basis
import collective
import diagnostics
import frames
import labs
import numpy as np
import overlap as ov
import signals
import trial
from data import digest, save
from inputs_local import read

J = ov.INDEX
NAMES = ov.METHODS


def robustness(rows, first, second):
    dates = [r["day"] for r in rows]
    when = np.array([date.fromisoformat(ds).toordinal() for ds in dates])
    actual = np.stack([r["actual"] for r in rows])
    p = np.stack([r["p"] for r in rows])
    dif = abs(p - actual[:, None, :])
    hours = dif[:, first] - dif[:, second]
    gap = hours.sum(1)
    base = dif[:, first].sum(1)

    def rel(use):
        return float(100 * gap[use].sum() / base[use].sum())

    omit = np.argsort(-gap, kind="stable")[2:]
    weeks = [
        (rel((when < d) | (when >= d + 7)), str(date.fromordinal(d)))
        for d in range(when.min(), when.max() - 5)
    ]
    return {
        "improvement": rel(slice(None)),
        "without_two": rel(omit),
        "skip_worst": min(weeks),
        "skip_best": max(weeks),
        "blocks": hours.reshape(-1, 6, 4).sum((0, 2)).tolist(),
        "positive_hours": int((hours.sum(0) > 1e-8).sum()),
        "gain": float(gap.sum()),
    }


def paired_dates(samples):
    a, b = (samples[k] for k in ("sim4", "sim5"))
    assert len(a) == len(b) == 179 and all(
        r["day"] == s["day"] for r, s in zip(a, b, strict=True)
    )
    error = np.array([[abs(r["p"] - r["actual"]).sum(1) for r in x] for x in (a, b)])

    def stats(j, k):
        v = error[:, :, j] - error[:, :, k]
        same_up = (v > 1e-8).all(0)
        same_down = (v < -1e-8).all(0)
        quiet = (abs(v) <= 1e-8).all(0)
        return {
            "better": int(same_up.sum()),
            "worse": int(same_down.sum()),
            "unchanged": int(quiet.sum()),
            "other": int((~(same_up | same_down | quiet)).sum()),
            "sum": v.sum(1).tolist(),
        }

    return {
        "from_baseline": stats(0, J),
        "from_hour": stats(J - 1, J),
        "proposals": {k: stats(J, NAMES.index(k)) for k in ov.TESTS},
    }


def details(bank, raw, key, sample):
    cells = []
    bounds = []
    for fr, m, p, g, y, z in trial.join(bank, key, raw, "overlap", NAMES):
        if key == "dec" and fr.day.day < 8:
            continue
        row = sample[len(cells)]
        assert row["day"] == str(fr.day)
        available = bool(z["valid"])
        a, b = z["evidence"]
        code = (
            "absent"
            if not available
            else "opposed"
            if a * b < 0
            else "agree"
            if a * b > 0
            else "zero"
        )
        hour = abs(row["p"] - row["actual"]).sum(1)
        day = (row["actual"] - row["p"]).sum(1)
        cells.append((code, bool(z["same"]), day, hour))
        if key == "dec":
            full = diagnostics.bound(y, p, m, g, z["levels"][J])
            original = p.copy()
            original[m] *= z["levels"][J - 1]
            incremental = diagnostics.bound(
                y, original, m, g, z["levels"][J] / z["levels"][J - 1]
            )
            bounds.append([full, incremental])
    assert len(cells) == len(sample)
    cat, kind, days, hrs = map(np.asarray, zip(*cells, strict=True))
    worst = np.argsort(
        -(hrs[:, J] / np.array([r["actual"].sum() for r in sample])), kind="stable"
    )[: int(np.ceil(len(hrs) / 10))]
    tags = {
        "opposed": cat == "opposed",
        "agree": cat == "agree",
        "inactive": np.isin(cat, ["zero", "absent"]),
        "same": kind & (cat != "absent"),
        "different": ~kind & (cat != "absent"),
        "reference_tail": np.isin(np.arange(len(hrs)), worst),
    }
    result = {}
    for test in ov.TESTS:
        i = NAMES.index(test)
        delta = hrs[:, J] - hrs[:, i]
        group = {}
        for label, ix in tags.items():
            group[label] = {
                "n": int(ix.sum()),
                "won": int((delta[ix] > 1e-8).sum()),
                "lost": int((delta[ix] < -1e-8).sum()),
                "hour_gain": float(delta[ix].sum()),
                "day_gain": float((abs(days[ix, J]) - abs(days[ix, i])).sum()),
            }
        assert (
            abs(
                sum(group[j]["hour_gain"] for j in ("opposed", "agree", "inactive"))
                - delta.sum()
            )
            < 1e-7
        )
        result[test] = group
    out = {
        "groups": result,
        "paired": anchor_review.increments(sample, NAMES, "hour_blend"),
        "robustness": {
            "from_baseline": robustness(sample, 0, J),
            "from_hour": robustness(sample, J - 1, J),
            "shrink": robustness(sample, J, NAMES.index("shrink")),
        },
    }
    if key == "dec":
        out["bounds"] = np.sum(bounds, axis=0).tolist()
        out["dates"] = [
            {
                "date": r["day"],
                "state": str(cat[i]),
                "gain": float(hrs[i, J] - hrs[i, J + 1]),
                "relative_add": float(hrs[i, J] - hrs[i, NAMES.index("add")]),
            }
            for i, r in enumerate(sample)
        ]
    return out


def replacement(raw, results):
    fr, m, p = next(v[:3] for v in basis.december() if v[0].day.day == 24)
    alt, *_ = labs.alternate("relative")
    z = frames.load_npz(archive.WORK / "overlap/next.npz")
    check = read(archive.WORK / "overlap/next.json")
    assert check == {
        "inputs": fr.signature(),
        "prior": alt.signature(),
        "digest": digest(**z),
    }
    np.testing.assert_array_equal(
        z["levels"], signals.apply_level(fr, m, p, z["shifts"])
    )
    regular = collective.issued("overlap", fr, m, p)
    q = basis.actual(fr, raw)
    row = trial.score_row(fr, m, p, np.isfinite(q).all(1), q, z)
    paired = [row if r["day"] == str(fr.day) else r for r in results]
    assert len(paired) == 18 and row["day"] == paired[16]["day"]
    score = trial.score(paired, NAMES)
    return {
        "date": str(fr.day),
        "first": str(alt.day),
        "input": check,
        "amount": [float(v["evidence"][1]) for v in (regular, z)],
        "hourly": {k: v["hourly"] for k, v in score["models"].items()},
    }


def run():
    with archive.workspace():
        bank = frames.load_bank()
        raw, fixed = basis.labels()
        samples = labs.assess(bank, raw, fixed, "overlap", NAMES)
        out = {
            k: details(bank, raw, k, samples[sub])
            for k, sub in zip(trial.KEYS, ("dec18", "sim4", "sim5"), strict=True)
        }
        out["paired_dates"] = paired_dates(samples)
        out["earlier_pair"] = replacement(raw, samples["alternate"])
        save(archive.OUT / "overlap_check.json", out)


if __name__ == "__main__":
    run()
