"""Regenerate inputs from the audited source. Never modify the December 29 release."""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

import data as source
import frames
from data import ASOF, check, reader
from rerun import verify_release

from src import primary

HOME = Path(__file__).resolve().parent
OLD = source.CACHE
WORK = HOME / "cache"
RESULT = HOME / "result"


def read(path):
    return json.loads(path.read_text())


def outputs():
    if not __debug__ or not primary.local_business():
        raise RuntimeError("须在本机业务库启用 Python 断言")
    if WORK.is_symlink() or RESULT.is_symlink():
        raise ValueError("仅本地隔离试验")
    verify_release()
    WORK.mkdir(mode=0o700, parents=True, exist_ok=True)
    RESULT.mkdir(mode=0o700, parents=True, exist_ok=True)


def build():
    outputs()
    with reader() as c:
        check(c)
        with patch.object(source, "CACHE", WORK):
            if not (WORK / "bank.npz").is_file():
                source.archive(c)
            assert read(WORK / "bank.json") == read(OLD / "bank.json")
        limits = read(OLD / "inputs.json")
        logs = {r["day"]: r for r in read(OLD / "seals-dec.json")}
        for info in limits:
            d = date.fromisoformat(info["day"])
            if d > ASOF.date():
                continue
            t = datetime.fromisoformat(info["cutoff"])
            assert t == frames.issue(d, 11)
            p = WORK / "inputs" / f"{d}.npz"
            if not p.exists():
                rebuilt, _ = source.production(c, d, t, out=p.parent)
                assert rebuilt == info, [k for k in info if info[k] != rebuilt[k]]
            with patch.object(frames, "CACHE", WORK):
                f = frames.local_input(info)
            assert f.signature() == logs[str(d)]["input"]
            print(d, info["end"], info["weighted"], info["predicted"], flush=True)
    with patch.object(frames, "CACHE", WORK):
        b = frames.load_bank()
        print("bank", b["loads"].shape, flush=True)
    print("rebuilt 23 real cutoff frames", flush=True)


if __name__ == "__main__":
    build()
