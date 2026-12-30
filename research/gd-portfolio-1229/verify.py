"""Check all December pairs against the retained export, not the scoring query."""

from collections import defaultdict
from datetime import date, datetime
from math import fsum

import numpy as np
from data import ASOF, DAY, ROOT, digest, hashfile, save
from evaluation import sealed
from frames import load_npz
from inputs_local import OLD, RESULT, WORK, read
from metrics import MAIN, cube
from observation import FILE
from openpyxl import load_workbook
from predict_total import METHODS
from volatile import PROTOCOL, SELECTIONS, TRIALS

ORIGINAL = "withheld-digest-09"
OBSERVATIONS = "withheld-digest-11"


def from_file():
    p = ROOT / "private-data/guangdong/settlements/files/example.xlsx"
    assert hashfile(p) == ORIGINAL
    out = defaultdict(dict)
    book = load_workbook(p, read_only=True, data_only=True)
    try:
        (ws,) = book.worksheets
        ws.reset_dimensions()
        it = ws.values
        h = next(it)
        assert h[1] == "电力用户编码" and h[3] == "日期" and h[4:] == tuple(f"{j:02d}:00" for j in range(24))
        for r in it:
            d = str(datetime.strptime(str(r[3]), "%Y%m%d").date())
            u = str(r[1]).strip()
            assert u not in out[d] and u and len(r) == 28 and all(x is not None for x in r[4:])
            out[d][u] = [float(x) for x in r[4:]]
    finally:
        book.close()
    assert len(out) == 25 and sum(map(len, out.values())) == 12303
    return out


def stress(actual, p, q):
    # Lower and upper limits of the advantage, conditional on the missing aggregate.
    # For x >= 0, |p-a-x| - |q-a-x| is monotone between the endpoints at 0 and infinity.
    zero = abs(p - actual) - abs(q - actual)
    right = q - p
    low = np.minimum(zero, right)
    high = np.maximum(zero, right)
    inf = abs(right)
    return np.array([-inf.sum(), inf.sum(), low.sum(), high.sum()])


def raw_check():
    index = sealed()
    originals = from_file()
    stats = read(RESULT / "metrics.json")
    records = read(RESULT / "daily.json")
    frozen = read(RESULT / "volatility.json")
    assert frozen["protocol"] == PROTOCOL and hashfile(FILE) == OBSERVATIONS
    score = cube("dec")
    fixed = cube("fixed")
    common = set.intersection(*(set(originals[d]) for d in score["days"]))
    assert len(common) == 448
    info = {r["day"]: r for r in read(OLD / "inputs.json")}
    daily = []
    bounds = {"ensemble": [], "joint": []}
    observed, miss_zero, miss_nonzero, guarded = 0, 0, 0, 0
    raw_err = np.zeros((23, len(METHODS)))
    expected = np.zeros((23, 2, 3))
    store = []
    for j, r in enumerate(index["records"]["dec"]):
        ds = r["day"]
        t = datetime.fromisoformat(r["cutoff"])
        d = date.fromisoformat(ds)
        assert t.hour == 11 and t.date() + DAY == d and d < ASOF.date()
        assert (
            datetime.fromisoformat(info[ds]["source_at"]) <= t
            and datetime.fromisoformat(info[ds]["latest_weather"]) <= t
        )
        assert r["train"] <= r["through"] and all(x <= r["through"] for x in r["errors"] + r["weather"])
        a = load_npz(WORK / "inputs" / f"{ds}.npz")
        src = load_npz(WORK / "dec" / f"{ds}.npz")
        ids = a["ids"]
        p = a["base"]
        assert digest(**a) == info[ds]["stream"]
        assert len(ids) == (520 if j >= 5 else 499)
        rate = src["ratios"]
        m = src["mask"]
        assert not np.any(m & a["lock"]) and np.all(p[m] >= 0)
        k = {u: i for i, u in enumerate(ids)}
        assert set(originals[ds]) <= k.keys()
        ix = np.array([k[u] for u in originals[ds]])
        fix = np.array([k[u] for u in sorted(common)])
        omitted = np.array([i for i, u in enumerate(ids) if u not in originals[ds]])
        y = np.array([originals[ds][u] for u in originals[ds]])
        actual = np.array([fsum(v[h] for v in originals[ds].values()) for h in range(24)])
        np.testing.assert_allclose(actual, score["actual"][j], rtol=0, atol=1e-8)
        np.testing.assert_allclose(
            np.array([originals[ds][u] for u in sorted(common)]).sum(0), fixed["actual"][j], rtol=0, atol=1e-8
        )
        assert records[j]["day"] == ds and records[j]["count"] == len(ix)
        for col, name in enumerate(METHODS):
            mat = np.where(m[:, None], p * rate[col], p)
            np.testing.assert_array_equal(mat[~m], p[~m])
            forecast = mat[ix].sum(0)
            np.testing.assert_allclose(forecast, score["pred"][j, col], rtol=0, atol=1e-8)
            np.testing.assert_allclose(mat[fix].sum(0), fixed["pred"][j, col], rtol=0, atol=1e-8)
            raw_err[j, col] = fsum(abs(v) for v in (forecast - actual))
            if name in MAIN:
                assert abs(raw_err[j, col] - records[j][name]["absolute"]) < 1e-7
                if name == "shape":
                    assert abs(mat.sum() - p.sum()) < 1e-8
            if j >= 5 and name in bounds:
                bounds[name].append(stress(actual, p.sum(0), mat.sum(0)))
        if j >= 5:
            observed += len(ix)
            zeros = (abs(p[omitted]).sum(1) == 0).sum()
            miss_zero += int(zeros)
            miss_nonzero += int(len(omitted) - zeros)
            guarded += int((~m).sum())
            daily.append(
                {
                    "day": ds,
                    "observed": len(ix),
                    "missing_zero_forecast": int(zeros),
                    "missing_other": len(omitted) - int(zeros),
                    "missing_prediction_mwh": float(p[omitted].sum()),
                    "full_forecast_mwh": float(p.sum()),
                    "observed_abs_actual": float(abs(actual).sum()),
                    "observed_negative": int((y < 0).sum()),
                    "observed_zero": int((abs(y).sum(1) == 0).sum()),
                }
            )
        v = frozen["rows"]["dec"][j]
        for sel in range(2):
            for method in range(3):
                multiplier = v["factors"][sel][method]
                predicted = np.where(m[:, None], p * multiplier, p)[ix].sum(0)
                expected[j, sel, method] = abs(predicted - actual).sum()
        store.append(actual.sum())
    signal = read(RESULT / "signal.json")
    for n in (18, 23):
        for c, key in enumerate(METHODS):
            assert (
                abs(
                    100 * fsum(raw_err[-n:, c]) / fsum(store[-n:]) - stats[f"dec{n}"]["models"][key]["hourly"]
                )
                < 1e-9
            )
        for a, selection in enumerate(SELECTIONS):
            for b, arm in enumerate(TRIALS):
                assert (
                    abs(
                        100 * fsum(expected[-n:, a, b]) / fsum(store[-n:])
                        - signal[f"dec{n}"][selection + "_" + arm]["hourly"]
                    )
                    < 1e-9
                )
    return {
        "original_sha256": ORIGINAL,
        "observation_sha256": OBSERVATIONS,
        "raw_user_days": sum(map(len, originals.values())),
        "paired_days": 23,
        "tested_primary_models": len(METHODS),
        "tested_signal_models": 6,
        "main_user_days": observed,
        "uncovered_zero_forecast": miss_zero,
        "uncovered_nonzero_forecast": miss_nonzero,
        "daily": daily,
        "protected": guarded,
        "full_error_gain_bounds": {k: np.sum(v, axis=0).tolist() for k, v in bounds.items()},
    }


def check_simulations():
    index = sealed()
    out = {}
    for k in ("sim4", "sim5"):
        z = cube(k)
        ref = ROOT / ".local/similar-convergence" / ("guangdong" + k[-1] + ".jsonl")
        import json

        items = {r["day"]: r for r in map(json.loads, ref.read_text().splitlines())}
        assert len(items) == 185
        for i, r in enumerate(index["records"][k]):
            d = r["day"]
            assert d == z["days"][i] and r["through"] == items[d]["end"]
            assert r["train"] <= r["through"] < d
            assert all(t <= r["through"] for t in r["errors"] + r["weather"])
            np.testing.assert_allclose(z["actual"][i], items[d]["actual"], rtol=0, atol=1e-8)
            np.testing.assert_allclose(
                z["pred"][i, 0] - z["actual"][i], items[d]["stats"]["pool"]["errors"], rtol=0, atol=1e-8
            )
        out[k] = {"dates": len(items), "selections": hashfile(ref)}
    return out


def run():
    audit = raw_check()
    audit["historical"] = check_simulations()
    save(RESULT / "audit.json", audit)
    print(
        "verified",
        audit["main_user_days"],
        audit["uncovered_zero_forecast"],
        audit["uncovered_nonzero_forecast"],
        audit["full_error_gain_bounds"],
    )


if __name__ == "__main__":
    run()
