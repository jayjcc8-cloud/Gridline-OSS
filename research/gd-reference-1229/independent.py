"""Scalar December reconciliation of the reference decisions, signatures and hourly portfolio errors."""

import gzip
import json
from collections import Counter, defaultdict
from math import fsum, isfinite
from statistics import median

import archive
import basis
import collective
import expiry
import frames
import layers
import numpy as np
import population
from data import DAY, known_day_type, save
from inputs_local import read

from src.modeling.similar_convergence import SEGMENTS, blend


def mark(x, anchor):
    if abs(x - anchor) <= max(0.05, 0.05 * anchor) + 1e-10:
        return 0
    return 1 if x > anchor else -1


def change(x, expected):
    move = n = 0
    if not all(isfinite(a) for a in x[:3]):
        return move, n
    for k in range(3, 15):
        before = [a for a in x[k : k + 28] if isfinite(a)]
        now = [a for a in x[:k] if isfinite(a)]
        if len(before) < 18 or len(now) < k * 0.8:
            continue
        lo = min(before)
        hi = max(before)
        if sum(v > hi + 1e-8 for v in now) >= len(now) * 0.9:
            move = 0.5 * max(0, median(now) - expected)
        elif sum(v < lo - 1e-8 for v in now) >= len(now) * 0.9:
            move = 0.5 * min(0, max(0, median(now)) - expected)
        else:
            continue
        n = k
    return move, n


def remove(same, record, history, orig):
    if len(same) < 4:
        return 0.0, [], None
    values = list(same.values())
    center = median(values)
    band = max(0.05, 0.20 * center, 3 * median(abs(n - center) for n in values))
    dates = list(same)
    unusual = {d for d in dates if abs(same[d] - center) > band + 1e-10}
    if not unusual or unusual.intersection(dates[:3]):
        return 0.0, [], None
    normal = [d for d in dates if d not in unusual]
    stale = {str(d) for d in unusual if normal[-1] < d < normal[0]}
    if not stale:
        return 0.0, [], None
    if "weights" in record:
        plans = record["weights"]
    else:
        plans = [dict.fromkeys(record["dates"], 1 / len(record["dates"]))] * len(
            SEGMENTS
        )
    affected = sorted(
        {k for plan in plans for k, val in plan.items() if k in stale and val > 0}
    )
    if not affected:
        return 0.0, [], None
    newer = []
    for plan in plans:
        kept = {k: v for k, v in plan.items() if k not in stale and v > 0}
        total = fsum(kept.values())
        newer.append({k: v / total for k, v in kept.items()} if total > 1e-10 else plan)
    rebuilt = blend(history, orig, newer)
    delta = fsum(map(float, rebuilt)) - fsum(orig)
    if abs(delta) <= 1e-8:
        return 0.0, [], None
    latest = [d for d in normal if d > max(unusual)]
    assert len(latest) >= 3
    return 0.5 * delta, affected, latest[-3]


def derive(fr, m, p):
    with gzip.open(archive.WORK / "refs" / f"{fr.day}.json.gz", "rt") as fp:
        records = json.load(fp)
    z = collective.issued("collective", fr, m, p)
    group = collective.issued("layers", fr, m, p)
    weather = collective.issued("temperature", fr, m, p)
    refs = collective.issued("recovery", fr, m, p)
    type_now = known_day_type(fr.day, fr.t)
    days = [fr.end - j * DAY for j in range(len(fr.x))]
    types = {d: known_day_type(d, fr.t) for d in days}
    valid = {
        d
        for d in days
        if (d + DAY).month == d.month and types[d] in ("一", "工", "六", "日")
    }
    dow = [
        d
        for d in days
        if (fr.day - d).days <= 42
        and d in valid
        and types[d] == type_now
        and d.weekday() == fr.day.weekday()
    ]
    steps = {}
    pauses = {}
    anchors = {}
    expected = {i: fsum(row) for i, row in enumerate(p)}
    for i, u in enumerate(fr.ids):
        h = {
            d: row
            for d, row in zip(days, fr.x[::-1, i], strict=True)
            if isfinite(row[0])
        }
        x = {d: fsum(v) for d, v in h.items() if d in valid}
        a = [x[d] for d in dow if d in x and x[d] >= 0][:4]
        if not fr.lock[i] and len(a) >= 3 and median(a) >= 0.1:
            anchors[i] = median(a)
        if not m[i]:
            continue
        c, run = change([x.get(d, float("nan")) for d in days], expected[i])
        if abs(c) > 1e-8:
            steps[i] = (c, run)
        v = {d: e for d, e in x.items() if types[d] == type_now and e >= 0}
        delta, picked, proof = remove(
            v, records[u], {str(d): row for d, row in h.items()}, fr.base[i]
        )
        if delta:
            pauses[i] = (delta, picked, proof)
    # Reuse the previously verified fitted weather and weekday estimates, not any measured targets.
    if fsum(q[0] for q in steps.values()) * float(z["previous"]) <= 0:
        steps = {}
    pauses = {i: item for i, item in pauses.items() if i not in steps}
    assert set(anchors) == set(np.flatnonzero(z["eligible"]))
    assert set(pauses) == set(np.flatnonzero(abs(refs["moves"][2]) > 1e-8))
    for i, t in pauses.items():
        assert abs(t[0] - refs["moves"][2, i]) < 1e-8
    for i, a in anchors.items():
        assert abs(a - z["anchor"][i]) < 1e-8
    rest = [i for i in anchors if m[i] and i not in steps and i not in pauses]
    effective = fsum(q[0] for q in steps.values())
    take = fsum(q[0] for q in pauses.values())
    b = fsum(mark(expected[i], anchors[i]) for i in rest) / len(rest)
    amount = fsum(anchors[i] for i in rest)
    parts = dict(zip(layers.PARTS, group["parts"], strict=True))
    np.testing.assert_allclose(
        [effective, take, b, amount, len(steps), len(pauses), len(rest)],
        [
            parts[k]
            for k in (
                "step",
                "clean",
                "embedded",
                "rest_size",
                "steps",
                "affected",
                "residual",
            )
        ],
        rtol=0,
        atol=1e-7,
    )
    scale = read(archive.WORK / "collective" / "fit.json")[
        f"2026-11-26-{(fr.day - fr.end).days}"
    ]["scale"]
    pred = fsum(expected[i] for i in expected if m[i])
    base = fsum(fsum(fr.base[i]) for i in expected if m[i])
    factors = [1.0]
    for wx in weather["weather"][:2]:
        trial = pred + effective + take + 0.25 * scale * (wx - b) * amount
        factors.append(min(1.06 * base, max(0.94 * base, trial)) / pred)
    np.testing.assert_allclose(factors, weather["levels"][:3], rtol=0, atol=1e-10)
    assert abs(factors[1] - group["levels"][layers.METHODS.index("primary")]) < 1e-10
    return steps, pauses, anchors, expected, factors, weather["weather"][1]


def calculate(fr, m, p, forecast, raw):
    _, _, anchors, expected, factors, wx = forecast
    actual = raw[str(fr.day)]
    ids = [i for i, u in enumerate(fr.ids) if u in actual]
    assert all(
        len(actual[fr.ids[i]]) == 24 and all(map(isfinite, actual[fr.ids[i]]))
        for i in ids
    )
    active = [i for i in ids if i in anchors]
    real = fsum(mark(fsum(actual[fr.ids[i]]), anchors[i]) for i in active) / len(active)
    embedded = fsum(mark(expected[i], anchors[i]) for i in anchors) / len(anchors)
    target = (wx + embedded) / 2
    amount = [fsum(actual[fr.ids[i]][j] for i in ids) for j in range(24)]
    scores = []
    for scale in factors:
        residual = [
            amount[j] - fsum(p[i, j] * (scale if m[i] else 1.0) for i in ids)
            for j in range(24)
        ]
        scores.append(
            [fsum(abs(t) for t in residual), abs(fsum(residual)), fsum(residual)]
        )
    return {
        "day": str(fr.day),
        "change": real,
        "blended": float(target),
        "covered": len(ids),
        "voters": len(active),
        "actual": fsum(amount),
        "scores": scores,
    }


def check_future():
    from data import FIRST

    bank = frames.load_bank()
    cases = []
    for lag in (4, 5):
        specs = frames.sim_specs(lag)
        for s in (specs[5], specs[len(specs) // 2], specs[-1]):
            fr, com = frames.simulate(bank, s)
            end = (fr.end - FIRST).days + 1
            poison = {
                **bank,
                "loads": bank["loads"].copy(),
                "weather": bank["weather"].copy(),
            }
            poison["loads"][end:] = 9999.0
            poison["weather"][end:] = -9999.0
            replay, shared = frames.simulate(poison, s)
            assert replay.signature() == fr.signature() and np.array_equal(shared, com)
            key = f"sim{lag}"
            card = frames.load_npz(archive.WORK / key / f"{fr.day}.npz")
            p = card["base"]
            m = card["mask"]
            # Reference extraction and the full design matrix must use the visible frame only.
            ref = expiry.propose(replay, m, p)
            z = frames.load_npz(archive.WORK / "expiry" / key / f"{fr.day}.npz")
            for field in ("moves", "lost", "streak", "count", "direction"):
                np.testing.assert_array_equal(ref[field], z[field])
            before = frames.load_npz(
                archive.WORK / "collective" / key / f"{fr.day}.npz"
            )
            pop = population.Population(replay)
            np.testing.assert_array_equal(pop.design, before["design"])
            np.testing.assert_array_equal(pop.a, before["anchor"])
            assert frames.freeze_for(fr.day) <= fr.end
            cases.append([key, str(fr.day), str(fr.end)])
    return cases


def run():
    with archive.workspace():
        cutoffs = check_future()
        db = list(basis.december())
        forecasts = [derive(fr, m, p) for fr, m, p, *_ in db]
        raw, _ = basis.labels()
        days = []
        touched = Counter()
        latest = {}
        timing = defaultdict(list)
        for (fr, m, p, *_), forecast in zip(db, forecasts, strict=True):
            steps, pauses, *_ = forecast
            for i, (delta, count) in steps.items():
                key = (fr.ids[i], delta > 0)
                prev = latest.get(key)
                latest[key] = fr.day
                since = fr.end - (count - 1) * DAY
                if fr.day - db[0][0].day >= 7 * DAY and (
                    prev is None or fr.day - prev > 7 * DAY
                ):
                    timing["first_step_to_issue"].append((fr.t.date() - since).days)
                if fr.day.day >= 8:
                    timing["step_to_issue"].append((fr.t.date() - since).days)
            if fr.day.day < 8:
                continue
            for i, (_, removed, third) in pauses.items():
                assert third <= fr.end
                for day in removed:
                    key = (fr.ids[i], day)
                    touched[key] += 1
                    if touched[key] == 1:
                        timing["third_to_first_issue"].append(
                            (fr.t.date() - third).days
                        )
                        timing["third_to_last_data"].append((fr.end - third).days)
            days.append(calculate(fr, m, p, forecast, raw))
        assert len(days) == 18
        reference = read(archive.OUT / "early_check.json")["dec"]
        for t, r in zip(days, reference["days"], strict=True):
            assert t["day"] == r["day"] and abs(t["change"] - r["actual"]) < 1e-10
            assert abs(t["blended"] - (r["baseline"] + r["predicted"][1]) / 2) < 1e-10
        den = fsum(t["actual"] for t in days)
        checks = {}
        scored = read(archive.OUT / "temperature.json")["scores"]["dec18"]
        for j, k in enumerate(("joint", "primary", "hour")):
            h, d, gap = [fsum(t["scores"][j][i] for t in days) for i in range(3)]
            ref = scored["models"][k]
            np.testing.assert_allclose(
                [100 * h / den, 100 * d / den, -gap],
                [ref["hourly"], ref["daily"], ref["net"]],
                atol=1e-7,
                rtol=0,
            )
            checks[k] = {
                "hourly": 100 * h / den,
                "daily": 100 * d / den,
                "net_short": gap,
            }
        prior = read(archive.OUT / "diagnostics.json")["dec"]["timing"]
        assert (
            sum(touched.values()) == prior["references"]
            and len(touched) == prior["distinct"]
        )
        timings = {
            k: {
                "n": len(v),
                "median": median(v),
                "q10_q90": np.quantile(v, [0.1, 0.9]).tolist(),
            }
            for k, v in timing.items()
        }
        info = {
            "cutoff_perturbations": cutoffs,
            "cases": sum(t["covered"] for t in days),
            "voters": sum(t["voters"] for t in days),
            "used": sum(touched.values()),
            "distinct": len(touched),
            "repeated": sum(n > 1 for n in touched.values()),
            "maximum": max(touched.values()),
            "timing": timings,
            "ratings": checks,
        }
        print(info, flush=True)
        save(archive.OUT / "reconciliation.json", info)


if __name__ == "__main__":
    run()
