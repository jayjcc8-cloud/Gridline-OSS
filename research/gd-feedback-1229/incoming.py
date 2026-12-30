"""Inspect pre-delivery research in place. Read labels only when delivery has ended."""

from __future__ import annotations

from datetime import date, datetime

import calendar_fit
import issue_follow
import issue_round
import numpy as np
import offset
from data import ASOF, LOCAL, M, check, digest, f, reader
from observation import score
from paired import frozen
from review_pairs import validate
from source_round import read

PRINT = (
    "base",
    "ensemble",
    "joint",
    "profile",
    "change_joint",
    "risk",
    "priority",
    "calendar",
    "edge",
    "groups",
    "hybrid",
)


def sealed():
    a = validate()
    b = issue_follow.verify_follow()
    c = calendar_fit.validate_calendar()
    final = offset.verify()
    docs = [
        read(path)
        for path in (issue_round.OBS, issue_follow.FUTURE, calendar_fit.OBSERVE)
    ]
    moments = [datetime.fromisoformat(d["generated"]) for d in [*docs, final]]
    assert moments == sorted(moments) and all(
        t > ASOF and t.date() == ASOF.date() for t in moments
    )
    expected = [
        [i for i in l if i["key"] == "observe"]
        for l in (a["special"], b["special"], c["extra"])
    ]
    for i, (original, batch) in enumerate(frozen()):
        d = date.fromisoformat(original["day"])
        ids = batch["ids"]
        active = batch["active"]
        ratios = {}
        totals = {}
        for j, doc in enumerate(docs):
            row = doc["records"][i]
            assert (
                row["day"] == original["day"]
                and row["cutoff"] == original["cutoff"] == ASOF.isoformat()
            )
            assert row["through"] == "2026-12-25" and row["revision"] == 28
            assert row["lead"] == (d - ASOF.date()).days and row["lead"] > 0
            assert (
                row["mask"] == digest(m=active)
                and row["inputs"] == docs[0]["records"][i]["inputs"]
            )
            meta = expected[j][i]
            assert row["signature"] == meta[("card", "output", "value")[j]]
            assert row["inputs"] == meta[("inputs", "inputs", "input")[j]]
            for name, product in row["models"].items():
                w = np.array(product["adjustment"])
                assert w.shape == (24,) and np.isfinite(w).all() and (w > 0).all()
                curves = batch["base"].copy()
                curves[active] *= w
                assert product["signature"] == digest(ids=ids, loads=curves)
                assert np.array_equal(curves[~active], batch["base"][~active])
                np.testing.assert_allclose(
                    curves.sum(0), product["hours"], atol=1e-8, rtol=0
                )
                assert abs(curves.sum() - product["total"]) < 1e-8
                if name in ratios:
                    assert np.array_equal(ratios[name], w)
                ratios[name] = w
                totals[name] = float(curves.sum())
        group = final["observations"][i]
        assert group["inputs"] == row["inputs"] and group["day"] == original["day"]
        flags = np.zeros(len(ids), bool)
        flags[group["month_end_indices"]] = True
        assert flags.sum() == 106 and group["names_hash"] == digest(
            ids=np.sort(ids[flags])
        )
        if "offset" in group:
            r = group["offset"]
            w = np.array(r["weight"])
            y = batch["base"].copy()
            y[active] *= w
            assert digest(ids=ids, loads=y) == r["signature"]
            assert abs(y.sum() - r["solution"]["total"]) < 1e-8
            ratios["groups"] = w
            totals["groups"] = float(y.sum())
        else:
            ratios["groups"] = ratios["joint"]
            totals["groups"] = totals["joint"]
        k = group["hybrid"]
        x = batch["base"].copy()
        x[active] *= ratios[k]
        assert digest(ids=ids, loads=x) == group["hybrid_signature"]
        ratios["hybrid"] = ratios[k]
        totals["hybrid"] = totals[k]
        np.testing.assert_allclose(
            ratios["calendar_cap"], ratios["edge"], atol=1e-10, rtol=0
        )
        yield d, batch, flags, ratios, totals, group, moments


def inspect(c, now):
    check(c)
    assert now.tzinfo is not None
    out = []
    for d, batch, flags, ratios, totals, group, moments in sealed():
        assert moments[-1] <= now
        ids = batch["ids"]
        r = {
            "day": str(d),
            "lead": (d - ASOF.date()).days,
            "snapshot": 28,
            "n": len(ids),
            "scored": 0,
            "hybrid": group["hybrid"],
            "forecast_mwh": {m: round(totals[m], 4) for m in PRINT},
        }
        out.append(r)
        if d >= now.astimezone(LOCAL).date():
            r["status"] = "before_delivery_end"
            continue
        src, actual, issues = f.similar_pairs.received_labels(
            c, M, d, now, "settlement_user", set(ids)
        )
        assert (
            actual.keys() | issues.keys() == set(ids)
            and not actual.keys() & issues.keys()
        )
        assert datetime.fromisoformat(src["available_at"]) <= now
        valid = np.isin(ids, list(actual))
        y = np.array([actual.get(i, [np.nan] * 24) for i in ids], float)
        assert y.shape == (len(ids), 24) and np.array_equal(
            valid, np.isfinite(y).all(1)
        )
        r.update(
            revision=src["revision"],
            received_at=src["available_at"],
            scored=int(valid.sum()),
            status="complete"
            if valid.all()
            else "partial"
            if valid.any()
            else "pending",
        )
        if not valid.any():
            continue
        r["scores"] = {m: score(y, valid, batch, ratios[m]) for m in PRINT}
        r["coverage"] = {}
        for name, mask in [("repeat", flags), ("others", ~flags)]:
            chosen = valid & mask
            part = {"selected": int(mask.sum()), "scored": int(chosen.sum())}
            if chosen.any():
                v = score(y, chosen, batch, ratios["joint"])
                part.update(actual=v["actual_mwh"], excess_vs_joint=-v["net_mwh"])
            r["coverage"][name] = part
        assert (
            abs(
                sum(x.get("excess_vs_joint", 0.0) for x in r["coverage"].values())
                + r["scores"]["joint"]["net_mwh"]
            )
            < 1e-7
        )
    return {
        "market": "广东",
        "use": "交付前研究观察，非固定 11 时验收",
        "forecast_cutoff": ASOF.isoformat(),
        "generated": [d.isoformat() for d in moments],
        "scoring_cutoff": now.isoformat(),
        "records": out,
    }


def review():
    with reader() as c:
        return inspect(c, datetime.now(LOCAL))
