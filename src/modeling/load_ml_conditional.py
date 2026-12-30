"""Read the three frozen prediction archives for Guangdong calibration."""

import csv
from calendar import monthrange
from datetime import date

from . import load_ml_sequence as seq
from .load_ml_inputs import OUT as INPUT, ROOT

SEQUENCE = ROOT / "load-ml-sequence"
BASE = "跨源固定大户"
EXTRA = "仅补充源改选"
HALF = "固定一半"


def calendar_group(day):
    if day.day == monthrange(day.year, day.month)[1]:
        return "月末"
    return "月初" if day.day == 1 else "其他"


def choice(source, trained, day):
    if source not in ("三源", "回退"):
        raise ValueError("来源未知")
    if not trained:
        return HALF
    return seq.FREE if source == "回退" and calendar_group(day) != "月末" else seq.MAIN


def frames(lag, *, input_root=None):
    import numpy as np

    with (SEQUENCE / "训练.csv").open(encoding="utf-8-sig") as f:
        train = {r["日期"]: r for r in csv.DictReader(f) if int(r["滞后"]) == lag}
    with (SEQUENCE / "daily.csv").open(encoding="utf-8-sig") as f:
        refs = {
            r["day"]: r
            for r in csv.DictReader(f)
            if int(r["lag"]) == lag and r["model"] == BASE
        }
    if len(refs) != 185 or refs.keys() != train.keys():
        raise ValueError("日期不符")
    for day, r in sorted(refs.items()):
        d = date.fromisoformat(day)
        t = train[day]
        ready = bool(int(r["trained"]))
        if (
            (d - date.fromisoformat(r["end"])).days != lag + 1
            or t["截止"] != r["end"]
            or t["末标签"] > r["end"]
            or ready != (int(t["训练日"]) >= 14)
            or ready != bool(t["末标签"])
        ):
            raise ValueError("训练窗口不符")
        pick = choice(r["source"], ready, d)
        name = f"{lag}-{day}.npz"
        with (
            np.load(ROOT / "load-ml-fusion" / "predictions" / name) as old,
            np.load(ROOT / "load-ml-rank-fusion" / "predictions" / name) as new,
            np.load((input_root or INPUT) / f"guangdong{lag}" / f"{day}.npz") as data,
            np.load(SEQUENCE / "predictions" / name) as frozen,
        ):
            base, extra, protected = old[BASE], new[EXTRA], old["protected"]
            move = frozen["move"]
            if not (
                np.array_equal(old["users"], new["users"])
                and np.array_equal(old["users"], data["users"])
                and str(data["end"]) == r["end"]
                and np.array_equal(base[protected], extra[protected])
                and move.shape == base.shape
                and (ready or not move.any())
            ):
                raise ValueError("名单、截止或残差不符")
            anchor = (base + extra) / 2
            corrected = anchor if pick == HALF else seq.correction(anchor, move, protected, pick)
            if not np.array_equal(corrected[protected], base[protected]):
                raise ValueError("守恒或大户校验失败")
            info = {key: r[key] for key in ("day", "end", "source", "kind")}
            info["period"] = calendar_group(d)
            yield info, anchor, protected, corrected, data
