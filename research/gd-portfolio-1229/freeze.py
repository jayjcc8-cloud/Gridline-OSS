"""Produce one signed ledger per forecast before joining any settlement outcomes."""

from __future__ import annotations

from datetime import date, datetime
from unittest.mock import patch

import frames
import numpy as np
from data import ASOF, DAY, FIRST, LOCAL, digest, hashfile, pack, save
from inputs_local import (
    HOME,
    OLD,
    RESULT,
    WORK,
    outputs,
    read,
)
from predict_total import METHODS, History, predict
from response import Difference

DESIGN_HASH = "withheld-digest-02"
KEYS = ("sim4", "sim5", "dec")


def versions():
    return {
        name: hashfile(HOME / name)
        for name in ("design.md", "inputs_local.py", "response.py", "predict_total.py", "freeze.py")
    }


def bank_data():
    with patch.object(frames, "CACHE", WORK):
        return frames.load_bank()


def entries(key, bank):
    if key == "dec":
        for info in read(OLD / "inputs.json"):
            if date.fromisoformat(info["day"]) > ASOF.date():
                continue
            with patch.object(frames, "CACHE", WORK):
                fr = frames.local_input(info)
            yield fr, np.ones(len(fr.ids), bool)
    else:
        for setup in frames.sim_specs(int(key[-1])):
            yield frames.simulate(bank, setup)


def train(bank):
    fits = {}
    for _, _, stop in frames.FOLDS:
        n = (stop - FIRST).days + 1
        # No hindcasts or post-stop observations reach public response training.
        fits[stop] = Difference(bank["loads"][:n].copy(), bank["weather"][:n].copy(), stop)
    return fits


def run():
    outputs()
    assert hashfile(HOME / "design.md") == DESIGN_HASH
    before = versions()
    bank = bank_data()
    fits = train(bank)
    print("training", [(v.record["days"], v.record["pairs"]) for v in fits.values()], flush=True)
    ledger = {}
    probes = 0
    for key in KEYS:
        index = {r["day"]: r for r in read(OLD / f"seals-{key}.json")}
        hist = History()
        rows = []
        prior = None
        for idx, (fr, _common) in enumerate(entries(key, bank)):
            if prior is not None:
                assert prior < fr.day
            prior = fr.day
            code = str(fr.day)
            sig = fr.signature()
            assert sig == index[code]["input"]
            assert digest(p=fr.base) == index[code]["signatures"]["base"]
            stop = frames.freeze_for(fr.day)
            assert stop <= fr.end and fr.t.date() + DAY == fr.day
            fit = fits[stop]
            m, w, meta = predict(fr, fit, hist)
            assert fr.signature() == sig
            assert meta["active"] == index[code]["active"]
            assert not (m & fr.lock).any()
            if idx in (0, 6, 12, 22, 103, 175):
                # Replay the state from the same forecast-only history without any labels passed separately.
                second = History()
                second.previous.extend(list(hist.previous)[:-1])
                again, w2, trace = predict(fr, fit, second)
                assert np.array_equal(again, m) and np.array_equal(w, w2) and meta == trace
                probes += 1
            pack(WORK / key / (code + ".npz"), mask=m, ratios=w)
            rows.append(
                dict(
                    **meta,
                    day=code,
                    through=str(fr.end),
                    cutoff=fr.t.isoformat(),
                    train=str(stop),
                    inputs=sig,
                    predicted=len(m),
                    anchor=digest(p=fr.base),
                    universe=digest(ids=fr.ids),
                )
            )
        assert len(rows) == (23 if key == "dec" else 185)
        ledger[key] = rows
        print(key, len(rows), rows[-1]["day"], flush=True)
    assert before == versions()
    record = {
        "methods": list(METHODS),
        "code": before,
        "old": hashfile(OLD / "sealed.json"),
        "bank": read(OLD / "bank.json")["stream"],
        "fit": [f.record for f in fits.values()],
        "probes": probes,
        "records": ledger,
    }
    path = RESULT / "frozen.json"
    if path.exists():
        if read(path) != record:
            raise RuntimeError("重跑与封存预测不符，请检查签名")
        print("same forecast ledger")
    else:
        save(path, record)
    print("sealed", hashfile(path), datetime.now(LOCAL).isoformat())


if __name__ == "__main__":
    run()
