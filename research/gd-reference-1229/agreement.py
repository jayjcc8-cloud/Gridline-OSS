"""Check the operational cost of confirmation against already issued direct day-over-day predictions."""

import archive
import basis
import collective
import collective_review as cr
import frames
import labs
import numpy as np
import population as pp
import relative_review
import trial
from data import save
from inputs_local import read

POLICIES = (
    "previous",
    "weather",
    "blend",
    "confirm",
    "strict",
    "either",
    "add",
    "majority",
)


def rule(pred):
    a, c, _, b, _, blend, *_ = pred
    return directions(a, c, b, blend)


def directions(a, c, b, blend):
    x, w, d, m = cr.classes([a, b, c, blend])
    agree = x or w
    return np.array(
        [
            x,
            w,
            m,
            agree if a * b > 0 else 0,
            x if x == w else 0,
            agree if x * w >= 0 else 0,
            agree,
            int(max(0, x) + max(0, w) + max(0, d) >= 2)
            - int(min(0, x) + min(0, w) + min(0, d) <= -2),
        ],
        int,
    )


def score(rows):
    if not rows:
        return {}
    flags = np.stack([rule(r["pred"]) for r in rows])
    truth = cr.classes([r["actual"] for r in rows])
    bounds = cr.classes([r["bounds"] for r in rows])
    stable = bounds[:, 0] == bounds[:, 1]
    assert np.array_equal(stable, [r["stable"] for r in rows])
    gap = np.array([r["net_mwh"] for r in rows])
    prior = flags[:, 0]
    observed = truth != 0
    weight = abs(gap)
    base = (prior == truth) & observed
    out = {
        "n": len(rows),
        "actual": int(observed.sum()),
        "stable": int(stable.sum()),
        "large_change_mwh": float(weight[observed].sum()),
        "policies": {},
    }
    for k, q in zip(POLICIES, flags.T, strict=True):
        alarm = q != 0
        hit = alarm & (q == truth)
        silent = observed & ~alarm
        false = alarm & ~observed
        reverse = alarm & (q * truth < 0)
        extra = alarm & (prior == 0)
        lost = base & ~hit
        value = {
            "alerts": int(alarm.sum()),
            "hit": int(hit.sum()),
            "miss": int(silent.sum()),
            "false": int(false.sum()),
            "reverse": int(reverse.sum()),
            "up": int((hit & (q > 0)).sum()),
            "extra": int(extra.sum()),
            "extra_hit": int((extra & hit).sum()),
            "lost": int(lost.sum()),
            "net_same": int((gap * q > 0).sum()),
            "false_net_same": int((false & (gap * q > 0)).sum()),
            "missed_mwh": float(weight[observed & ~hit].sum()),
            "covered_mwh": float(weight[hit].sum()),
            "firm_hit": int((stable & hit).sum()),
            "possible_hit": int(
                (alarm & (q >= bounds[:, 0]) & (q <= bounds[:, 1])).sum()
            ),
        }
        assert value["alerts"] == value["hit"] + value["false"] + value["reverse"]
        assert out["actual"] == value["hit"] + value["miss"] + value["reverse"]
        out["policies"][k] = value
    return out


def alternate(bank, rows):
    fr, m, p, z = labs.alternate("relative")
    pop = collective.issued("collective", fr, m, p, True)
    issued = {
        f.day.day: (f, a, b)
        for f, a, b, _ in basis.load_forecasts("dec", bank)
        if f.day.day in (23, 24)
    }
    f, a, b = issued[23]
    orig = collective.issued("collective", f, a, b)
    assert fr.day == f.day and fr.end < f.end and fr.t == f.t
    np.testing.assert_array_equal(f.ids, fr.ids)
    np.testing.assert_array_equal(pop["eligible"], orig["eligible"])
    today, active, forecast = issued[24]
    current = collective.issued("collective", today, active, forecast)
    _, left, right = np.intersect1d(
        fr.ids, today.ids, assume_unique=True, return_indices=True
    )
    keep = pop["eligible"][left] & current["eligible"][right]
    inputs = {}
    for r in rows:
        if r["date"] == str(fr.day):
            assert (
                len(pop["eligible"]) and z["available"] and int(z["n"]) == r["before"]
            )
            inputs[r["date"]] = z["pred"].tolist()
        elif r["date"] == str(today.day):
            assert keep.sum() == r["before"]
            new = np.array(r["pred"])
            pred = forecast[right[keep]].sum(1)
            assert abs(new[0] - pp.votes(pred, b[left[keep]].sum(1)).mean()) < 1e-10
            new[0] = pp.votes(pred, p[left[keep]].sum(1)).mean()
            new[5] = (new[3] + new[0]) / 2
            inputs[r["date"]] = new.tolist()
    assert len(inputs) == 2
    return inputs


def compact(rows):
    return {
        "all": score(rows),
        "same": score([r for r in rows if r["same"]]),
        "different": score([r for r in rows if not r["same"]]),
    }


def review(bank, raw, key):
    rows = relative_review.cases(bank, key, raw)
    result = compact(rows)
    before = read(archive.OUT / "relative_check.json")[key]
    for group in ("all", "same", "different"):
        for model in POLICIES[:3]:
            r = result[group]["policies"][model]
            q = before[group]["methods"][model]
            assert (
                all(r[k] == q[k] for k in ("hit", "miss", "false", "reverse"))
                and q["guesses"] == r["alerts"]
            )
    out = {"full": result, "stable": compact([r for r in rows if r["stable"]])}
    if key == "dec":
        changes = alternate(bank, rows)
        out["alternate"] = compact(
            [dict(r, pred=changes.get(r["date"], r["pred"])) for r in rows]
        )
        out["counterfactual"] = changes
        out["days"] = [
            {
                "date": r["date"],
                "truth": int(cr.classes(r["actual"])),
                "calls": rule(r["pred"]).tolist(),
            }
            for r in rows
        ]
    else:
        out["months"] = {}
        for month in sorted({r["date"][:7] for r in rows}):
            all_rows = [r for r in rows if r["date"][:7] == month and r["same"]]
            q = score(all_rows)
            out["months"][month] = {
                "n": q["n"],
                "actual": q["actual"],
                "policies": {
                    k: [q["policies"][k][m] for m in ("hit", "false", "reverse")]
                    for k in POLICIES
                },
            }
    print(key, result["same"]["policies"]["confirm"], flush=True)
    return out


def run():
    with archive.workspace():
        bank = frames.load_bank()
        raw, _ = basis.labels()
        out = {k: review(bank, raw, k) for k in trial.KEYS}
        save(archive.OUT / "agreement.json", {"order": POLICIES, **out})


if __name__ == "__main__":
    run()
