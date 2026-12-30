"""Rebuild both audited versions before associating the raw hourly settlement labels."""

from __future__ import annotations

import os
from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest.mock import patch

import entry
import evaluation
import frames
import freeze
import inputs_local
import normal
import numpy as np
import review_pairs
from data import ASOF, DAY, FIRST, check, digest, fingerprint, hashfile, pack, reader
from features import Features
from inputs_local import OLD, RESULT, read
from predict_total import METHODS, History, predict
from source_round import forecast

HERE = Path(__file__).resolve().parent
RUN = Path(os.environ.get("GD_DAY_REPLAY", HERE)).resolve()
if RUN != HERE and (RUN.parent != HERE or not RUN.name.startswith("retry-")):
    raise ValueError("复算仅限本轮本地临时目录")
WORK = RUN / "work"
OUT = RUN / "result"
PRIOR = normal.OUTPUT
FLAGS = ("joint", "train", "window", "both")


@contextmanager
def workspace():
    os.umask(0o077)
    if not __debug__ or any(p.is_symlink() for p in (HERE, WORK, OUT)):
        raise RuntimeError("启用 Python 断言并使用独立本地工作目录")
    assert (
        hashfile(PRIOR)
        == "withheld-digest-12"
    )
    assert (
        hashfile(normal.HERE / "normal.py")
        == "withheld-digest-05"
    )
    WORK.mkdir(exist_ok=True)
    OUT.mkdir(exist_ok=True)
    with patch.object(inputs_local, "WORK", WORK), patch.object(frames, "CACHE", WORK):
        yield


def jobs():
    return [
        r
        for r in read(OLD / "inputs.json")
        if date.fromisoformat(r["day"]) <= ASOF.date()
    ]


def rebuild():
    with workspace():
        entry.audit()
        inputs_local.build()
        bank = frames.load_bank()
        reference = read(PRIOR)
        with reader() as conn:
            check(conn)
            rows, loads, proof = normal.plan(bank, conn)
            assert proof == reference["source"]
            preds, trace, pairs, _ = normal.predict_all(bank, loads, rows, conn)
            assert trace == reference["trace"]
        assert normal.TAGS == FLAGS
        for (fr, rev, maskhash), (ds, (ids, values)) in zip(
            pairs, preds.items(), strict=True
        ):
            assert ds == str(rev.day) and np.array_equal(ids, rev.ids)
            mask = Features(rev).active
            assert digest(m=mask) == maskhash
            changed = np.flatnonzero((abs(fr.x - rev.x) > 0).any((1, 2)))
            assert len(changed) == 1
            i = changed[0]
            assert rev.day.toordinal() - 56 + i == date(2026, 10, 31).toordinal()
            pack(
                WORK / "dec" / f"{ds}.npz",
                values=values,
                base=rev.base,
                mask=mask,
                idx=i,
                record=rev.x[i],
            )
        print("23 December forecasts reproduced and matched", flush=True)


def december():
    signatures = read(PRIOR)["trace"]["predictions"]
    records = read(RESULT / "frozen.json")["records"]["dec"]
    with workspace():
        for info, rec in zip(jobs(), records, strict=True):
            ds = info["day"]
            raw = frames.local_input(info)
            assert raw.signature() == rec["inputs"] and ds == rec["day"]
            z = frames.load_npz(WORK / "dec" / f"{ds}.npz")
            x = raw.x.copy()
            x[int(z["idx"])] = z["record"]
            fr = replace(raw, base=z["base"], x=x)
            assert (
                digest(ids=fr.ids, values=z["values"], source=fr.signature())
                == signatures[ds]
            )
            assert digest(m=z["mask"]) == rec["mask"]
            assert np.array_equal(z["values"][3, ~z["mask"]], fr.base[~z["mask"]])
            yield fr, z["mask"], z["values"][3], z["values"][0], raw.base


def labels():
    with workspace(), patch.object(evaluation, "WORK", WORK):
        raw, fixed = review_pairs.read_december()
    assert len(fixed) == 448
    return raw, fixed


def actual(fr, raw):
    records = raw[str(fr.day)]
    assert records.keys() <= set(fr.ids)
    y = np.array([records.get(u, [np.nan] * 24) for u in fr.ids], float)
    assert np.isfinite(y).all(1).sum() == len(records)
    return y


def historical():
    """Rebuild the two historical timelines without applying December's later sample edits."""
    with workspace():
        bank = frames.load_bank()
        reference = read(RESULT / "frozen.json")
        assert reference["code"] == freeze.versions()
        fits = freeze.train(bank)
        assert [m.record for m in fits.values()] == reference["fit"]
        for key in ("sim4", "sim5"):
            hist = History()
            for spec, rec in zip(
                frames.sim_specs(int(key[-1])), reference["records"][key], strict=True
            ):
                fr, common = frames.simulate(bank, spec)
                ds = str(fr.day)
                stop = frames.freeze_for(fr.day)
                assert ds == rec["day"] and str(stop) == rec["train"] and stop <= fr.end
                assert (
                    rec["inputs"] == fr.signature()
                    and rec["cutoff"] == fr.t.isoformat()
                )
                mask, w, meta = predict(fr, fits[stop], hist)
                assert all(rec[k] == v for k, v in meta.items()) and not np.any(
                    mask & fr.lock
                )
                pack(
                    WORK / key / f"{ds}.npz",
                    base=fr.base,
                    ids=fr.ids,
                    fc=fr.fc,
                    lock=fr.lock,
                    mask=mask,
                    common=common,
                    ratios=w,
                )
            print("matched", key, len(reference["records"][key]), flush=True)


def load_forecasts(key, bank):
    if key == "dec":
        for fr, mask, pred, _, _ in december():
            yield fr, mask, pred, np.ones(len(mask), dtype=bool)
        return
    assert key in ("sim4", "sim5")
    pos = {u: j for j, u in enumerate(bank["ids"])}
    for rec in read(RESULT / "frozen.json")["records"][key]:
        ds = rec["day"]
        day = date.fromisoformat(ds)
        end = date.fromisoformat(rec["through"])
        z = frames.load_npz(WORK / key / f"{ds}.npz")
        ix = slice((day - FIRST).days - 56, (end - FIRST).days + 1)
        ids = z["ids"]
        hist = bank["loads"][ix][:, [pos[u] for u in ids]]
        fr = frames.Frame(
            day,
            frames.issue(day, 21),
            end,
            ids,
            hist,
            bank["weather"][ix],
            z["fc"],
            z["base"],
            z["lock"],
        )
        assert fr.signature() == rec["inputs"] and fr.t.date() + DAY == fr.day
        assert (
            digest(m=z["mask"]) == rec["mask"]
            and digest(ratios=z["ratios"]) == rec["pred"]
        )
        yield (
            fr,
            z["mask"],
            forecast(fr, z["mask"], z["ratios"][METHODS.index("joint")]),
            z["common"],
        )


def settle(key, bank, raw=None):
    pos = {u: j for j, u in enumerate(bank["ids"])}
    for (fr, m, p, common), rec in zip(
        load_forecasts(key, bank), read(OLD / f"measured-{key}.json"), strict=True
    ):
        y = (
            actual(fr, raw)
            if key == "dec"
            else bank["loads"][(fr.day - FIRST).days, [pos[u] for u in fr.ids]]
        )
        g = common & np.isfinite(y).all(1)
        assert str(fr.day) == rec["day"] and int(g.sum()) == rec["n"]
        assert fingerprint(fr.ids[g].tolist()) == rec["users_sha"]
        if key != "dec":
            assert digest(ids=fr.ids[g], actual=y[g]) == rec["label_digest"]
        yield fr, m, p, g, y


if __name__ == "__main__":
    rebuild()
    historical()
