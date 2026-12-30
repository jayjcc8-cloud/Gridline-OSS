"""Recompute the three frozen controls and candidate multipliers before any scoring."""

from __future__ import annotations

import json
import os
from datetime import date, datetime
from tempfile import NamedTemporaryFile
from unittest.mock import patch

import frames
import levels
import numpy as np
from candidates import MEASURES, Model
from data import (
    ASOF,
    BOOK,
    LOCAL,
    STOP,
    M,
    check,
    digest,
    f,
    hashfile,
    pack,
    production,
    reader,
    received_source,
)
from paired import frozen
from predict_total import METHODS, History, predict
from proportions import Profile
from response import Difference
from source_round import (
    HOME,
    OUT,
    PREV,
    REFERENCE,
    SECTIONS,
    WORK,
    batches,
    freeze,
    inputs_local,
    read,
    workspace,
)

from src.modeling.forward_archive import Scope
from src.versions import load_frozen

PROTOCOL = "withheld-digest-06"
CONTROL_NAMES = ("base", "ensemble", "shape", "joint")
LEDGER = OUT / "issued.json"
OBS = OUT / "prospective.json"


def seal(file, obj):
    with NamedTemporaryFile("w", dir=file.parent, encoding="utf-8") as t:
        json.dump(obj, t, ensure_ascii=False, indent=2, allow_nan=False)
        t.write(chr(10))
        t.flush()
        os.fsync(t.fileno())
        if file.exists():
            assert read(file) == obj, "已留存版本不同，不允许覆盖"
        else:
            os.link(t.name, file)


def inputs():
    names = (
        "protocol.md",
        "source_round.py",
        "candidates.py",
        "proportions.py",
        "levels.py",
        "transitions.py",
        "issue_round.py",
    )
    doc = {k: hashfile(HOME / k) for k in names}
    assert (
        doc["protocol.md"] == PROTOCOL and hashfile(PREV / "frozen.json") == REFERENCE
    )
    return doc


def capture(key, fr, active, old, model):
    original = fr.signature()
    assert model.profile.stop == frames.freeze_for(fr.day)
    arr, record = model.estimate(fr, active, old)
    assert original == fr.signature()
    pack(WORK / "issued" / key / f"{fr.day}.npz", **arr)
    return arr, record


def archive_at(conn, d, t, receipt):
    original, roster = f.pattern_inputs._inputs(conn, M, BOOK, d, t, None)
    src = original
    if src["revision"] != receipt["revision"]:
        assert (str(d), src["revision"], receipt["revision"]) == ("2026-12-23", 27, 26)
        src = received_source(M, conn, datetime.fromisoformat(receipt["available_at"]))
    assert (
        src["snapshot_id"] == receipt["snapshot_id"]
        and datetime.fromisoformat(src["available_at"]) <= t
    )
    with patch.object(f.pattern_inputs, "_inputs", return_value=(src, roster)):
        info, payload = production(conn, d, t)
    assert info["revision"] == receipt["revision"]
    return info, payload


def rebuild_others(conn):
    extra = read(PREV / "vintages.json")["batches"]
    index = {r["batch"]: r for r in extra}
    paths = {}
    for folder in Scope(M, BOOK).folders(f.HOME, "batches"):
        for q in folder.glob("*/*/forecast.json.gz"):
            token = hashfile(q)
            if token in index:
                paths[token] = q
    assert set(paths) == set(index)
    for num, r in enumerate(extra):
        raw = load_frozen(paths[r["batch"]])
        d, t = date.fromisoformat(r["day"]), datetime.fromisoformat(r["cutoff"])
        assert t < ASOF and t <= datetime.fromisoformat(raw["frozen_at"]) < ASOF
        info, data = archive_at(conn, d, t, raw["source"])
        assert info["revision"] == r["revision"] and info["end"] == r["through"]
        actual = raw["curves"]["workbench"]
        assert set(data["ids"]) == set(actual)
        np.testing.assert_array_equal(
            data["base"], np.array([actual[u] for u in data["ids"]], float)
        )
        yield f"orig{num}", info, data
        if r["db_proxy_revision"] != r["revision"]:
            info, data = archive_at(conn, d, frames.issue(d, 11), raw["source"])
            assert info["revision"] == 26
            yield "alt", info, data
    prior = read(PREV / "observations.json")["records"]
    for card, (item, z) in zip(prior, frozen(), strict=True):
        d = date.fromisoformat(item["day"])
        info, data = production(conn, d, ASOF)
        assert info == next(
            r for r in read(inputs_local.OLD / "inputs.json") if r["day"] == item["day"]
        )
        np.testing.assert_array_equal(z["base"], data["base"])
        np.testing.assert_array_equal(z["ids"], data["ids"])
        assert card["day"] == item["day"] and info["revision"] == 28
        yield "observe", info, data


def special(bank, model):
    fit = Difference(bank["loads"], bank["weather"], STOP)
    assert fit.record == read(PREV / "frozen.json")["fit"][-1]
    old_obs = {x["day"]: x for x in read(PREV / "observations.json")["records"]}
    specials = []
    observations = []
    with reader() as conn:
        check(conn)
        for key, info, z in rebuild_others(conn):
            day = info["day"]
            assert digest(**z) == info["stream"]
            pack(WORK / "other" / key / "inputs" / f"{day}.npz", **z)
            with patch.object(frames, "CACHE", WORK / "other" / key):
                fr = frames.local_input(info)
            ids = fr.ids
            mask, ratios, _ = predict(fr, fit, History())
            old = {k: ratios[METHODS.index(k)] for k in CONTROL_NAMES}
            arr, meta = capture(key, fr, mask, old, model)
            meta.update(key=key, revision=info["revision"], stream=info["stream"])
            specials.append(meta)
            if key != "observe":
                continue
            old_card = old_obs[day]
            assert old_card["inputs"] == fr.signature()
            products = {}
            for tag, w in zip(MEASURES, arr["ratios"], strict=True):
                p = fr.base.copy()
                p[mask] *= w
                if tag in old:
                    assert (
                        digest(ids=ids, loads=p)
                        == old_card["predictions"][tag]["signature"]
                    )
                products[tag] = {
                    "total": float(p.sum()),
                    "hours": p.sum(0).tolist(),
                    "adjustment": w.tolist(),
                    "signature": digest(ids=ids, loads=p),
                }
            observations.append(
                {
                    "day": day,
                    "cutoff": info["cutoff"],
                    "through": info["end"],
                    "revision": 28,
                    "lead": (fr.day - ASOF.date()).days,
                    "signature": meta["card"],
                    "inputs": fr.signature(),
                    "mask": digest(m=mask),
                    "models": products,
                }
            )
    assert len(specials) == 15 and len(observations) == 2
    return specials, observations


def run(original=None):
    with workspace():
        src = inputs()
        bank = freeze.bank_data()
        assert hashfile(WORK / "frozen.json") == REFERENCE
        log = {
            "prior": REFERENCE,
            "method": list(MEASURES),
            "code": src,
            "training": [],
            "records": {},
        }
        fit = {}
        for _, _, stop in frames.FOLDS:
            est, record = levels.train(bank, stop)
            curve = Profile(bank, stop)
            fit[stop] = Model(curve, est)
            log["training"].append({"level": record, "shape": curve.record})
            print("fit", stop, record["examples"], curve.record["pairs"], flush=True)
        for key in SECTIONS:
            rows = []
            for fr, _common, active, old in batches(key, bank):
                _, meta = capture(key, fr, active, old, fit[frames.freeze_for(fr.day)])
                rows.append(meta)
            log["records"][key] = rows
            print("sealed inputs", key, len(rows), flush=True)
        log["special"], observation = special(bank, fit[STOP])
        assert inputs() == src
        seal(LEDGER, log)
        # First-write time is external evidence, never synthesized on reproduction.
        now = datetime.now(LOCAL)
        if original is not None:
            stamp = datetime.fromisoformat(original["generated"])
        elif OBS.exists():
            stamp = datetime.fromisoformat(read(OBS)["generated"])
        else:
            stamp = now
        assert (
            ASOF < stamp <= now
            and stamp.date() == ASOF.date()
            and all(date.fromisoformat(r["day"]) > stamp.date() for r in observation)
        )
        receipt = {
            "generated": stamp.isoformat(),
            "ledger": hashfile(LEDGER),
            "records": observation,
        }
        if original is not None:
            assert receipt == original
        seal(OBS, receipt)
        print(
            "forecast",
            hashfile(LEDGER),
            "observations",
            hashfile(OBS),
            stamp.isoformat(),
            flush=True,
        )


if __name__ == "__main__":
    run()
