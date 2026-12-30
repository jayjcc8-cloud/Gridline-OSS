"""Stability of the primary forecast to model seeds and influential exception signals."""

from collections import defaultdict
from unittest.mock import patch

import archive
import as_issued
import basis
import collective
import explain
import frames
import layers
import normal
import numpy as np
import signals
import trial
from data import STOP, check, reader, save
from inputs_local import read
from response import Difference, ExtraTreesRegressor


def retrain(key, loads, weather):
    def factory(**kwargs):
        assert kwargs["random_state"] == 20261229
        return ExtraTreesRegressor(**{**kwargs, "random_state": key})

    with patch("response.ExtraTreesRegressor", factory):
        return Difference(loads, weather, STOP)


def cases(db):
    signals_sum = defaultdict(float)
    observed = []
    for fr, m, p, *_ in db:
        ze = collective.issued("expiry", fr, m, p)
        zc = collective.issued("collective", fr, m, p)
        z = collective.issued("layers", fr, m, p)
        step, clean, *_ = layers.parts(fr, m, p, zc, ze, refresh=False)
        sh = step + clean
        for i in np.flatnonzero(abs(sh) > 1e-8):
            signals_sum[str(fr.ids[i])] += float(abs(sh[i]))
        observed.append((ze, zc, z, sh))
    rank = sorted(signals_sum, key=lambda u: -signals_sum[u])
    names = explain.names()
    leader = read(archive.PREV / "exposure.json")["positive"][0]["name"]
    (firm,) = [u for u in names if names[u] == leader]
    return {"largest": [rank[0]], "three": rank[:3], "example": [firm]}, observed


def special(db, proof, names, fit, models):
    result = {}
    for k in (*names, "daily_largest"):
        preds = []
        for (fr, m, p, *_), (ze, _, _, sh) in zip(db, proof, strict=True):
            if k == "daily_largest":
                skip = [fr.ids[np.argmax(abs(sh))]] if abs(sh).max() > 1e-8 else []
            else:
                skip = names[k]
            omitted = np.isin(fr.ids, skip)
            card, scale = as_issued.count_card(fr, m, p, models, fit, skip)
            out = layers.calc(fr, m, p, card, ze, scale, omit=omitted, refresh=False)
            move = out["shifts"][layers.METHODS.index("primary")]
            level = signals.apply_level(fr, m, p, np.array([0.0, move]))
            preds.append((p, level))
        result[k] = preds
    return result


def repeat(db, proof, fit, models, check=False):
    result = []
    for (fr, m, original, *_), (ze, base, z, _) in zip(db, proof, strict=True):
        card = as_issued.forecast_pair(fr, fit, models, False, include_splits=False)
        p = card["p"]
        levels = card["levels"]
        np.testing.assert_array_equal(card["m"], m)
        if check:
            np.testing.assert_array_equal(original, p)
            np.testing.assert_array_equal(card["z"]["modeled"], base["modeled"])
            np.testing.assert_array_equal(
                levels, z["levels"][[0, layers.METHODS.index("primary")]]
            )
        result.append((p, levels))
    return result


def measure(db, raw, outputs):
    rows = []
    for (fr, m, *_), (p, level) in zip(db, outputs, strict=True):
        y = basis.actual(fr, raw)
        g = np.isfinite(y).all(1)
        rows.append(trial.score_row(fr, m, p, g, y, {"levels": level}))
    best = trial.score(rows, as_issued.PICK)["models"]
    return {
        k: {
            u: s[u]
            for u in (
                "daily",
                "hourly",
                "tail",
                "tail_daily",
                "pp",
                "daily_pp",
                "days_changed",
                "win",
                "loss",
            )
        }
        for k, s in best.items()
    }


def run():
    with archive.workspace(), reader() as c:
        check(c)
        bank = frames.load_bank()
        _, loads, proof = normal.plan(bank, c)
        assert proof == read(basis.PRIOR)["source"]
        db = list(basis.december())[5:]
        assert len(db) == 18
        fit, models = as_issued.learn(bank, loads)
        names, rows = cases(db)
        baseline = repeat(db, rows, fit, models, check=True)
        trials = special(db, rows, names, fit, models)
        for i in range(10):
            print("seed", i, flush=True)
            other = retrain(i, loads, bank["weather"])
            trials[str(i)] = repeat(db, rows, other, models)
        raw, _ = basis.labels()
        result = {
            k: measure(db, raw, preds)
            for k, preds in dict(main=baseline, **trials).items()
        }
        old = read(archive.OUT / "layers.json")["scores"]["dec18"]["models"]
        for tag, info in result["main"].items():
            for field, val in info.items():
                assert abs(old[tag][field] - val) < 1e-9
        nm = explain.names()
        save(
            archive.OUT / "seeds.json",
            {
                "omitted": {k: [nm[u] for u in values] for k, values in names.items()},
                "scores": result,
            },
        )


if __name__ == "__main__":
    run()
