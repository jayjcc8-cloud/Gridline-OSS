"""Rebuild the immutable ordinary-day fit from the signed research inputs, never on receipt."""

import hashlib
import json
import pickle
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import archive
import basis
import data
import frames
import normal
import population
import thermal
from data import STOP, check, hashfile, reader
from inputs_local import OLD, read
from rerun import verify_release
from response import Difference

from src import primary

HERE = Path(__file__).resolve().parent
WEIGHTS = HERE / "trained.bin"
REFERENCE = "withheld-digest-21"
TRAINED = None  # No model file is authorized by this snapshot.


def reference():
    index = archive.HERE / "manifest.json"
    if index.is_symlink() or hashfile(index) != REFERENCE:
        raise ValueError("广东参考日研究归档清单变化，请核对原件")
    ref = read(index)
    for name, signature in ref.items():
        path = archive.HERE / name
        if name.endswith(".py") and (path.is_symlink() or hashfile(path) != signature):
            raise ValueError(f"参考日研究源文件 {name} 已变化，请核对原版本")
    return ref


def build():
    if not __debug__ or not primary.local_business():
        raise ValueError("仅在本机只读业务库复原，须启用断言")
    verify_release()
    ref = reference()
    assert hashfile(archive.OUT / "thermal_check.json") == ref["result/thermal_check.json"]
    expected = read(archive.OUT / "thermal_check.json")["training"]
    assert hashfile(basis.PRIOR) == "withheld-digest-12"
    with TemporaryDirectory(dir=HERE) as temp:
        cache = Path(temp)
        with reader() as conn, patch.object(data, "CACHE", cache), patch.object(frames, "CACHE", cache):
            check(conn)
            data.archive(conn)
            assert read(cache / "bank.json") == read(OLD / "bank.json")
            bank = frames.load_bank()
            _, bank["loads"], proof = normal.plan(bank, conn)
            assert proof == read(basis.PRIOR)["source"]
        fit = Difference(bank["loads"], bank["weather"], STOP)
        assert fit.record == read(basis.PRIOR)["trace"]["fit"]
        fits = {}
        for lag in (5, 6, 7):
            rows = []

            def take(stop, gap, z, y, lag=lag, rows=rows):
                assert stop == STOP and z.day <= STOP and z.gap == gap == lag
                rows.append((z.day, z.design, y, thermal.exposure(z)))

            model = population.Estimate(*population.fit_rows(bank, STOP, lag, take), STOP, lag)
            fits[lag] = thermal.Fit(model, rows)
            assert fits[lag].proof == expected[f"{STOP}-{lag}"]
        payload = pickle.dumps((fit, fits), protocol=5)
        sig = hashlib.sha256(payload).hexdigest()
        if sig != TRAINED:
            raise ValueError("重建权重与定版指纹不符，未写入")
        if WEIGHTS.exists():
            if WEIGHTS.is_symlink() or hashfile(WEIGHTS) != sig:
                raise ValueError("重建与已冻结权重不一致，保留原件")
        else:
            local = cache / WEIGHTS.name
            local.write_bytes(payload)
            WEIGHTS.hardlink_to(local)
        print(
            json.dumps(
                {
                    "sha256": sig,
                    "paired": fit.record["pairs"],
                    "rows": {k: v.proof["n"] for k, v in fits.items()},
                }
            )
        )


if __name__ == "__main__":
    build()
