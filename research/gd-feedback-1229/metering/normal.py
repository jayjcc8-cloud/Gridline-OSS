"""广东组合回放。只在 12 月历史输入中使用 11 月 30 日已有的 24 条日常样本。"""

from __future__ import annotations

import json
import os
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
LOCAL_DIR = HERE.parents[1]
sys.path[1:1] = [
    str(HERE.parent),
    str(LOCAL_DIR / "gd-portfolio-1229"),
    str(LOCAL_DIR / "gd-models-1229"),
    str(LOCAL_DIR.parent),
]
for name in (
    "OMP_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
):
    os.environ[name] = "1"

import data
import entry
import frames
import incoming
import inputs_local
import numpy as np
import verify
from data import (
    ASOF,
    DAY,
    FIRST,
    LOCAL,
    STOP,
    TRAIN_CUT,
    M,
    check,
    digest,
    hashfile,
    reader,
)
from follow_score import summary
from inputs_local import OLD, RESULT, read
from metrics import block_weights
from predict_total import METHODS, History, predict
from response import Difference
from source_round import forecast

from src.markets import history
from src.sample_processing import changes

PLAN = data.ROOT.parent / "AI-Workspace/work/月末日常样本/plan.json"
PLAN_SHA = "withheld-digest-16"
MANUAL = data.ROOT.parent / "AI-Workspace/.scratch/dec-recent-01a21770/inputs.json"
MANUAL_SHA = "withheld-digest-18"
AVAILABLE = datetime(2026, 11, 30, 14, 9, 3, tzinfo=LOCAL)
TAGS = ("joint", "train", "window", "both")
OUTPUT = HERE / "comparison.json"


def plan(bank, conn):
    assert hashfile(PLAN) == PLAN_SHA and AVAILABLE <= TRAIN_CUT
    assert hashfile(MANUAL) == MANUAL_SHA
    manual = {
        (r["day"], r["code"]): r
        for r in read(MANUAL)["edits"]
        if r["reason"] == "高功低计"
    }
    rows = read(PLAN)["rows"]
    users = {r["c"] for r in rows}
    days = ("2026-08-31", "2026-09-30", "2026-10-31")
    assert len(users) == 8 and len(rows) == 24
    assert {(r["d"], r["c"]) for r in rows} == {(d, u) for d in days for u in users}
    loc = {u: j for j, u in enumerate(bank["ids"])}
    original = bank["loads"]
    loads = original.copy()
    meta = {
        "plan": PLAN_SHA,
        "known_by": AVAILABLE.isoformat(),
        "users": len(users),
        "dates": {},
    }
    meta["manual"] = MANUAL_SHA
    meta["revised_higher"] = sum(sum(r["v"]) > sum(r["raw"]) for r in rows)
    assert (
        conn.execute(
            "select count(*) n from forecast.sample_changes where market=%s and applied_at<=%s",
            (M, ASOF),
        ).fetchone()["n"]
        == 0
    )
    for ds in days:
        d = date.fromisoformat(ds)
        src, actual, issues = data.f.similar_pairs.received_labels(
            conn, M, d, ASOF, "settlement_user", users
        )
        assert src["revision"] == 28 and not issues and set(actual) == users
        edits = [r for r in rows if r["d"] == ds]
        i = (d - FIRST).days
        for r in edits:
            u = r["c"]
            j = loc[u]
            np.testing.assert_array_equal(original[i, j], r["raw"])
            np.testing.assert_array_equal(np.asarray(actual[u], float), r["raw"])
            assert len(r["v"]) == 24 and np.isfinite(r["v"]).all() and min(r["v"]) >= 0
            if r["refs"]:
                assert r["kind"] == "近似日"
                refs = [date.fromisoformat(x) for x in r["refs"]]
                assert all(FIRST <= x <= STOP and x != d for x in refs)
                values = np.median(
                    original[[(x - FIRST).days for x in refs], j], axis=0
                )
                np.testing.assert_allclose(values, r["v"], rtol=0, atol=5.1e-8)
            else:
                assert r["kind"] == "已有修正"
                source = manual[ds, u]
                np.testing.assert_array_equal(source["hours"], r["v"])
                np.testing.assert_array_equal(source["original"], r["raw"])
            loads[i, j] = r["v"]
        meta["dates"][ds] = {k: sum(sum(r[k]) for r in edits) for k in ("raw", "v")}
    meta["estimated"] = sum(bool(r["refs"]) for r in rows)
    meta["later_reference"] = sum(any(d > r["d"] for d in r["refs"]) for r in rows)
    meta["latest_reference"] = max(d for r in rows for d in r["refs"])
    assert meta["estimated"] == 18 and meta["later_reference"] == 16
    assert np.array_equal(np.isnan(loads), np.isnan(original))
    assert (np.abs(loads - original) > 0).any(2).sum() == 24
    for d, batch, mask, *_ in incoming.sealed():
        if d == date(2026, 12, 31):
            assert users <= set(batch["ids"][~batch["lock"]])
            meta["proxy_users"] = int(mask.sum())
            meta["overlap"] = len(users & set(batch["ids"][mask]))
    assert (meta["proxy_users"], meta["overlap"]) == (106, 3)
    return rows, loads, meta


def sample_view(rows):
    # The normal sample trace lives only inside the read-only workbench call.
    def get(conn, market, revision, first, last, cutoff, codes=None, dates=None):
        assert market == M and revision >= 11 and TRAIN_CUT <= cutoff < ASOF
        assert AVAILABLE <= cutoff and last < cutoff.date()
        assert not changes(conn, market, revision, first, last, cutoff, codes, dates)
        edits = []
        for i, r in enumerate(rows):
            d = date.fromisoformat(r["d"])
            if (
                first <= d <= last
                and (codes is None or r["c"] in codes)
                and (dates is None or d in dates)
            ):
                edits.extend(
                    {
                        "day": d,
                        "user_code": r["c"],
                        "hour": h,
                        "value": Decimal(str(v)),
                        "actor": "离线复核",
                        "reason": r["kind"],
                        "id": f"{i}-{h}",
                        "applied_at": AVAILABLE,
                    }
                    for h, v in enumerate(r["v"])
                )
        return edits

    return get


def new_frame(conn, rows, fr, info):
    with patch.object(history, "changes", sample_view(rows)):
        after, payload = data.production(conn, fr.day, fr.t)
    assert {k for k in info if after[k] != info[k]} <= {"stream", "baseline_total"}
    assert payload.pop("common").all()
    payload["ids"] = np.array(payload["ids"])
    new = frames.Frame(fr.day, fr.t, fr.end, **payload)
    for k in ("ids", "met", "fc", "lock"):
        np.testing.assert_array_equal(getattr(fr, k), getattr(new, k))
    expected = fr.x.copy()
    loc = {u: j for j, u in enumerate(fr.ids)}
    touched = 0
    for r in rows:
        i = (date.fromisoformat(r["d"]) - fr.day).days + 56
        if 0 <= i < len(expected):
            j = loc[r["c"]]
            np.testing.assert_array_equal(expected[i, j], r["raw"])
            expected[i, j] = r["v"]
            touched += 1
    assert touched == 8
    np.testing.assert_array_equal(expected, new.x)
    return new


def predict_all(bank, loads, rows, conn):
    index = read(RESULT / "frozen.json")
    assert digest(**bank) == index["bank"]
    base, trained = [
        Difference(x, bank["weather"], STOP) for x in (bank["loads"], loads)
    ]
    assert base.record == index["fit"][-1]
    assert base.record["pairs"] == trained.record["pairs"]
    assert base.record["signature"] != trained.record["signature"]
    histories = {tag: History() for tag in TAGS}
    jobs = [
        r
        for r in read(OLD / "inputs.json")
        if date.fromisoformat(r["day"]) <= ASOF.date()
    ]
    result, seals, anchors, pairs = {}, {}, {}, []
    for info, rec in zip(jobs, index["records"]["dec"], strict=True):
        original = frames.local_input(info)
        ds = str(original.day)
        assert ds == rec["day"] and original.signature() == rec["inputs"]
        assert original.day == date(2026, 12, 3) + len(result) * DAY
        assert original.t == frames.issue(original.day, 11) and STOP <= original.end
        revised = new_frame(conn, rows, original, info)
        pairs.append((original, revised, rec["mask"]))
        anchors[ds] = float(revised.base.sum() - original.base.sum())
        values = []
        for tag, fr, fit in zip(
            TAGS,
            (original, original, revised, revised),
            (base, trained, base, trained),
            strict=True,
        ):
            mask, ratios, audit = predict(fr, fit, histories[tag])
            assert not (mask & fr.lock).any() and digest(m=mask) == rec["mask"]
            if tag == "joint":
                assert digest(ratios=ratios) == rec["pred"]
                assert all(rec[k] == v for k, v in audit.items())
            y = forecast(fr, mask, ratios[METHODS.index("joint")])
            np.testing.assert_array_equal(y[~mask], fr.base[~mask])
            values.append(y)
        result[ds] = original.ids, np.stack(values)
        seals[ds] = digest(
            ids=original.ids, values=result[ds][1], source=revised.signature()
        )
        print(ds, "历史修正核验通过", flush=True)
    assert len(result) == 23
    control = november_control(conn, base, pairs)
    return (
        result,
        {"fit": trained.record, "predictions": seals, "anchor_delta": anchors},
        pairs,
        control,
    )


def november_control(conn, fit, pairs):
    """Hold training and the workbench fixed. Drop only 30 November from Window.panel."""
    from predict_total import Window

    ref = date(2026, 11, 30)
    original = Window.panel

    def exclude(window, active):
        valid, y, gap, base = original(window, active)
        return valid & (window.age != (window.fr.day - ref).days), y, gap, base

    def omit(fr, signature, prior):
        with patch.object(Window, "panel", exclude):
            active, ratios, _ = predict(fr, fit, prior)
        assert digest(m=active) == signature
        return forecast(fr, active, ratios[METHODS.index("joint")])

    prior = History()
    observed = {str(fr.day): omit(fr, signature, prior) for fr, _, signature in pairs}
    # Inspect the as-issued workbench references separately from the portfolio model.
    select = data.f.similar.from_pack
    refs = []

    def capture(*args, **kwargs):
        users, meta = select(*args, **kwargs)
        assert not any(str(ref) in row["reference_dates"] for row in users)
        refs.append(len(meta["reference_window_dates"]))
        return users, meta

    snapshots = {v["day"]: v for v in read(OLD / "inputs.json")}
    for d, batch, _, ratios, totals, *_ in incoming.sealed():
        with patch.object(data.f.similar, "from_pack", capture):
            info, payload = data.production(conn, d, ASOF)
        assert info == snapshots[str(d)]
        common = payload.pop("common")
        assert common.all()
        payload["ids"] = np.asarray(payload["ids"])
        fr = frames.Frame(d, ASOF, date.fromisoformat(info["end"]), **payload)
        active, baseline, _ = predict(fr, fit, History())
        np.testing.assert_array_equal(active, batch["active"])
        np.testing.assert_array_equal(baseline[METHODS.index("joint")], ratios["joint"])
        window = Window(fr, fr.fc, fit)
        ix = window.age == (d - ref).days
        assert window.panel(active)[0][ix].all() and ix.sum() == 1
        # The two research observations used independent forecast histories.
        change = omit(fr, digest(m=active), History()).sum() - totals["joint"]
        print(
            d,
            "工作台参考日数",
            refs[-1],
            "仅在组合模型排除 11 月 30 日，变化 MWh",
            f"{change:+.6f}",
        )
    assert len(refs) == 2
    return observed


def seed_trials(bank, loads, pairs):
    """Change only the shared random seed, on both sides. Never choose a seed from the results."""
    from response import ExtraTreesRegressor

    forecasts = {}
    for seed in range(10):

        def factory(random_seed=seed, **kwargs):
            assert kwargs["random_state"] == 20261229
            return ExtraTreesRegressor(**{**kwargs, "random_state": random_seed})

        with patch("response.ExtraTreesRegressor", factory):
            fits = [
                Difference(x, bank["weather"], STOP) for x in (bank["loads"], loads)
            ]
        histories = (History(), History())
        outputs = []
        for original, revised, signature in pairs:
            values = []
            for fr, fit, prior in zip(
                (original, revised), fits, histories, strict=True
            ):
                mask, ratios, _ = predict(fr, fit, prior)
                assert digest(m=mask) == signature
                values.append(forecast(fr, mask, ratios[METHODS.index("joint")]))
            outputs.append(np.stack(values))
        forecasts[str(seed)] = outputs
        print("配对随机种子", seed, flush=True)
    return forecasts


def metrics(rows, tags=TAGS):
    result = summary(rows, methods=tags)
    a = np.stack([r["actual"] for r in rows])
    p = np.stack([r["p"] for r in rows])
    loss = abs(p - a[:, None, :]).sum(2)
    w = block_weights([r["day"] for r in rows])
    for i, name in enumerate(tags):
        v = result["models"][name]
        v["ci_pp"] = np.quantile(
            100 * (w @ (loss[:, 0] - loss[:, i])) / (w @ a.sum(1)), [0.025, 0.975]
        ).tolist()
        v["volume_share_pct"] = (
            50 * (v["hourly"] + v["daily"] - v["normalized"]) / v["hourly"]
        )
    return result


def evaluate(predictions, trials, control, *, reference_mwh=None):
    if reference_mwh is None:
        raise ValueError("历史核验需要独立提供组合电量基准")
    raw = verify.from_file()
    fixed = set.intersection(
        *(set(raw[d]) & set(ids) for d, (ids, _) in predictions.items())
    )
    assert len(fixed) == 448
    full, stable = [], []
    diagnostic = []
    secondary = {"dec23": [], "fixed18": []}
    for (ds, (ids, forecasts)), ref in zip(
        predictions.items(), read(RESULT / "daily.json"), strict=True
    ):
        assert ds == ref["day"] and set(raw[ds]) <= set(ids)
        variants = np.stack([trial[len(full)] for trial in trials.values()])
        for target, codes in ((full, raw[ds]), (stable, fixed)):
            good = np.array([u in codes for u in ids])
            actual = np.array([raw[ds][u] for u in ids[good]]).sum(0)
            p = forecasts[:, good].sum(1)
            assert actual.min() > 0 and p.min() > 0
            target.append({"day": ds, "n": int(good.sum()), "actual": actual, "p": p})
            errors = abs(variants[:, :, good].sum(2) - actual).sum(2)
            secondary["dec23" if target is full else "fixed18"].append(
                errors[:, 0] - errors[:, 1]
            )
        assert full[-1]["n"] == ref["count"]
        good = np.array([u in raw[ds] for u in ids])
        if ds < "2026-12-05":
            np.testing.assert_array_equal(control[ds], forecasts[0])
        p = np.stack((full[-1]["p"][0], control[ds][good].sum(0)))
        diagnostic.append({**full[-1], "p": p})
        for rebuilt, frozen in (
            (full[-1]["actual"], ref["actual"]),
            (full[-1]["p"][0], ref["joint"]["forecast"]),
        ):
            np.testing.assert_allclose(rebuilt, frozen, atol=1e-8, rtol=0)
    scores = {
        "dec18": metrics(full[5:]),
        "dec23": metrics(full),
        "fixed18": metrics(stable[5:]),
        "dec15": metrics(full[5:-3]),
    }
    assert scores["dec18"]["coverage"] == 8831
    assert scores["fixed18"]["coverage"] == 448 * 18
    assert abs(scores["dec18"]["den"] - reference_mwh) < 1e-4
    for key in ("dec18", "dec23", "fixed18"):
        prev = read(HERE.parent / "result/metrics.json")[key]["models"]["joint"]
        assert abs(prev["hourly"] - scores[key]["models"]["joint"]["hourly"]) < 1e-9
    secondary["dec18"] = secondary["dec23"][5:]
    secondary["fixed18"] = secondary["fixed18"][5:]
    for key, sample in secondary.items():
        rates = 100 * np.sum(sample, axis=0) / scores[key]["den"]
        scores[key]["seed_gain_pp"] = dict(zip(trials, rates.tolist(), strict=True))
    for key, rows in (("dec18", diagnostic[5:]), ("dec23", diagnostic)):
        result = metrics(rows, tags=("joint", "skip_nov30"))["models"]
        assert result["joint"] == scores[key]["models"]["joint"]
        print(key, "仅在组合模型排除 11 月 30 日", result["skip_nov30"])
    return scores


def run(work):
    with patch.object(inputs_local, "WORK", work), patch.object(frames, "CACHE", work):
        entry.audit()
        inputs_local.build()
        bank = frames.load_bank()
        with reader() as conn:
            check(conn)
            rows, loads, proof = plan(bank, conn)
            predictions, trace, pairs, control = predict_all(bank, loads, rows, conn)
            check(conn)
    trials = seed_trials(bank, loads, pairs)
    scores = evaluate(predictions, trials, control)
    return {"source": proof, "trace": trace, "scores": scores}


def main():
    if not __debug__ or Path(__file__).parent.is_symlink() or OUTPUT.is_symlink():
        raise RuntimeError("请在原研究目录中启用断言复算")
    os.umask(0o077)
    with TemporaryDirectory(dir=HERE, prefix="replay-") as scratch:
        record = run(Path(scratch))
    if OUTPUT.is_file():
        assert read(OUTPUT) == record, "复算与封存不符，保留原结果"
    else:
        with OUTPUT.open("x") as stream:
            json.dump(record, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
    print("组合逐时 WAPE（%）", *TAGS)
    for key, result in record["scores"].items():
        print(key, *(f"{v['hourly']:.5f}" for v in result["models"].values()))


if __name__ == "__main__":
    main()
