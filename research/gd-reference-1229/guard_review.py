"""Evaluate signed changes and the cost of skipping a group correction on paired firms."""

import anchor_review
import archive
import basis
import collective
import collective_review as cr
import event_review
import frames
import guard
import labs
import numpy as np
import trial
from data import save
from inputs_local import read


def check_rows(bank, raw, key, rows):
    reports = []
    for fr, m, p, g, y, z in trial.join(bank, key, raw, "guard", guard.METHODS):
        if key == "dec" and fr.day.day < 8:
            continue
        r = rows[len(reports)]
        assert r["day"] == str(fr.day) and r["through"] == str(fr.end)
        obs = collective.issued("collective", fr, m, p)
        temp = collective.issued("temperature", fr, m, p)
        row = event_review.observation(fr, p, g, y, obs, temp["weather"])
        truth = None if row is None else float(row["truth"])
        pred = None if row is None else float(row["values"][2])
        miss = bool(row and cr.classes([truth])[0] == 1 and not cr.classes([pred])[0])
        lag = int(z["records"])
        if lag:
            assert str(z["first"]) <= str(z["last"]) <= str(fr.end) < str(fr.day)
        else:
            assert not str(z["first"]) and not str(z["last"])
        if lag < 4:
            assert not z["signals"].any() and np.all(z["ratio"][:, :4] == 1.0)
        actual = r["actual"]
        err = actual[None, :] - r["p"]
        gap = err.sum(1)
        h = abs(err).sum(1)
        if row:
            assert abs(row["shortage"] - gap[0]) < 1e-8
        np.testing.assert_allclose(
            z["levels"][2:4], temp["levels"][1:3], rtol=0, atol=1e-9
        )
        reports.append(
            {
                "day": str(fr.day),
                "through": str(fr.end),
                "first": str(z["first"]),
                "last": str(z["last"]),
                "count": lag,
                "history": z["signals"].tolist(),
                "terms": z["terms"].tolist(),
                "embedded": z["embedded"].tolist(),
                "truth": truth,
                "call": pred,
                "miss": miss,
                "proposed": z["third"].tolist(),
                "gap": gap[:4].tolist(),
                "hourly": h[:4].tolist(),
                "pause": (z["ratio"][:, 0] == 0).tolist(),
            }
        )
    assert len(reports) == len(rows)
    return reports


def summary(rows, ref):
    j = guard.BASE.index(ref)
    gap = np.array([r["gap"] for r in rows])
    h = np.array([r["hourly"] for r in rows])
    delta = gap[:, 1] - gap[:, j + 2]
    stops = np.array([r["pause"][j] for r in rows])
    miss = np.array([r["miss"] for r in rows])
    on = np.abs(delta) > 1e-8
    gain = h[:, 1] - h[:, j + 2]
    dg = abs(gap[:, 1]) - abs(gap[:, j + 2])
    assert np.all(abs(gain[~on]) < 1e-7)

    def part(u):
        return {
            "n": int(u.sum()),
            "changed": int((u & on).sum()),
            "pause": int((u & on & stops).sum()),
            "toward": int((u & on & (delta * gap[:, 1] > 0)).sum()),
            "hour_won": int((u & (gain > 1e-8)).sum()),
            "hour_lost": int((u & (gain < -1e-8)).sum()),
            "net": gap[u, :].sum(0).tolist(),
            "shifts": float(delta[u].sum()),
            "gain": float(gain[u].sum()),
            "daily_gain": float(dg[u].sum()),
            "skip_gain": float(-gain[u & stops].sum()),
            "prior_gain": float((h[u, 0] - h[u, 1]).sum()),
        }

    records = np.array([r["count"] for r in rows])
    return {
        name: part(u)
        for name, u in (
            ("all", np.ones(len(rows), bool)),
            ("history", records >= 4),
            ("down", delta < -1e-8),
            ("up", delta > 1e-8),
            ("pause", stops & on),
            ("skip_down", stops & (delta < -1e-8)),
            ("skip_up", stops & (delta > 1e-8)),
            ("miss", miss),
            ("miss_down", miss & (delta < -1e-8)),
        )
    }


def run():
    with archive.workspace():
        bank = frames.load_bank()
        raw, fixed = basis.labels()
        samples = labs.assess(bank, raw, fixed, "guard", guard.METHODS)
        out = {}
        for key, s in zip(trial.KEYS, ("dec18", "sim4", "sim5"), strict=True):
            rows = check_rows(bank, raw, key, samples[s])
            missed = read(archive.OUT / "missed.json")[key]
            v = {"cases": rows if key == "dec" else []}
            for ref in guard.BASE:
                data = summary(rows, ref)
                assert data["miss"]["n"] == missed["miss"]
                assert abs(data["miss"]["net"][0] - missed["all_gap"]) < 1e-7
                paired = anchor_review.increments(samples[s], guard.METHODS, ref)
                assert (
                    abs(
                        paired[ref + "_both"]["pp"]
                        * sum(r["actual"].sum() for r in samples[s])
                        / 100
                        - data["all"]["skip_gain"]
                    )
                    < 1e-7
                )
                v[ref] = {
                    "groups": data,
                    "paired": {
                        k: t
                        for k, t in paired.items()
                        if k.startswith(ref + "_") or k == "references"
                    },
                }
                print(
                    key, ref, "pause", data["pause"], "missed", data["miss"], flush=True
                )
            out[key] = v
        save(archive.OUT / "guard_check.json", out)


if __name__ == "__main__":
    run()
