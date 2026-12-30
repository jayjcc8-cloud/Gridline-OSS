"""One additional pre-delivery record, using the original 30 December inputs only."""

from datetime import datetime

import archive
import as_issued
import basis
import cool
import frames
import layers
import normal
import numpy as np
import thermal
from data import ASOF, LOCAL, STOP, check, digest, hashfile, production, reader
from inputs_local import read
from response import Difference

STAMP = archive.HERE / "temperature_observation.json"
SHA = "withheld-digest-20"
TAGS = ("stable", "hour", "hour_blend")


def apply(p, batch, v):
    m = batch["active"]
    q = p.copy()
    q[m] *= v
    np.testing.assert_array_equal(q[~m], batch["base"][~m])
    np.testing.assert_array_equal(q < 0, batch["base"] < 0)
    assert abs(q[m].sum() / batch["base"][m].sum() - 1) <= 0.06 + 1e-9
    assert (q.sum(0) > 0).all() and np.isfinite(q).all()
    return q


def construct():
    record, batch, p, old = as_issued.verify_observation()
    proof = record["sealed"]
    with archive.workspace(), reader() as c:
        check(c)
        bank = frames.load_bank()
        _, loads, track = normal.plan(bank, c)
        assert track == read(basis.PRIOR)["source"]
        fit = Difference(loads, bank["weather"], STOP)
        assert fit.record == read(basis.PRIOR)["trace"]["fit"]
        fits = thermal.train(bank, replay=True)
        models = {k: v.model for k, v in fits.items() if k[0] == STOP}
        info, values = production(c, as_issued.FUTURE, ASOF)
        assert (
            info["revision"] == proof["revision"] == 28
            and info["end"] == proof["through"]
        )
        assert (
            info["source_at"] == proof["receipt"]
            and info["weather"] == proof["weather"]
        )
        assert info["roster_hash"] == proof["roster"]
        fr = as_issued.as_frame(info, values)
        assert (
            fr.signature() == proof["inputs"]
            and fr.day == as_issued.FUTURE
            and fr.t == ASOF
        )
        card = as_issued.forecast_pair(fr, fit, models, False)
        np.testing.assert_array_equal(fr.ids, batch["ids"])
        np.testing.assert_array_equal(card["p"], p)
        np.testing.assert_array_equal(card["m"], batch["active"])
        assert card["proof"]["baseline"] == proof["baseline"]
        assert digest(a=card["z"]["anchor"], u=card["z"]["eligible"]) == proof["anchor"]
        earlier = [past for past, *_ in basis.december() if past.day <= fr.end]
        assert max(r.day for r in earlier) == fr.end and all(
            r.t < fr.t for r in earlier
        )
        levels, wx, result = cool.follow(card, earlier, models, fits)
        assert wx["last"] == str(fr.end) and 4 <= wx["pairs"] <= 21
        parts = dict(zip(layers.PARTS, card["info"], strict=True))
        output = {}
        for key, model in zip(TAGS, ("primary", "hour", "hour_blend"), strict=True):
            j = cool.METHODS.index(model)
            factor = float(levels[j])
            q = apply(p, batch, factor)
            net = float(result["net"][j - 1])
            output[key] = {
                "factor": factor,
                "total": float(q.sum()),
                "net": net,
                "alert": (net + proof["embedded"]) / 2,
                "adjusted": digest(ids=fr.ids, p=q),
            }
        first = output["stable"]["total"]
        assert abs(first - card["proof"]["total"][1]) < 1e-8
        sensitivity = read(archive.OUT / "vintage_weather.json")["sealed_sensitivity"]
        assert (
            abs(abs(first - old.sum()) - sensitivity["absolute_difference_mwh"]) < 1e-8
        )
        assert int(parts["affected"]) == sensitivity["affected_new"]
        return {
            "original": as_issued.ORIGINAL_SHA,
            "day": str(fr.day),
            "cutoff": fr.t.isoformat(),
            "inputs": fr.signature(),
            "through": str(fr.end),
            "training": str(STOP),
            "paired": wx,
            "midpoint": float(result["temps"][1, 0]),
            "affected": int(parts["affected"]),
            "models": output,
        }


def verify(rebuilt=None):
    assert not STAMP.is_symlink() and hashfile(STAMP) == SHA
    raw = read(STAMP)
    original, batch, p, _ = as_issued.verify_observation()
    generated = datetime.fromisoformat(raw["generated"])
    assert (
        datetime.fromisoformat(original["generated"]) < generated <= datetime.now(LOCAL)
    )
    assert generated.astimezone(LOCAL).date() == ASOF.date()
    saved = raw["sealed"]
    if rebuilt is not None:
        assert rebuilt == saved
    assert (
        saved["original"] == as_issued.ORIGINAL_SHA
        and saved["inputs"] == original["sealed"]["inputs"]
    )
    assert tuple(saved["models"]) == TAGS and saved["day"] == str(as_issued.FUTURE)
    assert (
        saved["cutoff"] == ASOF.isoformat()
        and saved["paired"]["last"] == saved["through"]
    )
    additional = {}
    for tag, v in saved["models"].items():
        q = apply(p, batch, v["factor"])
        assert (
            float(q.sum()) == v["total"]
            and digest(ids=batch["ids"], p=q) == v["adjusted"]
        )
        additional[tag] = q
    return raw, additional


def compare():
    raw, additional = verify()
    result = as_issued.compare(additional=additional)
    result["supplement"] = {
        "generated": raw["generated"],
        "totals": {k: v["total"] for k, v in raw["sealed"]["models"].items()},
    }
    if result["scored"]:
        assert set(result["scores"]) == set(as_issued.PICK) | set(TAGS)
    return result


if __name__ == "__main__":
    verify(construct())
    print("追加留样与原批次及重建曲线一致。")
