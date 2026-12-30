"""Explain actual reference use, and stress the December 23 receipt without mutating history."""

from datetime import date
from unittest.mock import patch

import basis
import breadth
import explain
import exposure
import frames
import issue_round
import normal
import numpy as np
import signals
import trial
from basis import OUT, PRIOR, RESULT, read
from data import BOOK, STOP, M, check, digest, f, hashfile, pack, reader, save
from predict_total import METHODS, History, predict
from response import Difference
from source_round import forecast

from src.modeling.forward_archive import Scope
from src.versions import load_frozen


def card(fr, records):
    flag = np.zeros(len(fr.ids), np.int8)
    first = np.zeros(len(fr.ids), int)
    last = np.zeros(len(fr.ids), int)
    for i, u in enumerate(fr.ids):
        row = records[u]
        tag = row.get("fallback")
        if tag not in ("up", "down"):
            continue
        flag[i] = 1 if tag == "up" else -1
        dates = [date.fromisoformat(d) for d in row["dates"]]
        assert max(dates) <= fr.end and len(dates) > 0
        first[i] = (min(dates) - fr.day).days + 56
        last[i] = (max(dates) - fr.day).days + 56
        assert first[i] >= 0 and last[i] < len(fr.x)
        avg = fr.x[[(d - fr.day).days + 56 for d in dates], i].mean(0)
        np.testing.assert_allclose(avg, fr.base[i], atol=1e-7, rtol=0)
    return {"flag": flag, "first": first, "last": last}


def capture_card(users, pack0):
    out = {}
    for row in users:
        u = row["user_code"]
        if "reference_fallback" in row:
            label = pack0["pool_trial"]["details"][u]["labels"][0]
            out[u] = {"fallback": label, "dates": row["reference_dates"]}
        else:
            out[u] = {}
    return out


def receipt(conn, rows, fr, fit):
    (r,) = [
        i
        for i in read(RESULT / "vintages.json")["batches"]
        if i["revision"] != i["db_proxy_revision"]
    ]
    assert (r["day"], r["revision"], r["db_proxy_revision"]) == ("2026-12-23", 26, 27)
    assert str(fr.day) == r["day"]
    paths = [
        p
        for folder in Scope(M, BOOK).folders(f.HOME, "batches")
        for p in folder.glob("*/*/forecast.json.gz")
        if hashfile(p) == r["batch"]
    ]
    (path,) = paths
    doc = load_frozen(path)
    assert r["cutoff"] == doc["origin"]["cutoff"] and r["day"] == doc["origin"]["day"]
    original = f.similar.from_pack
    records = {}

    def receive(*args, **kwargs):
        users, meta = original(*args, **kwargs)
        records.update(capture_card(users, args[1]))
        return users, meta

    with (
        patch.object(normal.history, "changes", normal.sample_view(rows)),
        patch.object(f.similar, "from_pack", receive),
    ):
        info, z = issue_round.archive_at(conn, fr.day, fr.t, doc["source"])
    assert (
        z.pop("common").all()
        and info["revision"] == 26
        and info["source_at"] == doc["source"]["available_at"]
    )
    z["ids"] = np.asarray(z["ids"])
    alt = frames.Frame(fr.day, fr.t, date.fromisoformat(info["end"]), **z)
    assert np.array_equal(alt.ids, fr.ids)
    pack(basis.WORK / "fallback" / "alt.npz", **card(alt, records))
    m, w, _ = predict(alt, fit, History())
    return alt, m, forecast(alt, m, w[METHODS.index("joint")]), info


def capture_refs(conn, rows, db):
    # Only record the three largest retrospective positive gaps and summary counts.
    leaders = [v["name"] for v in read(OUT / "exposure.json")["positive"][:3]]
    names = explain.names()
    key = {u: v for u, v in names.items() if v in leaders}
    assert len(key) == 3
    result = []
    original = f.similar.from_pack
    for info, (fr, m, p, _, _) in zip(basis.jobs(), db, strict=True):
        raw = frames.local_input(info)
        focus = {}

        def capture(*args, fr=fr, m=m, p=p, focus=focus, **kwargs):
            users, meta = original(*args, **kwargs)
            assert len(users) == 520
            pack(
                basis.WORK / "fallback" / f"{fr.day}.npz",
                **card(fr, capture_card(users, args[1])),
            )
            if fr.day.day < 8:
                return users, meta
            for item in users:
                u = item["user_code"]
                if u not in key:
                    continue
                i = np.searchsorted(fr.ids, u)
                assert m[i] and fr.ids[i] == u
                dates = list(map(str, item["reference_dates"]))
                assert dates and max(dates) <= str(fr.end)
                np.testing.assert_array_equal(
                    np.array(item["values"], float), fr.base[i]
                )
                focus[key[u]] = {
                    "references": dates,
                    "mode": item.get("reference_fallback", "分时加权"),
                    "base": float(fr.base[i].sum()),
                    "allocated": float(p[i].sum()),
                }
            return users, meta

        with patch.object(f.similar, "from_pack", capture):
            regenerated = normal.new_frame(conn, rows, raw, info)
        assert fr.signature() == regenerated.signature()
        if fr.day.day < 8:
            continue
        assert len(focus) == 3
        result.append({"day": str(fr.day), "end": str(fr.end), "users": focus})
        print(
            fr.day,
            focus[leaders[0]]["mode"],
            focus[leaders[0]]["references"],
            flush=True,
        )
    return result


def stress(raw, db):
    ids, _, y, p, *_ = exposure.panel(db, raw)
    _, groups = exposure.fixed_groups(db[5][0])
    totals, order = exposure.attribution(y[5:], p[5:], groups)
    nm = explain.names()
    main = read(OUT / "exposure.json")["positive"]
    totals["retained10"] = len(
        {nm[ids[i]] for i in order[:10]} & {v["name"] for v in main[:10]}
    )
    totals["same10_mwh"] = float(
        np.nansum(
            (y - p)[
                5:,
                np.isin(
                    ids, [u for u in ids if nm[u] in [v["name"] for v in main[:10]]]
                ),
            ]
        )
    )
    return totals


def run():
    with basis.workspace():
        db = list(basis.december())
        bank = frames.load_bank()
        with reader() as conn:
            check(conn)
            rows, loads, proof = normal.plan(bank, conn)
            assert proof == read(PRIOR)["source"]
            fit = Difference(loads, bank["weather"], STOP)
            assert fit.record == read(PRIOR)["trace"]["fit"]
            j = next(i for i, r in enumerate(db) if r[0].day.day == 23)
            alt, m, p, info = receipt(conn, rows, db[j][0], fit)
            print("alt", alt.day, alt.end, info["revision"], flush=True)
            references = capture_refs(conn, rows, db)
        db[j] = (alt, m, p, *db[j][3:])
        ledger = signals.Ledger()
        records = []
        for i, (fr, m, p, *_) in enumerate(db):
            moves, _, _ = breadth.propose(fr, m, p, ledger, fit)
            levels = signals.apply_level(fr, m, p, moves)
            if i < j:
                z = frames.load_npz(basis.WORK / "breadth" / "dec" / f"{fr.day}.npz")
                np.testing.assert_allclose(z["levels"], levels, atol=1e-12, rtol=0)
            if i >= 5:
                records.append((fr, m, p, levels))
        raw, _ = basis.labels()
        totals = stress(raw, db)
        rows = []
        for fr, m, p, levels in records:
            y = basis.actual(fr, raw)
            rows.append(
                trial.score_row(fr, m, p, np.isfinite(y).all(1), y, {"levels": levels})
            )
        summary = trial.score(rows, breadth.METHODS)
        assert (
            abs(summary["models"]["joint"]["net"] + totals["customers"]["net"]) < 1e-7
        )
        save(
            OUT / "references.json",
            {
                "original": references,
                "alternate": {
                    "revision": 26,
                    "day": str(alt.day),
                    "recognized": info["source_at"],
                    "cutoff": alt.t.isoformat(),
                    "end": str(alt.end),
                    "inputs": alt.signature(),
                    "forecast": digest(prediction=db[j][2]),
                    "exposure": totals,
                    "scores": summary,
                },
            },
        )


if __name__ == "__main__":
    run()
