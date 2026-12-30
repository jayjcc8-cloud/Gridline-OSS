"""Read-only local entry point. Reproduction never overwrites the frozen evidence."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime

import incoming
import replay
import rerun
from data import LOCAL, ROOT, hashfile
from explain import ROSTER
from source_round import HOME, OUT, RUN, read
from verify import ORIGINAL

MANIFEST = HOME / "manifest.json"
LABELS = (
    ROOT
    / "private-data/guangdong/settlements/files/example.xlsx"
)
RUNNERS = (
    "source_round",
    "issue_round",
    "issue_follow",
    "calendar_fit",
    "offset",
    "assessment",
    "explain",
    "scenarios",
    "follow_score",
    "calendar_score",
    "outside",
    "combine",
    "checks",
)


def audit():
    if not __debug__ or RUN != HOME or HOME.is_symlink():
        raise RuntimeError("请从原始研究目录运行，不能关闭断言")
    manifest = read(MANIFEST)
    for path, value in manifest.items():
        target = HOME / path
        if target.is_symlink() or not target.is_file() or hashfile(target) != value:
            raise RuntimeError(f"封存文件校验失败，请核对 {path}")
    assert len([x for x in manifest if x.startswith("result/")]) == 18
    rerun.verify_release()
    replay.verify()
    assert hashfile(LABELS) == ORIGINAL
    assert hashfile(ROSTER) == read(OUT / "attribution.json")["roster"]
    assert len(list(incoming.sealed())) == 2
    verify = read(OUT / "checks.json")["direct"]
    assert len(verify) == 3
    combined = read(OUT / "combined.json")
    for key in ("sim4", "sim5"):
        assert combined[key]["days"] == 185 and combined[key]["end"]["days"] == 6
        assert (
            abs(combined[key]["models"]["hybrid"]["hourly"] - verify[key]["hourly"])
            < 1e-8
        )
    print(
        f"已校验本轮 {len(manifest)} 项，历史 393 批，时点对照 13 批，两份观察。",
        file=sys.stderr,
    )
    return manifest


def report():
    hist = read(OUT / "metrics.json")
    cal = read(OUT / "calendar_scores.json")
    both = read(OUT / "combined.json")
    print("广东组合逐时 WAPE（%）。分母仅含同户已到件电量。")
    print("样本          工作台   原日量   原联合   月末规则   分开处理")
    for k in ("dec18", "dec23", "fixed18", "sim4", "sim5"):
        models = hist[k]["models"]
        values = [models[name]["hourly"] for name in ("base", "ensemble", "joint")]
        if k in both:
            values += [both[k]["models"][name]["hourly"] for name in ("edge", "hybrid")]
        else:
            values += [models["joint"]["hourly"], cal[k]["models"]["omit"]["hourly"]]
        print(f"{k:<11}", *(f"{t:8.4f}" for t in values))
    for k, gap in (("sim4", 5), ("sim5", 6)):
        x = both[k]
        print(f"D−{gap}　末日 6 天、其他 179 天，使用相同历史日期。")
        for group in ("end", "normal", "models"):
            q = x["models"] if group == "models" else x[group]["models"]
            a = q["joint"]
            b = q["hybrid"]
            print(
                f"{group:8s} {a['hourly']:.4f}% → {b['hourly']:.4f}%　净偏差 {a['net']:+.1f} → {b['net']:+.1f} MWh"
            )
    print("12 月未覆盖最后一天。历史模拟用回填资料。研究版本不能替代已采用预测。")


def child():
    assert RUN != HOME and RUN.is_dir() and not any(RUN.iterdir())
    import importlib

    import calendar_fit
    import issue_follow
    import issue_round
    import offset
    import source_round

    def prior(path):
        return read(HOME / "result" / path.name)

    for stage in RUNNERS:
        print(datetime.now(LOCAL).isoformat(), stage, flush=True)
        with (RUN / "stages.log").open("a") as log:
            from contextlib import redirect_stderr, redirect_stdout

            with redirect_stdout(log), redirect_stderr(log):
                if stage == "source_round":
                    source_round.prepare()
                elif stage == "issue_round":
                    issue_round.run(prior(issue_round.OBS))
                elif stage == "issue_follow":
                    issue_follow.run(prior(issue_follow.FUTURE))
                elif stage == "calendar_fit":
                    calendar_fit.run(prior(calendar_fit.OBSERVE))
                elif stage == "offset":
                    offset.run(prior(offset.FILE))
                else:
                    importlib.import_module(stage).run()


def reproduce(manifest):
    temp = tempfile.mkdtemp(dir=HOME, prefix="recheck-")
    env = {**os.environ, "GD_FEEDBACK_SCRATCH": temp}
    from pathlib import Path

    root = Path(temp)
    try:
        subprocess.run(
            [sys.executable, "-Bu", str(HOME / "entry.py"), "multiple-stages"],
            cwd=ROOT,
            env=env,
            check=True,
        )
        files = {k: v for k, v in manifest.items() if k.startswith("result/")}
        assert {str(p.relative_to(root)) for p in (root / "result").iterdir()} == set(
            files
        )
        for path, value in files.items():
            if hashfile(root / path) != value:
                raise RuntimeError(f"独立复算不一致 {path}")
        assert audit() == manifest
        print(
            datetime.now(LOCAL).isoformat(),
            "已从原始输入独立重建、重训、复算，所有",
            len(files),
            "份结果逐字节相同。",
            hashfile(MANIFEST),
        )
    except BaseException:
        print("复算现场保留在", temp, file=sys.stderr)
        raise
    else:
        shutil.rmtree(root)


def main():
    if sys.argv[1:] == ["multiple-stages"] and RUN != HOME:
        child()
        return
    p = argparse.ArgumentParser(
        prog="study",
        description="广东组合研究。只读取本机已到件资料，结果与业务预测隔离。",
    )
    p.add_argument(
        "action",
        nargs="?",
        default="report",
        choices=("report", "verify", "review", "reproduce"),
    )
    action = p.parse_args().action
    manifest = audit()
    if action == "report":
        report()
    elif action == "review":
        print(
            json.dumps(incoming.review(), ensure_ascii=False, indent=2, allow_nan=False)
        )
    elif action == "reproduce":
        reproduce(manifest)


if __name__ == "__main__":
    main()
