"""Separate accounting for a new warning threshold crossing and the actual overnight change."""

from collections import deque
from dataclasses import dataclass

import archive
import basis
import collective
import collective_review as cr
import event_review as ev
import frames
import numpy as np
import population as pp
import signals
import temperature
import trial
from data import DAY, digest, known_day_type, save
from inputs_local import read

PATTERNS = ("prior_low", "prior_high", "mixed", "short")
DIRECTIONS = ("up", "equal", "down")


@dataclass
class Earlier:
    day: object
    ids: np.ndarray
    base: np.ndarray
    p: np.ndarray


def evidence(past, fr):
    votes = []
    deviations = []
    used = []
    for old in past:
        if not 0 <= (fr.end - old.day).days < 7:
            continue
        assert old.day < fr.day
        _, left, right = np.intersect1d(
            old.ids, fr.ids, assume_unique=True, return_indices=True
        )
        idx = (old.day - fr.day).days + 56
        assert old.day <= fr.end and 0 <= idx < len(fr.x)
        y = fr.x[idx, right].sum(1)
        use = np.isfinite(y)
        eligible = old.base[left[use]]
        mask = right[use]
        assert np.isfinite(eligible).all() and (eligible >= 0.1).all()
        v = np.full(len(fr.ids), np.nan)
        v[mask] = pp.votes(eligible + (y[use] - old.p[left[use]]), eligible)
        votes.append(v)
        delta = np.full(len(fr.ids), np.nan)
        delta[mask] = (y[use] - old.p[left[use]]) / eligible
        deviations.append(delta)
        used.append(str(old.day))
    assert used == sorted(set(used))
    v = np.asarray(votes).reshape(-1, len(fr.ids))
    n = np.isfinite(v).sum(0)
    mark = np.select(
        [n < 4, (v > 0).sum(0) * 2 > n, (v < 0).sum(0) * 2 > n], [3, 0, 1], default=2
    )
    return mark, used, np.asarray(deviations).reshape(-1, len(fr.ids))


def known(past, fr):
    mark, used, _ = evidence(past, fr)
    return mark, used


def remember(past, fr, p, z):
    if not signals.is_last(fr.day) and known_day_type(fr.day, fr.t) in (
        "一",
        "工",
        "六",
        "日",
    ):
        g = z["eligible"]
        past.append(Earlier(fr.day, fr.ids[g], z["anchor"][g], p[g].sum(1)))


def readiness(bank, key):
    past = deque(maxlen=21)
    out = {}
    for fr, m, p, _ in basis.load_forecasts(key, bank):
        if signals.is_last(fr.day):
            continue
        z = collective.issued("collective", fr, m, p)
        marked, dates = known(past, fr)
        assert len(dates) <= 7 and all(d <= str(fr.end) for d in dates)
        out[fr.day] = (
            marked,
            dates,
            digest(v=marked, d=np.array(dates, dtype=str), source=fr.signature()),
        )
        remember(past, fr, p, z)
    return out


def decomposition(a, b, y, z):
    # Columns give the net share for previous/current anchors, rows previous/current observed energy.
    matrix = np.array([[pp.votes(q, r).mean() for r in (a, b)] for q in (y, z)])
    load = float(np.diff(matrix, axis=0).mean())
    anchor = float(np.diff(matrix, axis=1).mean())
    assert abs(matrix[0, 0] + load + anchor - matrix[1, 1]) < 1e-10
    return matrix, load, anchor


def transition(last, now):
    assert last["day"] + DAY == now["day"]
    ids, i, j = np.intersect1d(
        last["ids"], now["ids"], assume_unique=True, return_indices=True
    )
    if len(ids) < pp.MIN_COHORT:
        return None
    a, b = last["a"][i], now["a"][j]
    x, y = last["y"][i], now["y"][j]
    table, amount, ref = decomposition(a, b, x, y)
    old, new = cr.classes([last["truth"], now["truth"]])
    drift = float(now["truth"] - last["truth"] - ref - amount)
    joined = cr.classes(table)
    start = bool(new != 0 and new != old)
    directions = (joined[1] == new) & (joined[0] != new) & (new != 0)
    prev, cur = pp.votes(x, a) > 0, pp.votes(y, b) > 0
    return {
        "day": str(now["day"]),
        "n": len(ids),
        "kinds": [last["kind"], now["kind"]],
        "start": start,
        "sign": int(new),
        "correct": bool(new and new == now["pred"]),
        "joint_start": bool(joined[1, 1] == new and joined[0, 0] != new and new != 0),
        "fixed": directions.tolist(),
        "matrix": table.tolist(),
        "total": float(now["truth"] - last["truth"]),
        "load": amount,
        "anchor": ref,
        "membership": drift,
        "up_before": int(prev.sum()),
        "up_after": int(cur.sum()),
        "repeat": int((prev & cur).sum()),
        "delta_mwh": float(y.sum() - x.sum()),
        "base_mwh": float(b.sum() - a.sum()),
        "direct": float(pp.votes(y, x).mean()),
    }


def onset(rows):
    q = [r for r in rows if r["start"]]
    n = len(q)
    if not n:
        return {"n": 0}
    direction = np.array([r["sign"] for r in q])
    table = np.array(
        [[r[k] for k in ("total", "load", "anchor", "membership")] for r in q]
    )
    flags = np.array([r["fixed"] for r in q])
    nfixed = np.bincount(flags.sum(1), minlength=3)
    assert n == nfixed.sum() and np.allclose(table[:, 0], table[:, 1:].sum(1))
    return {
        "n": n,
        "hits": sum(r["correct"] for r in q),
        "same_panel": sum(r["joint_start"] for r in q),
        "robust": nfixed.tolist(),
        "both_hit": sum(r["correct"] and all(r["fixed"]) for r in q),
        "signed_average": (direction[:, None] * table).mean(0).tolist(),
        "more_from_load": int((direction * (table[:, 1] - table[:, 2]) > 0).sum()),
        "physical_same": int(
            (direction * np.array([r["delta_mwh"] for r in q]) > 0).sum()
        ),
        "direct_same": int((direction * np.array([r["direct"] for r in q]) > 0).sum()),
    }


def classify(s, group):
    a, delta = s["a"], s["y"] - s["p"]
    bias = pp.votes(a + delta, a)
    actual = pp.votes(s["y"], a)
    base = pp.votes(s["p"], a)
    if group == "pattern":
        masks = dict(zip(PATTERNS, [s["patterns"] == i for i in range(4)], strict=True))
    else:
        masks = {
            f"{u}_{v}": (actual == j) & (base == k)
            for u, j in zip(DIRECTIONS, (1, 0, -1), strict=True)
            for v, k in zip(DIRECTIONS, (1, 0, -1), strict=True)
        }
    out = {}
    for k, take in masks.items():
        out[k] = [
            int(take.sum()),
            int((bias[take] > 0).sum()),
            int((bias[take] < 0).sum()),
            float(delta[take].sum()),
            float(a[take].sum()),
        ]
    assert (
        sum(v[0] for v in out.values()) == len(a)
        and abs(sum(v[3] for v in out.values()) - delta.sum()) < 1e-8
    )
    return out


def merge(rows, field):
    if not rows:
        return {}
    out = {}
    for key in rows[0][field]:
        a = [sum(t) for t in zip(*(s[field][key] for s in rows), strict=True)]
        out[key] = a
    return out


def analyze(bank, raw, key, features):
    rows = []
    transitions = []
    last = None
    for fr, m, p, g, y, z in trial.join(
        bank, key, raw, "temperature", temperature.METHODS
    ):
        if key == "dec" and fr.day.day < 8:
            continue
        v = collective.issued("collective", fr, m, p)
        r = ev.observation(fr, p, g, y, v, z["weather"])
        if not r:
            continue
        valid = g & v["eligible"]
        patterns, dates, sign = features[fr.day]
        assert (
            digest(v=patterns, d=np.array(dates, dtype=str), source=fr.signature())
            == sign
        )
        t, h = cr.classes([r["truth"], r["values"][2]])
        now = {
            "day": fr.day,
            "ids": fr.ids[valid],
            "kind": known_day_type(fr.day, fr.t),
            "a": v["anchor"][valid],
            "y": y[valid].sum(1),
            "p": p[valid].sum(1),
            "patterns": patterns[valid],
            "truth": r["truth"],
            "pred": h,
        }
        s = {
            "day": str(fr.day),
            "miss": bool(t == 1 and h == 0),
            "target": int(t),
            "called": int(h),
            "through": str(fr.end),
            "past": dates,
            "pattern": classify(now, "pattern"),
            "votes": classify(now, "votes"),
        }
        if last and last["day"] + DAY == fr.day:
            line = transition(last, now)
            if line:
                transitions.append(line)
        rows.append(s)
        last = now
    up = [s for s in rows if s["miss"]]
    ref = read(archive.OUT / "missed.json")[key]
    assert len(up) == ref["miss"]
    out = {
        "receipt": digest(d=np.array([features[d][2] for d in sorted(features)])),
        "n": len(rows),
        "adjacent": len(transitions),
        "series": {},
        "groups": {},
    }
    same = [r for r in transitions if r["kinds"][0] == r["kinds"][1]]
    for name, collection in (
        ("all", transitions),
        ("same_kind", same),
        ("other_kind", [r for r in transitions if r not in same]),
    ):
        out["series"][name] = {
            direction: onset([r for r in collection if r["sign"] == k])
            for direction, k in (("up", 1), ("down", -1))
        }
    for q, block in (
        ("all", rows),
        ("missed", up),
        ("quiet", [s for s in rows if not s["called"]]),
        ("other", [s for s in rows if not s["miss"]]),
    ):
        out["groups"][q] = {
            "n": len(block),
            "pattern": merge(block, "pattern"),
            "votes": merge(block, "votes"),
        }
    assert (
        abs(
            sum(v[3] for v in out["groups"]["missed"]["pattern"].values())
            - sum(ref["group_gap"][:2])
        )
        < 1e-7
    )
    if key == "dec":
        out["cases"] = up
        out["adjacent_cases"] = [
            r for r in transitions if r["start"] or r["day"] in {s["day"] for s in up}
        ]
    return out


def run():
    with archive.workspace():
        bank = frames.load_bank()
        inputs = {k: readiness(bank, k) for k in trial.KEYS}
        raw, _ = basis.labels()
        records = {k: analyze(bank, raw, k, inputs[k]) for k in trial.KEYS}
        for k, v in records.items():
            print(k, v["series"]["all"], v["groups"]["missed"]["pattern"])
        save(archive.OUT / "origins.json", records)


if __name__ == "__main__":
    run()
