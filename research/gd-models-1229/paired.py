"""Read the two original pre-delivery trials and evaluate only completed, received hours."""

from __future__ import annotations

import json
from datetime import date, datetime

import numpy as np
from data import HERE, LOCAL, M, check, digest, f, hashfile, reader
from frames import load_npz

FOLDER = HERE / "forward"
RECEIPT = "withheld-digest-14"


def frozen():
    manifest = FOLDER / "receipt.json"
    if hashfile(manifest) != RECEIPT:
        raise ValueError("首次留样回执已改变")
    doc = json.loads(manifest.read_text())
    if hashfile(FOLDER / "first-run.tar.gz") != doc["sources"]:
        raise ValueError("首次留样代码或证据已改变")
    assert [r["day"] for r in doc["dates"]] == ["2026-12-30", "2026-12-31"]
    for item in doc["dates"]:
        d = date.fromisoformat(item["day"])
        cutoff = datetime.fromisoformat(item["cutoff"])
        stamp = datetime.fromisoformat(item["generated"])
        assert cutoff <= stamp and stamp.astimezone(LOCAL).date() < d
        blob = FOLDER / (item["day"] + ".npz")
        if hashfile(blob) != item["file_sha"]:
            raise ValueError("原始预测文件校验失败")
        batch = load_npz(blob)
        if digest(**batch) != item["digest"]:
            raise ValueError("留样预测内容与原回执不一致")
        assert len(set(batch["ids"])) == item["predicted"] == 520
        np.testing.assert_allclose(batch["base"].sum(0), batch["allocation"].sum(0), atol=1.0e-8, rtol=0)
        assert np.array_equal(batch["base"][batch["lock"]], batch["allocation"][batch["lock"]])
        yield item, batch


def compare(batch, observed):
    codes = batch["ids"]
    ok = np.isin(codes, list(observed))
    if not ok.any():
        return {"状态": "等待完整户日到件", "评分户数": 0}
    actual = np.array([observed[k] for k in codes[ok]], float)
    if actual.shape != (int(ok.sum()), 24) or not np.isfinite(actual).all():
        raise ValueError("实绩必须是完整、有限的 24 点")
    out = {"状态": "完整" if ok.all() else "部分到件", "评分户数": int(ok.sum())}
    for k, name in (("base", "工作台"), ("allocation", "只改逐户分配"), ("joint", "分层组合")):
        e = batch[k][ok] - actual
        p = abs(actual.sum(0)).sum()
        u = abs(actual).sum()
        out[name] = {
            "组合逐时WAPE百分比": float(100 * abs(e.sum(0)).sum() / p) if p else None,
            "逐户逐时WAPE百分比": float(100 * abs(e).sum() / u) if u else None,
            "逐户绝差MWh": float(abs(e).sum()),
        }
    gain = out["工作台"]["逐户绝差MWh"] - out["只改逐户分配"]["逐户绝差MWh"]
    rest = float(abs(batch["base"][~ok] - batch["allocation"][~ok]).sum())
    out["仅重分逐户绝差减少MWh"] = gain
    out["若仅补未到件户的减少量界限MWh"] = [gain - rest, gain + rest]
    return out


def review(c, now):
    if now.tzinfo is None or now > datetime.now(LOCAL):
        raise ValueError("复核时刻必须带时区且不在未来")
    check(c)
    result = []
    for item, batch in frozen():
        d = date.fromisoformat(item["day"])
        row = {
            "交付日": item["day"],
            "资料截止": item["cutoff"],
            "首次生成": item["generated"],
            "预测户数": len(batch["ids"]),
            "工作台与新分配日量MWh": item["totals"]["base"],
            "分层试验日量MWh": item["totals"]["joint"],
        }
        if d >= now.astimezone(LOCAL).date():
            row.update({"状态": "交付日尚未结束", "评分户数": 0})
        else:
            source, y, missing = f.similar_pairs.received_labels(
                c, M, d, now, "settlement_user", set(batch["ids"])
            )
            assert y.keys() | missing.keys() == set(batch["ids"]) and not y.keys() & missing.keys()
            row.update({"实绩修订": source["revision"]})
            row.update(compare(batch, y))
        result.append(row)
    return {"市场": "广东零售", "用途": "独立留样复核", "实绩截止": now.isoformat(), "结果": result}


if __name__ == "__main__":
    with reader() as c:
        print(json.dumps(review(c, datetime.now(LOCAL)), ensure_ascii=False, indent=2))
