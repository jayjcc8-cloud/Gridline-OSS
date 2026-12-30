"""After scoring only. Was the change detectable on its first calendar day?"""

import itertools
from collections import defaultdict
from datetime import date

import archive
import basis
import collective
import collective_review as cr
import numpy as np
import population as pp
import temperature
import trial
from data import DAY, save
from inputs_local import read

METHODS = ("embedded", "average", "corrected")
POLICIES = (*METHODS, "either", "keep_up")


def calls(values, width):
    base, average, corrected = cr.classes(values, width)
    either = 0 if base * corrected < 0 else corrected or base
    keep_up = corrected or max(base, 0)
    return np.array([base, average, corrected, either, keep_up])


def group(day, previous_day, now, previous):
    if not now:
        return "quiet"
    if previous_day is None or day != previous_day + DAY:
        return "boundary"
    return "continuation" if previous == now else "onset"


def observation(fr, p, g, y, features, wx):
    u = features["eligible"]
    valid = g & u
    if valid.sum() < pp.MIN_COHORT:
        return None
    anchor = features["anchor"]
    b = features["embedded"][0, 0]
    baseline = pp.votes(p[u].sum(1), anchor[u]).mean()
    assert abs(b - baseline) < 1e-9
    # Only labels can be restricted by the set of observed firms.
    cast = pp.votes(y[valid].sum(1), anchor[valid])
    v = np.array([b, (b + wx[0]) / 2, (b + wx[1]) / 2])
    assert fr.t.date() + DAY == fr.day and fr.end < fr.t.date()
    return {
        "date": fr.day,
        "time": fr.t.isoformat(),
        "values": v,
        "truth": cast.mean(),
        "voters": dict(zip(fr.ids[valid], cast, strict=True)),
        "shortage": (y[g] - p[g]).sum(),
    }


def assess(rows, shared=False, width=pp.WIDTH):
    assert all(a["date"] < b["date"] for a, b in itertools.pairwise(rows))
    totals = defaultdict(list)
    onset = []
    last = None
    for cur in rows:
        day = cur["date"]
        last_day = last["date"] if last else None
        now = cur["truth"]
        prev = last["truth"] if last else 0.0
        if shared and last and last_day + DAY == day:
            ids = sorted(last["voters"].keys() & cur["voters"].keys())
            if len(ids) < pp.MIN_COHORT:
                last_day = None
            else:
                now, prev = (
                    np.mean([r["voters"][j] for j in ids]) for r in (cur, last)
                )
        truth, old = cr.classes([now, prev], width)
        state = group(day, last_day, truth, old)
        pred = calls(cur["values"], width)
        past = calls(last["values"], width) if last else np.zeros_like(pred)
        linked = last_day is not None and last_day + DAY == day
        totals[state].append((truth, pred, past, cur["shortage"], linked))
        if state == "onset" and len(rows) <= 23:
            onset.append([str(day), int(truth), *[int(q) for q in pred]])
        last = cur
    out = {}
    for name, entries in totals.items():
        t, p, old, book, linked = [np.array(x) for x in zip(*entries, strict=True)]
        info = {"n": len(t), "up": int((t > 0).sum()), "down": int((t < 0).sum())}
        for j, m in enumerate(POLICIES):
            q = p[:, j]
            hit = (q == t) & (t != 0)
            fresh = linked & (q != 0) & (q != old[:, j])
            info[m] = {
                "alerts": int(np.count_nonzero(q)),
                "hit": int(hit.sum()),
                "reverse": int((q * t < 0).sum()),
                "up_hit": int((hit & (t > 0)).sum()),
                "down_hit": int((hit & (t < 0)).sum()),
                "agrees_with_book": int((q * book > 0).sum()),
                "new_calls": int(fresh.sum()),
                "new_hit": int((fresh & hit).sum()),
                "new_reverse": int((fresh & (q * t < 0)).sum()),
                "new_false": int((fresh & (t == 0)).sum()),
            }
            assert info[m]["new_calls"] == sum(
                info[m][n] for n in ("new_hit", "new_reverse", "new_false")
            )
            if name == "onset":
                info[m]["missed_abs_gap"] = float(abs(book[~hit]).sum())
                info[m]["total_abs_gap"] = float(abs(book).sum())
        out[name] = info
    assert sum(r["n"] for r in out.values()) == len(rows)
    return {"groups": out, "onsets": onset}


def original_cards(originals, checks, raw):
    by_date = defaultdict(list)
    simple = []
    for rec, (_, info) in zip(originals, checks, strict=True):
        fr = rec["fr"]
        y = basis.actual(fr, raw)
        row = observation(
            fr, rec["p"], np.isfinite(y).all(1), y, rec["z"], info["shares"]
        )
        assert row
        simple.append(
            {
                "day": str(fr.day),
                "cutoff": row["time"],
                "truth": float(row["truth"]),
                "shares": row["values"].tolist(),
                "n": len(row["voters"]),
                "shortage": float(row["shortage"]),
            }
        )
        by_date[fr.day].append(row)
    assert len(by_date) == 8 and len(simple) == 12
    out = {"records": simple}
    for k, i in (("first", 0), ("last", -1)):
        rows = [sorted(ls, key=lambda x: x["time"])[i] for ls in by_date.values()]
        ds = [str(r["date"]) for r in rows]
        assert ds == sorted(ds)
        out[k] = {
            m: cr.hits(
                ds,
                np.array([r["truth"] for r in rows]),
                np.array([r["values"][j] for r in rows]),
            )
            for j, m in enumerate(METHODS)
        }
    return out


def review(bank, raw, originals, checks):
    assert calls([0.1, 0, 0], 0.1).tolist() == [1, 0, 0, 1, 1]
    assert calls([-0.1, 0, 0], 0.1).tolist() == [-1, 0, 0, -1, 0]
    assert calls([0.1, 0, -0.1], 0.1).tolist() == [1, 0, -1, 0, -1]
    d = date(2026, 12, 20)
    assert (
        group(d, None, 1, 0) == "boundary" and group(d, d - 2 * DAY, 1, 0) == "boundary"
    )
    assert (
        group(d, d - DAY, 1, -1) == "onset"
        and group(d, d - DAY, -1, -1) == "continuation"
    )
    assert group(d, d - DAY, 0, 1) == "quiet" and group(d, d - DAY, -1, 0) == "onset"
    scored = read(archive.OUT / "early_check.json")
    out = {"original": original_cards(originals, checks, raw)}
    for key in trial.KEYS:
        rows = []
        for fr, m, p, g, y, z in trial.join(
            bank, key, raw, "temperature", temperature.METHODS
        ):
            if key == "dec" and fr.day.day < 8:
                continue
            f = collective.issued("collective", fr, m, p)
            row = observation(fr, p, g, y, f, z["weather"])
            if row:
                rows.append(row)
        stats = assess(rows)
        for j, tag in enumerate(("primary", "hour"), 1):
            ref = scored[key]["tests"][tag]["blended"]
            parts = list(stats["groups"].values())
            assert sum(t[METHODS[j]]["hit"] for t in parts) == ref["hit"]
            assert sum(t[METHODS[j]]["alerts"] for t in parts) == ref["guesses"]
            assert sum(t[METHODS[j]]["reverse"] for t in parts) == ref["reverse"]
            assert len(rows) == ref["n"]
        out[key] = {
            "full": stats,
            "same_firms": assess(rows, True),
            "looser": assess(rows, width=0.05),
            "stricter": assess(rows, width=0.15),
        }
        g = stats["groups"]["onset"]
        print(key, g["n"], {tag: g[tag]["hit"] for tag in POLICIES}, flush=True)
    save(archive.OUT / "events.json", out)
