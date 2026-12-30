"""Review queues at issue time. Exposure in MWh is not an error reduction."""

import archive
import as_issued
import basis
import collective
import expiry
import explain
import frames
import numpy as np
import signals
import trial
import watchlist
from data import ASOF, DAY, check, production, reader, save
from weights_view import evidence


def ranked(mass, score, limit):
    # Ties follow the stable original roster order.
    take = np.flatnonzero(mass > 1e-8)
    return take[np.argsort(-score[take], kind="stable")[:limit]]


def totals(bank, key):
    result = []
    prior = None
    for fr, m, p, _ in basis.load_forecasts(key, bank):
        if signals.is_last(fr.day):
            prior = None
            continue
        z = collective.issued("watchlist", fr, m, p)
        r = collective.issued("recovery", fr, m, p)
        mass = abs(r["moves"][2])
        dates = np.array([fr.end - j * DAY for j in range(len(fr.x))])
        flags = np.unpackbits(z["flags"], axis=2, count=len(fr.x)).astype(bool)
        assert np.array_equal(flags[2].any(1), mass > 1e-8)
        pair = prior is not None and prior[0] + DAY == fr.day
        preview = np.full(len(m), pair)
        if pair:
            for i, j in z["actual"].T:
                preview[i] &= (str(fr.ids[i]), dates[j], str(z["kind"][j])) in prior[1]
        before = watchlist.entries(
            fr.ids, dates, z["kind"], watchlist.indexes(flags[0])
        )
        prior = fr.day, before
        if key == "dec" and fr.day.day < 8:
            continue
        record = [
            mass.sum(),
            (mass > 1e-8).sum(),
            int(pair),
            mass.sum() * pair,
            (mass > 1e-8).sum() * pair,
            mass[preview].sum(),
            (mass[preview] > 1e-8).sum(),
        ]
        for k in (3, 10):
            q = ranked(mass, mass, k)
            b = ranked(mass, fr.base.sum(1), k)
            assert len(q) == len(b) and mass[q].sum() >= mass[b].sum() - 1e-8
            record.extend([len(q), mass[q].sum(), mass[b].sum()])
        result.append(record)
    arr = np.asarray(result)
    t = arr.sum(0)
    return {
        "days": len(result),
        "absolute": float(t[0]),
        "cases": int(t[1]),
        "previous_days": int(t[2]),
        "comparable_mwh": float(t[3]),
        "comparable": int(t[4]),
        "advance_mwh": float(t[5]),
        "advance_count": int(t[6]),
        "top3": [int(t[7]), *t[8:10].tolist()],
        "top10": [int(t[10]), *t[11:13].tolist()],
    }


def examples():
    record, batch, p, _ = as_issued.verify_observation()
    proof = record["sealed"]
    with reader() as conn:
        check(conn)
        info, values = production(conn, as_issued.FUTURE, ASOF)
    fr = as_issued.as_frame(info, values)
    assert fr.signature() == proof["inputs"] and info["revision"] == proof["revision"]
    np.testing.assert_array_equal(fr.ids, batch["ids"])
    m = batch["active"]
    v = evidence(fr, m)
    names = explain.names()
    step = signals.steps(signals.daily(fr), p.sum(1), m)[0] * 0.5
    assert (
        abs(step.sum() - proof["parts"]["step"]) < 1e-8
        and (abs(step) > 1e-8).sum() == proof["parts"]["steps"]
    )
    values = []
    for tie in (0.0, expiry.TIE_MARGIN):
        changes = expiry.isolated(v, m, tie_margin=tie)[0] * 0.5
        changes[abs(step) > 1e-8] = 0
        values.append(changes)
    old, new = values
    assert (
        abs(old.sum() - proof["parts"]["clean"]) < 1e-8
        and (abs(old) > 1e-8).sum() == proof["parts"]["affected"]
    )
    order = ranked(abs(old), abs(old), 3)
    other = ranked(abs(new), abs(new), 3)
    good, normal, inner = expiry.recovery_mask(v, m, tie_margin=0.0)
    drop = expiry.recovered(good, normal, inner)
    cases = []
    for i in order:
        chosen = (v.weights[i] > 0).any(1)
        rejected = np.flatnonzero(chosen & drop[i])
        keep = np.flatnonzero(chosen & ~drop[i])
        recent = np.flatnonzero(good[i])[:3]
        assert len(rejected) and len(recent) == 3 and normal[i, recent].all()
        assert all(v.dates[j] <= fr.end for j in [*recent, *rejected, *keep])

        def pairs(ix, i=i):
            return [[str(v.dates[j]), round(float(v.values[i, j]), 5)] for j in ix]

        cases.append(
            {
                "name": names[fr.ids[i]],
                "old": pairs(rejected),
                "remaining": pairs(keep),
                "recent": pairs(recent),
                "workbench": float(v.original[i]),
                "signed": float(old[i]),
                "stable": float(new[i]),
            }
        )
    return {
        "day": str(fr.day),
        "cutoff": fr.t.isoformat(),
        "through": str(fr.end),
        "signature": as_issued.ORIGINAL_SHA,
        "same_order": bool(np.array_equal(order, other)),
        "cases": cases,
        "affected": int((abs(old) > 1e-8).sum()),
        "absolute": float(abs(old).sum()),
        "included": float(abs(old[order]).sum()),
    }


if __name__ == "__main__":
    with archive.workspace():
        bank = frames.load_bank()
        result = {key: totals(bank, key) for key in trial.KEYS}
        result["observation"] = examples()
        for k, row in result.items():
            print(k, row)
        save(archive.OUT / "priority.json", result)
