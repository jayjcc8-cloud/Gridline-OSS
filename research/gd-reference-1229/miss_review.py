"""Ex-post accounting of missed upward co-movement. Never used by forecast models."""

import archive
import basis
import collective
import collective_review as cr
import frames
import information_value as value
import numpy as np
import population as pp
import temperature
import trial
from data import DAY, FIRST, save
from inputs_local import read


def days(bank, raw, fixed, models, weather, key):
    out = []
    ref = read(archive.OUT / "early_check.json")[key]["tests"]["hour"]["blended"]
    labels = []
    for fr, m, p, g, y, z in trial.join(
        bank, key, raw, "temperature", temperature.METHODS
    ):
        if key == "dec" and fr.day.day < 8:
            continue
        c = collective.issued("collective", fr, m, p)
        u = c["eligible"]
        a = c["anchor"]
        use = u & g
        if use.sum() < pp.MIN_COHORT:
            continue
        delta = (y - p).sum(1)
        level = y.sum(1)
        votes = pp.votes(level, a)
        true = votes[use].mean()
        b = c["embedded"][0, 0]
        alert = (b + z["weather"][1]) * 0.5
        flags = cr.classes([true, alert])
        j = (fr.day - FIRST).days
        observed = (
            np.stack([weather[fr.day - DAY], weather[fr.day]])
            if key == "dec"
            else bank["weather"][j - 1 : j + 1]
        )
        model = models[frames.freeze_for(fr.day), (fr.day - fr.end).days]
        fx = value.weather_estimates(fr, model, observed, c)
        blended = (b + np.asarray(fx)) * 0.5
        labels.append([true, alert, *blended])
        assert abs(blended[0] - (z["weather"][0] + b) / 2) < 1e-8
        if flags[0] != 1 or flags[1] != 0:
            continue
        small = c["small"] & use
        big = use & ~small
        other = g & ~use
        assert np.array_equal(small.astype(int) + big + other, g.astype(int))
        assert np.count_nonzero(u & ~c["small"]) == 20
        gap = (y[g] - p[g]).sum(0)
        by = [float(delta[sel].sum()) for sel in (big, small, other)]
        assert abs(sum(by) - gap.sum()) < 1e-8
        ordered = np.sort(delta[g])
        amount = level[g].sum()
        t0, t1 = fr.fc[-1, :, 0].mean(), observed[-1, :, 0].mean()
        flat = {
            "day": str(fr.day),
            "end": str(fr.end),
            "n": int(g.sum()),
            "voters": int(use.sum()),
            "selected_big": int((u & ~c["small"]).sum()),
            "big": int(big.sum()),
            "count_up": int((votes[use] > 0).sum()),
            "count_down": int((votes[use] < 0).sum()),
            "shares": [float(t) for t in (true, alert, b, votes[small].mean())],
            "signed": by,
            "gap": float(gap.sum()),
            "load": float(amount),
            "trimmed_gap": float(ordered[20:-20].sum()),
            "four_hours": gap.reshape(6, 4).sum(1).tolist(),
            "actual_weather_blended": blended.tolist(),
            "tmean": [float(t0), float(t1)],
        }
        if key == "dec":
            keep = np.isin(fr.ids, list(fixed))
            assert keep.sum() == 448 and not (keep & ~g).any()
            flat["fixed_gap"] = float(delta[keep].sum())
            flat["fixed_share"] = float(votes[keep & u].mean())
        out.append(flat)
    v = np.array(labels)
    guess = cr.classes(v[:, 1])
    actual = cr.classes(v[:, 0])
    assert (
        len(guess) == ref["n"]
        and int(((guess == actual) & (actual != 0)).sum()) == ref["hit"]
    )
    assert len(out) == ref["up"] - ref["up_hit"] - int(
        ((guess < 0) & (actual == 1)).sum()
    )
    result = {
        "actual_up": ref["up"],
        "hit": ref["up_hit"],
        "miss": len(out),
        "reverse": int(((actual == 1) & (guess < 0)).sum()),
        "all_gap": float(sum(x["gap"] for x in out)),
        "group_gap": np.sum([x["signed"] for x in out], 0).tolist(),
        "trimmed_gap": float(sum(x["trimmed_gap"] for x in out)),
        "four_hours": np.sum([x["four_hours"] for x in out], 0).tolist(),
        "low_days": int(sum(x["gap"] > 0 for x in out)),
        "warmer_forecasts": int(sum(x["tmean"][0] > x["tmean"][1] for x in out)),
        "other_firms_up": int(sum(x["shares"][3] >= pp.WIDTH - 1e-10 for x in out)),
        "ex_post": {},
    }
    for i, k in enumerate(value.WEATHER, 2):
        pred = cr.classes(v[:, i])
        result["ex_post"][k] = {
            "recover": int(((actual == 1) & (guess == 0) & (pred == 1)).sum()),
            "total_up_hit": int(((actual == 1) & (pred == 1)).sum()),
            "all_hit": int(((pred == actual) & (actual != 0)).sum()),
            "all_alerts": int((pred != 0).sum()),
        }
    if key == "dec":
        assert np.allclose(
            v[:, 1],
            [
                (x["baseline"] + x["predicted"][1]) / 2
                for x in read(archive.OUT / "early_check.json")[key]["days"]
            ],
        )
        result["cases"] = out
        result["fixed_gap"] = float(sum(x["fixed_gap"] for x in out))
        result["fixed_up"] = sum(t["fixed_share"] >= pp.WIDTH - 1e-10 for t in out)
    return result


def run():
    with archive.workspace():
        bank = frames.load_bank()
        raw, fixed = basis.labels()
        models = pp.prepare(bank)
        assert {f"{s}-{lag}": f.record for (s, lag), f in models.items()} == read(
            archive.WORK / "collective" / "fit.json"
        )
        weather = value.readings()
        report = {k: days(bank, raw, fixed, models, weather, k) for k in trial.KEYS}
        for k, x in report.items():
            print(k, {p: v for p, v in x.items() if p not in ("cases", "four_hours")})
        save(archive.OUT / "missed.json", report)


if __name__ == "__main__":
    run()
