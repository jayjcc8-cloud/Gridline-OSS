"""Materialize the exact previous frames in this run only. No changes to either earlier study."""

from __future__ import annotations

import os
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

import data
import evaluation
import frames
import freeze
import inputs_local
import metrics
import numpy as np
import replay
from data import hashfile
from inputs_local import read
from predict_total import METHODS

HOME = Path(__file__).resolve().parent
RUN = Path(os.environ.get("GD_FEEDBACK_SCRATCH", HOME)).resolve()
if RUN != HOME and (
    RUN.parent != HOME or not RUN.name.startswith("recheck-") or not RUN.is_dir()
):
    raise ValueError("复算只允许使用研究目录下的临时目录")
WORK = RUN / "work"
OUT = RUN / "result"
PREV = inputs_local.RESULT
REFERENCE = "withheld-digest-19"
SECTIONS = ("dec", "sim4", "sim5")


@contextmanager
def workspace():
    if not __debug__ or not data.ROOT.resolve() == HOME.parents[1]:
        raise RuntimeError("使用仓库内研究目录，并启用断言")
    if WORK.is_symlink() or OUT.is_symlink() or WORK.resolve().parent != RUN:
        raise ValueError("研究目录不能重定向")
    assert hashfile(PREV / "frozen.json") == REFERENCE
    WORK.mkdir(mode=0o700, exist_ok=True)
    OUT.mkdir(mode=0o700, exist_ok=True)
    with ExitStack() as stack:
        for module in (inputs_local, freeze, evaluation, metrics):
            stack.enter_context(patch.object(module, "WORK", WORK))
        replay.verify()
        yield


def prepare():
    with workspace():
        inputs_local.build()
        with patch.object(freeze, "RESULT", WORK):
            freeze.run()
        assert hashfile(WORK / "frozen.json") == REFERENCE
        print("Matched all 393 original batches.", flush=True)


def batches(key, bank):
    assert key in SECTIONS
    index = read(PREV / "frozen.json")["records"][key]
    for (fr, common), rec in zip(freeze.entries(key, bank), index, strict=True):
        m, w = evaluation.forecasts(key, str(fr.day), rec, fr)
        assert fr.t.date() + data.DAY == fr.day and rec["train"] == str(
            frames.freeze_for(fr.day)
        )
        yield (
            fr,
            common,
            m,
            {k: w[METHODS.index(k)] for k in ("base", "ensemble", "joint", "shape")},
        )


def forecast(fr, m, ratio):
    assert np.shape(ratio) == (24,) and np.isfinite(ratio).all() and (ratio > 0).all()
    z = fr.base.copy()
    z[m] *= ratio
    return z


if __name__ == "__main__":
    prepare()
