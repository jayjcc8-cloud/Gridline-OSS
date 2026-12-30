"""Independent replay guard. Only original prediction digests and scores are compared."""

import hashlib
import json
from datetime import date

import numpy as np
from data import ASOF, CACHE, HERE, M, check, digest, f, hashfile, reader, save
from frames import load_npz
from paired import compare, frozen


def read(path):
    return json.loads(path.read_text())


def stable(rows):
    return hashlib.sha256(
        json.dumps(rows, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    ).hexdigest()


def manifest(home):
    models = read(home / "fits.json")["segments"]
    result = {
        "training": read(home / "bank.json")["stream"],
        "original_inputs": stable(read(home / "inputs.json")),
        "fit_data": {
            k: {field: r[field] for field in ("train_sha", "network_sha", "regression_sha", "losses")}
            for k, r in sorted(models.items())
        },
        "score_buckets": {},
        "predictions": {},
    }
    for key in ("dec", "sim4", "sim5"):
        batches = read(home / f"seals-{key}.json")
        result["predictions"][key] = stable(
            [(b["day"], b["cutoff"], b["input"], b["digest"], b["online"]) for b in batches]
        )
    for key in ("dec", "fixed", "sim4", "sim5"):
        rows = read(home / f"measured-{key}.json")
        result["score_buckets"][key] = stable(
            [(r["day"], r["n"], r["label_digest"], r["energy"], r["user_energy"], r["scores"]) for r in rows]
        )
    result["summary"] = stable({k: r["methods"] for k, r in read(home / "summary.json").items()})
    result["sensitivity"] = stable(read(home / "sensitivity.json"))
    result["independent"] = stable(read(home / "readback.json"))
    result["january"] = stable(read(home / "january.json"))
    return result


def forward_test():
    out = []
    receipts = {r["day"]: r for r in read(CACHE / "seals-dec.json")}
    for card, stored in frozen():
        copy = receipts[card["day"]]
        assert copy["digest"] == card["digest"] == digest(**stored)
        assert copy["totals"] == card["totals"]
        out.append(card["day"])
    # Test the post-delivery scoring entry on an actual partial day, not on fabricated labels.
    ds = "2026-12-25"
    b = load_npz(CACHE / "predictions/dec" / f"{ds}.npz")
    old = next(r for r in read(CACHE / "measured-dec.json") if r["day"] == ds)
    assert compare(b, {})["评分户数"] == 0
    with reader() as c:
        check(c)
        _, y, _ = f.similar_pairs.received_labels(
            c, M, date.fromisoformat(ds), ASOF, "settlement_user", set(b["ids"])
        )
    report = compare(b, y)
    assert report["评分户数"] == old["n"] == 448
    for name, key in [("工作台", "base"), ("只改逐户分配", "allocation"), ("分层组合", "joint")]:
        assert abs(report[name]["逐户绝差MWh"] - old["scores"][key]["gross"]) < 1.0e-8
    keep = np.isin(b["ids"], list(y))
    subset = {k: v[keep] for k, v in b.items()}
    full = compare(subset, y)
    assert full["状态"] == "完整" and report["状态"] == "部分到件"
    assert abs(full["工作台"]["逐户绝差MWh"] - report["工作台"]["逐户绝差MWh"]) < 1.0e-8
    one = next(iter(y))
    broken = {**y, one: y[one][:23]}
    try:
        compare(b, broken)
    except ValueError:
        pass
    else:
        raise AssertionError("不完整日进入了评分")
    return {
        "not_delivered": out,
        "partial": 448,
        "zero_coverage_rejected": True,
        "incomplete_day_rejected": True,
    }


def verify():
    expected = read(HERE / "reference.json")
    got = manifest(CACHE)
    mismatch = [k for k in expected if expected[k] != got.get(k)]
    if mismatch:
        raise ValueError("与首轮结果不同 " + ", ".join(mismatch))
    if (HERE / "run/逐户误差增加名单.md").exists() and CACHE != HERE / "run":
        assert hashfile(HERE / "run/逐户误差增加名单.md") == hashfile(CACHE / "逐户误差增加名单.md")
    report = {
        "reference": hashfile(HERE / "reference.json"),
        "matches": list(got),
        "batches": sum(len(read(CACHE / f"seals-{k}.json")) for k in ("dec", "sim4", "sim5")),
        "future": forward_test(),
    }
    save(CACHE / "verified.json", report)
    print("首次运行和独立重训的 395 批输入与预测、四组逐日评分和汇总核对一致。")


if __name__ == "__main__":
    verify()
