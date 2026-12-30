"""Combine pooled and conditional weather responses without switching by calendar month."""

from contextlib import nullcontext
from dataclasses import replace
from unittest.mock import patch

import archive
import as_issued
import basis
import collective
import frames
import guard
import labs
import layers
import normal
import numpy as np
import population as pp
import signals
import thermal
from data import STOP, check, digest, pack, reader, save
from inputs_local import read
from response import Difference

TESTS = ("midpoint", "blend", "half", "target", "air", "other", "solar")
METHODS = (
    "joint",
    *guard.BASE,
    *(ref + "_" + tag for ref in guard.BASE for tag in TESTS),
)
COLUMNS = {
    "air": guard.WEATHER_GROUPS["temperature"],
    "other": sum(
        [guard.WEATHER_GROUPS[k] for k in ("humidity", "solar", "precipitation")], ()
    ),
}


def partial(x, t, cols):
    return np.concatenate(
        [x, x[..., cols] * (2 * thermal.thermal(t[..., 0:1]) - 1)], axis=-1
    )


def predict_one(z, fit, original):
    values, temps = fit.predict(z, original)
    mid = values[thermal.TESTS.index("midpoint")]
    solar = values[thermal.TESTS.index("no_solar")]
    a, b = 1 - thermal.thermal(temps)
    mix = original + a * (mid - original)
    alternatives = [mid, mix, (mix + original) / 2, original + b * (mid - original)]
    for cols in COLUMNS.values():
        u, c = thermal.regress(partial(fit.x, fit.t, cols), fit.y, np.ones(len(fit.y)))
        change = np.clip(u + partial(fit.scaled(z.design), temps, cols) @ c, -1, 1)
        alternatives.append(original + a * (change - original))
    alternatives.append((solar + original) / 2)
    assert len(alternatives) == len(TESTS)
    return np.array(alternatives), temps


def estimate(fr, adj, anchor, parts, original, fit):
    scale = 0.25 * parts["rate"] * parts["rest_size"]
    offset = parts["step"] + parts["clean"]
    out = np.zeros((2, len(TESTS)))
    temp = np.zeros((2, 2))
    assert fit.model.last <= fit.model.stop == frames.freeze_for(fr.day) <= fr.end
    if anchor["eligible"].sum() >= pp.MIN_COHORT:
        for j, wx in enumerate((fr.fc, adj)):
            z = pp.Population(replace(fr, fc=wx))
            np.testing.assert_array_equal(z.a, anchor["anchor"])
            np.testing.assert_array_equal(z.use, anchor["eligible"])
            out[j], temp[j] = predict_one(z, fit, original[j])
            if temp[j, 0] >= 23:
                assert out[j, 1] == original[j]
    else:
        assert not scale and not original.any()
    net = np.r_[original, out.flatten()]
    changes = np.r_[0.0, offset + scale * (net - parts["embedded"])]
    assert len(changes) == len(METHODS) and np.max(abs(net)) <= 1.0
    return {"shifts": changes, "net": net, "temps": temp}


def regular(fr, m, p, alt, fits):
    t = collective.issued("temperature", fr, m, p, alt)
    orig = collective.issued("collective", fr, m, p, alt)
    base = collective.issued("layers", fr, m, p, alt)
    prior = collective.issued("thermal", fr, m, p, alt)
    parts = dict(zip(layers.PARTS, base["parts"], strict=True))
    fit = fits[frames.freeze_for(fr.day), (fr.day - fr.end).days]
    fc = fr.fc.copy()
    fc[:, :, 0] += t["temperature"][0]
    output = estimate(fr, fc, orig, parts, t["weather"][:2], fit)
    np.testing.assert_array_equal(output["temps"], prior["temps"])
    for tag in ("primary", "hour", "primary_midpoint", "hour_midpoint"):
        j = METHODS.index(tag)
        k = thermal.METHODS.index(tag)
        assert abs(output["shifts"][j] - prior["shifts"][k]) < 1e-8
        output["shifts"][j] = prior["shifts"][k]
        assert abs(output["net"][j - 1] - prior["net"][k - 1]) < 1e-9
    for q, ref in enumerate(guard.BASE):
        if output["temps"][q, 0] >= 23:
            for tag in ("blend", "half", "air", "other"):
                j = METHODS.index(ref + "_" + tag)
                assert abs(output["shifts"][j] - output["shifts"][q + 1]) < 1e-8
                output["shifts"][j] = output["shifts"][q + 1]
    return output


def follow(rec, earlier, models, fits):
    fr, m, p = rec["fr"], rec["m"], rec["p"]
    base, info, adj = as_issued.past_forecasts(
        rec, earlier, models, return_adjustment=True
    )
    fit = fits[STOP, (fr.day - fr.end).days]
    parts = dict(zip(layers.PARTS, rec["info"], strict=True))
    result = estimate(fr, adj, rec["z"], parts, np.array(info["shares"][:2]), fit)
    levels = signals.apply_level(fr, m, p, result["shifts"])
    np.testing.assert_allclose(levels[:3], base[:3], atol=1e-10, rtol=0)
    levels[:3] = base[:3]
    return levels, info, result


def original_inputs(c, bank, fits):
    edits, loads, track = normal.plan(bank, c)
    assert track == read(basis.PRIOR)["source"]
    fit = Difference(loads, bank["weather"], STOP)
    assert fit.record == read(basis.PRIOR)["trace"]["fit"]
    models = {k: v.model for k, v in fits.items() if k[0] == STOP}
    # The original statement has already been captured by as_issued. Verify every receipt before reusing it.
    with patch.object(archive, "capture", lambda label: nullcontext()):
        originals = list(as_issued.old_cards(c, edits, fit, models))
    assert [r["proof"] for r in originals] == read(archive.OUT / "vintages.json")[
        "records"
    ]
    previous = read(archive.OUT / "vintage_weather.json")["pairs"]
    earlier = [fr for fr, *_ in basis.december()]
    return originals, previous, earlier, models


def vintages(c, bank, fits):
    originals, previous, earlier, models = original_inputs(c, bank, fits)
    issued = []
    for idx, (rec, proof) in enumerate(zip(originals, previous, strict=True)):
        fr, m, p = rec["fr"], rec["m"], rec["p"]
        levels, info, result = follow(rec, earlier, models, fits)
        assert info == proof
        cfg = dict(
            p=p,
            m=m,
            ids=fr.ids,
            locked=fr.lock,
            workbench=fr.base,
            levels=levels,
            anchor=rec["z"]["anchor"],
            eligible=rec["z"]["eligible"],
            embedded=rec["z"]["embedded"],
            **result,
        )
        pack(archive.WORK / f"cool/vintage_{idx}.npz", **cfg)
        issued.append(
            {
                "day": str(fr.day),
                "through": str(fr.end),
                "time": fr.t.isoformat(),
                "proof": rec["proof"]["batch"],
                "digest": digest(**cfg),
            }
        )
    save(archive.WORK / "cool/vintages.json", issued)


def run():
    with archive.workspace(), reader() as c:
        check(c)
        bank = frames.load_bank()
        fits = thermal.train(bank, replay=True)
        labs.issue(
            bank, "cool", METHODS, lambda fr, m, p, alt: regular(fr, m, p, alt, fits)
        )
        vintages(c, bank, fits)


if __name__ == "__main__":
    run()
