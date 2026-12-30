"""Isolated reconstruction of the frozen Guangdong baseline and reference-day evidence."""

import gzip
import json
import os
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import basis
import frames
import normal
import numpy as np
import references
import research
import trial
from data import STOP, check, digest, f, hashfile, pack, reader
from inputs_local import read
from response import Difference

HERE = Path(__file__).resolve().parent
RUN = Path(os.environ.get("GD_REF_SCRATCH", HERE)).resolve()
if RUN != HERE and (RUN.parent != HERE or not RUN.name.startswith("replay-")):
    raise RuntimeError("复算目录需要在本轮研究目录内")
WORK = RUN / "work"
OUT = RUN / "result"
PREV = basis.OUT
INDEX = basis.HERE / "manifest.json"
EXPECTED = "withheld-digest-07"
if (
    not __debug__
    or any(p.is_symlink() for p in (HERE, WORK, OUT))
):
    raise RuntimeError("请使用原始本地归档及独立工作目录，保持 Python 断言启用")


def require_manifest():
    """Synthetic checks import this module without any historical files."""
    if INDEX.is_symlink() or not INDEX.is_file() or hashfile(INDEX) != EXPECTED:
        raise RuntimeError("历史回放需要已校验的独立归档")


@contextmanager
def workspace():
    require_manifest()
    os.umask(0o077)
    with (
        patch.object(basis, "WORK", WORK),
        patch.object(basis, "OUT", OUT),
        patch.object(trial, "WORK", WORK),
        patch.object(trial, "OUT", OUT),
        basis.workspace(),
    ):
        yield


@contextmanager
def capture(name):
    require_manifest()
    original = f.similar.from_pack
    seen = {}

    def observe(*args, **kwargs):
        users, meta = original(*args, **kwargs)
        detail = args[1]["pool_trial"]["details"]
        for r in users:
            code = r["user_code"]
            assert code not in seen
            if "reference_weights" in r:
                row = {"weights": r["reference_weights"]}
            elif "reference_fallback" in r:
                row = {
                    "fallback": detail[code]["labels"][0],
                    "dates": r["reference_dates"],
                }
            else:
                row = {"fallback": "protected", "dates": []}
            seen[code] = row
        return users, meta

    with patch.object(f.similar, "from_pack", observe):
        yield
    assert len(seen) == 520
    folder = WORK / "refs"
    folder.mkdir(exist_ok=True)
    with gzip.open(folder / f"{name}.json.gz", "wt") as sink:
        json.dump(seen, sink, allow_nan=False, ensure_ascii=False)


def alternative():
    require_manifest()
    bank = frames.load_bank()
    db = list(basis.december())
    with reader() as conn:
        check(conn)
        rows, loads, proof = normal.plan(bank, conn)
        assert proof == read(basis.PRIOR)["source"]
        fit = Difference(loads, bank["weather"], STOP)
        assert fit.record == read(basis.PRIOR)["trace"]["fit"]
        with capture("alternate"):
            fr, m, p, meta = references.receipt(
                conn, rows, next(r[0] for r in db if r[0].day.day == 23), fit
            )
        proof = read(PREV / "references.json")["alternate"]
        assert (
            meta["revision"] == proof["revision"] == 26
            and fr.signature() == proof["inputs"]
        )
        assert digest(prediction=p) == proof["forecast"]
        pack(
            WORK / "alternate.npz",
            x=fr.x,
            met=fr.met,
            fc=fr.fc,
            base=fr.base,
            lock=fr.lock,
            ids=fr.ids,
            mask=m,
            pred=p,
        )


def variant(fr):
    require_manifest()
    from datetime import date

    alt = read(PREV / "references.json")["alternate"]
    assert str(fr.day) == alt["day"] and fr.t.isoformat() == alt["cutoff"]
    a = frames.load_npz(WORK / "alternate.npz")
    m = a.pop("mask")
    p = a.pop("pred")
    other = frames.Frame(fr.day, fr.t, date.fromisoformat(alt["end"]), **a)
    assert (
        np.array_equal(other.ids, fr.ids)
        and other.signature() == alt["inputs"]
        and digest(prediction=p) == alt["forecast"]
    )
    return other, m, p


def run():
    require_manifest()
    research.verify()
    old = normal.new_frame

    def with_proof(conn, rows, fr, info):
        with capture(str(fr.day)):
            return old(conn, rows, fr, info)

    with workspace():
        with patch.object(normal, "new_frame", with_proof):
            basis.rebuild()
        basis.historical()
        alternative()
        assert len(list((WORK / "refs").glob("*.json.gz"))) == 24
        print("已重建 393 批及 12 月 23 日修订 26 的对照输入。", flush=True)


if __name__ == "__main__":
    run()
