"""Two separate pre-delivery research observations. Never write to the operational archive."""

import json
import os
import sys
from datetime import date, datetime
from tempfile import NamedTemporaryFile
from unittest.mock import patch

import frames
import numpy as np
from data import ASOF, LOCAL, STOP, M, check, digest, f, hashfile, production, reader
from evaluation import sealed
from frames import local_input
from freeze import bank_data
from inputs_local import OLD, RESULT, WORK, outputs, read
from paired import RECEIPT, frozen
from predict_total import METHODS, History, predict
from response import Difference

SLOTS = ["base", "ensemble", "shape", "joint"]
FILE = RESULT / "observations.json"
ORIGINAL_OBSERVATION = "withheld-digest-11"


def create():
    outputs()
    if FILE.exists():
        raise RuntimeError("已有观察，禁止覆盖")
    if datetime.now(LOCAL).date() != ASOF.date():
        raise RuntimeError("不能事后生成")
    ledger = sealed()
    bank = bank_data()
    fit = Difference(bank["loads"], bank["weather"], STOP)
    assert fit.record == ledger["fit"][-1]
    meta = {r["day"]: r for r in read(OLD / "inputs.json")}
    records = []
    with reader() as conn:
        check(conn)
        for item, z in frozen():
            d = date.fromisoformat(item["day"])
            info, _ = production(conn, d, ASOF, out=WORK / "inputs")
            assert info == meta[str(d)] and info["revision"] == 28
            with patch.object(frames, "CACHE", WORK):
                fr = local_input(info)
            assert (fr.ids == z["ids"]).all() and np.array_equal(fr.base, z["base"]) and len(fr.ids) == 520
            m, r, _ = predict(fr, fit, History())
            assert np.array_equal(m, z["active"]) and item["cutoff"] == ASOF.isoformat()
            rows = {}
            for k in SLOTS:
                field = r[METHODS.index(k)]
                x = fr.base.copy()
                x[m] *= field
                rows[k] = {
                    "multipliers": field.tolist(),
                    "hourly": x.sum(0).tolist(),
                    "total": float(x.sum()),
                    "signature": digest(ids=fr.ids, loads=x),
                }
            stamp = datetime.now(LOCAL)
            assert fr.t < stamp and stamp.date() < d and stamp.date() == ASOF.date()
            records.append(
                {
                    "day": str(d),
                    "lead": (d - stamp.date()).days,
                    "cutoff": fr.t.isoformat(),
                    "generated": stamp.isoformat(),
                    "through": str(fr.end),
                    "revision": info["revision"],
                    "mask": digest(m=m),
                    "inputs": fr.signature(),
                    "predictions": rows,
                }
            )
    record = {
        "title": "仅研究观察，非前日 11 时验收",
        "prior": RECEIPT,
        "release": hashfile(RESULT / "frozen.json"),
        "records": records,
    }
    with NamedTemporaryFile(mode="w", dir=RESULT) as t:
        json.dump(record, t, indent=2, ensure_ascii=False, allow_nan=False)
        t.flush()
        os.fsync(t.fileno())
        os.link(t.name, FILE)
    print("initial seal", hashfile(FILE))


def score(y, covered, batch, ratios):
    actual = y[covered].sum(0)
    p = batch["base"].copy()
    p[batch["active"]] *= ratios
    e = p[covered].sum(0) - actual
    den = abs(actual).sum()
    return {
        "wape": 100 * float(abs(e).sum() / den) if den else None,
        "absolute_mwh": float(abs(e).sum()),
        "net_mwh": float(e.sum()),
        "actual_mwh": float(actual.sum()),
    }


def inspect():
    outputs()
    if hashfile(FILE) != ORIGINAL_OBSERVATION:
        raise ValueError("原始观察指纹不符，请核实首次留存文件")
    doc = read(FILE)
    assert doc["prior"] == RECEIPT and doc["release"] == hashfile(RESULT / "frozen.json")
    now = datetime.now(LOCAL)
    out = []
    with reader() as c:
        check(c)
        for record, (item, batch) in zip(doc["records"], frozen(), strict=True):
            d = date.fromisoformat(record["day"])
            assert record["day"] == item["day"] and record["cutoff"] == item["cutoff"] == ASOF.isoformat()
            stamp = datetime.fromisoformat(record["generated"])
            assert (
                stamp <= now
                and stamp > ASOF
                and stamp.date() < d
                and record["lead"] == (d - stamp.date()).days
            )
            assert record["mask"] == digest(m=batch["active"])
            row = {k: record[k] for k in ("day", "cutoff", "generated", "lead")}
            for k in SLOTS:
                card = record["predictions"][k]
                p = batch["base"].copy()
                p[batch["active"]] *= np.array(card["multipliers"])
                assert digest(ids=batch["ids"], loads=p) == card["signature"]
                np.testing.assert_allclose(p.sum(0), card["hourly"], rtol=0, atol=1e-8)
                assert abs(p.sum() - card["total"]) < 1e-8
            row["total_mwh"] = {k: round(record["predictions"][k]["total"], 3) for k in SLOTS}
            if d >= now.date():
                row.update(status="before_delivery_end", scored=0)
            else:
                lab, ys, issues = f.similar_pairs.received_labels(
                    c, M, d, now, "settlement_user", set(batch["ids"])
                )
                assert ys.keys() | issues.keys() == set(batch["ids"]) and not ys.keys() & issues.keys()
                y = np.array([ys.get(u, [np.nan] * 24) for u in batch["ids"]], float)
                good = np.isfinite(y).all(1)
                row.update(
                    revision=lab["revision"],
                    status="complete" if good.all() else "partial" if good.any() else "pending",
                    scored=int(good.sum()),
                )
                if good.any():
                    row["scores"] = {
                        k: score(y, good, batch, np.array(record["predictions"][k]["multipliers"]))
                        for k in SLOTS
                    }
            out.append(row)
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    if sys.argv[1:] == ["first"]:
        create()
    elif sys.argv[1:]:
        raise SystemExit("只支持读取已留存的观察")
    inspect()
