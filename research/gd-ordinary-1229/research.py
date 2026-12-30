"""Read-only study entry point for the December 29 ordinary-day review."""

import argparse
import os
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory, mkdtemp
from unittest.mock import patch

import basis
import entry
import inputs_local
import numpy as np
import signals
from basis import HERE, OUT, PRIOR, read
from data import hashfile

FILES = (
    "basis",
    "trial",
    "exposure",
    "balance",
    "breadth",
    "references",
    "backref",
    "information",
    "sensitivity",
    "cohorts",
)
MODELS = ("changes", "balance", "breadth", "backref")


def boundary_tests():
    x = np.ones((7, 42))
    x[0, :4] = 3
    x[1, :3] = 0
    x[2, :2] = 2
    x[3, :3] = [3, np.nan, 3]
    x[4, :4] = 4
    x[5, :4] = 4
    x[6, :4] = 4
    x[6, 4:] = np.nan
    active = np.arange(7) != 4
    shift, _ = signals.steps(x, np.array([1.0, 1.0, 1.0, 1.0, 1.0, 4.0, 1.0]), active)
    np.testing.assert_array_equal(shift, [2.0, -1.0, 0.0, 0.0, 0.0, 0.0, 0.0])
    assert not signals.rank(np.array([np.nan, 2.0, 3.0]))[0]
    assert signals.is_last(basis.date(2026, 11, 30)) and not signals.is_last(
        basis.date(2026, 11, 29)
    )


def results(root=OUT):
    def get(name):
        return read(root / (name + ".json"))

    info = get("exposure")
    metrics = info["dec18"]
    c = metrics["customers"]
    assert c["under"] + c["over"] + c["even"] == metrics["entities"] == 496
    assert metrics["cases"] == 8831 and len(info["dates"]) == 18
    assert abs(c["short"] - c["excess"] - c["net"]) < 1e-7
    for rows in ("dec18", "fixed18", "dec15", "dec23"):
        g = info[rows]["groups"]
        assert (
            abs(g["no20"]["net"] + g["top20"]["net"] - info[rows]["customers"]["net"])
            < 1e-7
        )
        assert (
            abs(
                g["size"]["net"]
                + g["mid"]["net"]
                + g["tail"]["net"]
                - info[rows]["customers"]["net"]
            )
            < 1e-7
        )
    independent = get("sensitivity")["check"]
    assert abs(independent["net"] - c["net"]) < 1e-7
    assert abs(independent["top10"] - metrics["groups"]["top10"]["net"]) < 1e-7
    cohorts = get("cohorts")
    monthly = cohorts["dec"]["totals"]
    assert monthly["observed"] == metrics["groups"]["rise"]["cases"]
    assert abs(monthly["selected"] - metrics["groups"]["rise"]["net"]) < 1e-7
    assert abs(monthly["book"] - c["net"]) < 1e-7
    assert abs(monthly["absolute"] - independent["daily_abs"]) < 1e-7
    for name, check in cohorts["middle"].items():
        group = metrics["groups"][name]
        assert abs(group["net"] - check["net"]) < 1e-7
        assert (
            abs(
                group["on_short_days"]
                - group["on_excess_days"]
                - check["daily_contribution"]
            )
            < 1e-7
        )
        assert (
            sum(
                d * s > 0 for d, s in zip(metrics["daily"], group["daily"], strict=True)
            )
            == check["same_days"]
        )
    assert cohorts["middle"]["trim20"]["same_days"] == 18
    rolling = get("changes")["scores"]["dec18"]["models"]["rise"]
    for metric in ("daily", "hourly"):
        assert abs(monthly["scores"]["rolling"][metric] - rolling[metric]) < 1e-8
    for key, days in (("sim4", 93), ("sim5", 87)):
        months = cohorts[key]["months"]
        totals = cohorts[key]["totals"]
        assert (
            len(months) == 6
            and sum(m["days"] for m in months.values()) == totals["days"] == days
        )
        assert sum(m["selected"] > 0 for m in months.values()) == 5
        assert sum(m["selected"] * m["book"] < 0 for m in months.values()) == 2
        for m in [*months.values(), totals]:
            assert abs(m["book"] - m["selected"] - m["others"]) < 1e-7
            assert m["observed"] <= m["eligible"] <= m["days"] * 20
    ref = get("references")
    assert (
        ref["alternate"]["revision"] == 26
        and ref["alternate"]["exposure"]["retained10"] == 10
    )
    firm = info["positive"][0]
    old = [r["users"][firm["name"]] for r in ref["original"][:9]]
    assert len(old) == 9 and all(
        r["mode"] == "全天用电持续上升"
        and r["references"]
        and max(r["references"]) < "2026-12-01"
        for r in old
    )
    np.testing.assert_allclose(
        [r["allocated"] for r in old], firm["expected"][:9], atol=1e-10, rtol=0
    )
    for name in MODELS:
        s = get(name)
        assert len(s["issued"]) == 3
        for key, d in s["scores"].items():
            if key.startswith("sim"):
                assert d["days"] == 179
            else:
                old = read(PRIOR)["scores"][key]
                assert d["coverage"] == old["coverage"]
                assert (
                    abs(
                        d["models"]["joint"]["hourly"] - old["models"]["both"]["hourly"]
                    )
                    < 1e-8
                )
            for m in d["models"].values():
                assert (
                    0 <= m["daily"] <= m["hourly"] + 1e-7
                    and m["win"] + m["loss"] <= d["days"]
                )
    for k in ("dec", "sim4", "sim5"):
        for number in ("5", "10"):
            for v in get("plans")[k][number].values():
                for metric in ("hourly", "daily"):
                    assert (
                        max(v[i][metric] for i in ("+0", "-10", "+10"))
                        <= v["worst_in_band"][metric] + 1e-9
                    )
    return info


def verify():
    if not __debug__ or basis.RUN != HERE or OUT.is_symlink():
        raise RuntimeError("请通过 study 使用原研究目录，开启 Python 断言")
    seal = read(HERE / "manifest.json")
    for name, signature in seal.items():
        p = HERE / name
        if p.is_symlink() or not p.is_file() or hashfile(p) != signature:
            raise ValueError(f"研究文件不一致，请检查 {name}")
    with TemporaryDirectory(dir=HERE, prefix="audit-") as path:
        from pathlib import Path

        with patch.object(inputs_local, "WORK", Path(path)):
            entry.audit()
    assert (
        hashfile(PRIOR)
        == "withheld-digest-12"
    )
    assert (
        hashfile(PRIOR.parent / "normal.py")
        == "withheld-digest-05"
    )
    boundary_tests()
    info = results()
    print(
        f"已核对本轮 {len(seal)} 项，主窗口 {info['dec18']['cases']:,} 个完整户日，两档各 179 个非自然月末模拟日。",
        flush=True,
    )
    return seal


def reproduce():
    seal = verify()
    temp = HERE / mkdtemp(prefix="retry-", dir=HERE)
    try:
        for stage in FILES:
            print("重算", stage, flush=True)
            subprocess.run(
                [sys.executable, "-B", "-u", str(HERE / f"{stage}.py")],
                env={**os.environ, "GD_DAY_REPLAY": str(temp)},
                check=True,
                cwd=HERE.parents[1],
            )
        results(temp / "result")
        for name, sha in seal.items():
            if name.startswith("result/"):
                assert hashfile(temp / name) == sha, name
        assert verify() == seal
    except BaseException:
        print("保留复算目录", temp, file=sys.stderr)
        raise
    shutil.rmtree(temp)
    n = sum(name.startswith("result/") for name in seal)
    print(f"独立重建 393 批并复算全部结果，{n} 份结果签名一致。")


def report():
    verify()
    a = read(OUT / "exposure.json")["dec18"]
    print("实绩减组合分回量，正值为少估，单位 MWh")
    for title, tag in (
        ("事前规模 20", "size"),
        ("事前波动 20", "volatility"),
        ("事前上升 20", "rise"),
        ("事后少估 10", "top10"),
        ("事后绝差 20", "absolute20"),
    ):
        t = a["groups"][tag]
        print(f"{title}  {t['net']:+8.2f}  组合少估日 {t['on_short_days']:+8.2f}")
    cohorts = read(OUT / "cohorts.json")
    center = cohorts["middle"]["trim20"]
    print(
        f"少估及多估各去 20 户后，{center['n']} 户净少估 {center['net']:.2f} MWh，{center['same_days']} 天与组合偏差方向一致。"
    )
    for k, t in (("sim4", "D−5"), ("sim5", "D−6")):
        c = cohorts[k]["totals"]
        print(
            f"跨月固定增量名单 {t} 共 {c['days']} 天，入选户 {c['selected']:+.2f} MWh，其他户 {c['others']:+.2f} MWh。"
        )
    print("日量 / 逐时 WAPE (%)       基准          同星期方向确认")
    for tag, ds in read(OUT / "breadth.json")["scores"].items():
        b, c = (ds["models"][k] for k in ("joint", "weekday_breadth"))
        print(
            f"{tag:<15}{b['daily']:.4f} / {b['hourly']:.4f}   {c['daily']:.4f} / {c['hourly']:.4f}"
        )
    print("仅供回放。不调整采用、交易申报或高供低计变损。")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="广东组合普通日研究")
    p.add_argument(
        "mode", nargs="?", choices=("report", "verify", "reproduce"), default="report"
    )
    {"report": report, "verify": verify, "reproduce": reproduce}[p.parse_args().mode]()
