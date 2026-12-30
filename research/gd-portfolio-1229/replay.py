"""One local, manual entry for the isolated portfolio study."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import mkdtemp

from data import hashfile
from evaluation import sealed
from inputs_local import HOME, RESULT, outputs, read
from metrics import MAIN
from observation import ORIGINAL_OBSERVATION, inspect

STAGES = (
    "inputs_local.py",
    "freeze.py",
    "evaluation.py",
    "metrics.py",
    "volatile.py",
    "signal_score.py",
    "verify.py",
    "vintage.py",
    "safety.py",
)
FILES = (
    "frozen",
    "volatility",
    "metrics",
    "daily",
    "audit",
    "signal",
    "controls",
    "vintages",
    "observations",
)


def verify():
    record = sealed()
    assert hashfile(RESULT / "observations.json") == ORIGINAL_OBSERVATION
    assert len(record["records"]["dec"]) == 23
    assert sum(map(len, record["records"].values())) == 393
    m = read(HOME / "manifest.json")
    for path, sha in m.items():
        if hashfile(HOME / path) != sha:
            raise RuntimeError(f"研究档案变化，请核对原始结果 {path}")
    print(f"已核对 {len(m)} 个文件、393 批回放及两份交付前研究观察。", file=sys.stderr)
    return m


def reproduce():
    manifest = verify()
    test = Path(mkdtemp(dir=HOME, prefix="reproduce-"))
    try:
        for name in manifest:
            if name.endswith((".py", ".md")):
                shutil.copyfile(HOME / name, test / name)
        (test / "result").mkdir()
        shutil.copyfile(RESULT / "observations.json", test / "result/observations.json")
        for name in STAGES:
            print("独立复现", name, flush=True)
            subprocess.run([sys.executable, "-Bu", str(test / name)], check=True)
        for stem in FILES:
            path = "result/" + stem + ".json"
            if hashfile(test / path) != manifest[path]:
                raise ValueError(f"重算不一致 {stem}")
        print("历史输入、重训、预测、配对评分、原件复算、时点检验和留样复核均一致。")
    except BaseException:
        print("复现失败，保留诊断目录", test, file=sys.stderr)
        raise
    else:
        shutil.rmtree(test)


def report():
    summary = read(RESULT / "metrics.json")
    print("广东组合逐时 WAPE（%），按已到件共同用户评分")
    print("       样本   工作台   日量    曲线    联合   联合相对降幅")
    for key, v in summary.items():
        q = v["models"]
        print(f"{key:>10s}", *(f"{q[k]['hourly']:7.4f}" for k in MAIN), f"{q['joint']['pair']['gain']:.2f}%")
    print("dec18 与 dec23 含重叠日期，fixed 固定 448 户，sim4 和 sim5 为同 185 天的两种历史模拟。")


def main():
    args = argparse.ArgumentParser(prog="study", description="广东组合独立研究，只读原有业务资料。")
    args.add_argument(
        "command", nargs="?", default="report", choices=("report", "review", "verify", "reproduce")
    )
    a = args.parse_args()
    outputs()
    if a.command == "reproduce":
        reproduce()
        return
    verify()
    if a.command == "report":
        report()
    if a.command == "review":
        inspect()


if __name__ == "__main__":
    main()
