"""Reproduce one sealed experiment privately. Never replace originals or train on future deliveries."""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import mkdtemp

from data import CACHE, HERE, ROOT, hashfile
from paired import frozen
from replicate import manifest, read, stable


def verify_release():
    # Local release files include the actual replay timestamp. A clean replay
    # gets a new timestamp and is instead checked by the numeric manifest.
    files = ("audit.json", "segments.json", "context.json", "逐户误差增加名单.md")
    digest = stable({name: hashfile(CACHE / name) for name in files})
    if digest != "withheld-digest-04":
        raise ValueError("交付的评分回执、分组、气象对照或逐户名单有变化，请核对原件")
    audit = read(CACHE / "audit.json")
    checks = {"sealed.json": audit["origins"], "summary.json": audit["summary"]}
    checks.update({f"measured-{k}.json": sha for k, sha in audit["scores"].items()})
    receipt = read(CACHE / "sealed.json")
    checks.update({"inputs.json": receipt["inputs"], "fits.json": receipt["models"]})
    checks.update({f"seals-{k}.json": sha for k, sha in receipt["signatures"].items()})
    for name, expected in checks.items():
        if hashfile(CACHE / name) != expected:
            raise ValueError(f"{name} 与交付回执不符，请核对原件")
    for stop, fit in read(CACHE / "fits.json")["segments"].items():
        if hashfile(CACHE / f"fit-{stop}.bin") != fit["file"]:
            raise ValueError(f"{stop} 的已训练模型与交付回执不符")
    for name, expected in receipt["sources"].items():
        if hashfile(HERE / name) != expected:
            raise ValueError(f"{name} 与冻结的研究代码不符")


def quick():
    verify_release()
    verified = read(CACHE / "verified.json")
    expected = read(HERE / "reference.json")
    assert (
        hashfile(HERE / "reference.json")
        == "withheld-digest-17"
    )
    assert hashfile(HERE / "reference.json") == verified["reference"] and verified["batches"] == 395
    assert manifest(CACHE) == expected
    for item, _ in frozen():
        assert item["digest"] == next(
            s["digest"] for s in read(CACHE / "seals-dec.json") if s["day"] == item["day"]
        )
    print("395 批预测指纹、逐日指标、来源版本、逐户名单和两份交付前留样核对通过。")


def rerun():
    out = Path(mkdtemp(prefix="recheck-", dir=HERE))
    env = {**os.environ, "GD_STUDY_OUTPUT": str(out)}
    try:
        for step in (
            "data",
            "roster",
            "train",
            "predict",
            "evaluate",
            "summarize",
            "checks",
            "exceptions",
            "context",
            "replicate",
        ):
            print("运行", step, flush=True)
            with (out / "verification.log").open("ab") as stream:
                subprocess.run(
                    [sys.executable, "-B", "-u", str(HERE / (step + ".py"))],
                    cwd=ROOT,
                    env=env,
                    stdout=stream,
                    stderr=subprocess.STDOUT,
                    check=True,
                )
        assert read(out / "verified.json") == read(CACHE / "verified.json")
        assert read(out / "context.json") == read(CACHE / "context.json")
    except BaseException:
        print("保留重跑日志与已完成步骤", out, file=sys.stderr)
        raise
    else:
        shutil.rmtree(out)
        print("独立重训、同口径回放、实绩复核和逐户异常名单均与本次交付一致。")


if __name__ == "__main__":
    if sys.argv[1:] == ["verify"]:
        quick()
    elif sys.argv[1:] == ["reproduce"]:
        rerun()
    else:
        raise SystemExit("请使用 study verify 或 study reproduce")
