"""Replay actual early and late archives. A pair is never counted as two independent outcomes."""

from collections import defaultdict
from contextlib import contextmanager
from datetime import date, datetime
from itertools import pairwise, product
from unittest.mock import patch

import agreement
import archive
import as_issued
import basis
import collective
import collective_review as cr
import cool
import data
import frames
import numpy as np
import population as pp
import relative
import thermal
from data import DAY, STOP, check, digest, reader, save
from inputs_local import read

TAGS = agreement.POLICIES[:5]
FOCUS = (date(2026, 12, 22), date(2026, 12, 25))


@contextmanager
def forecast_times():
    """Keep the exact two weather dates and cities already matched by data.day_weather."""
    original = data.day_weather
    times = {}

    def trace(window):
        met, fc, sources = original(window)
        if window.day in FOCUS:
            receipts = []
            for target in (window.day - DAY, window.day):
                records = [window.issued[city][target] for city in data.TRIO]
                clocks = []
                for record in records:
                    issue = datetime.fromisoformat(record["issued_at"])
                    received = datetime.fromisoformat(record["available_at"])
                    assert issue <= received <= window.cutoff
                    clocks.append(
                        [
                            issue.astimezone(data.LOCAL).isoformat(),
                            received.astimezone(data.LOCAL).isoformat(),
                        ]
                    )
                receipts.append(
                    {
                        "day": str(target),
                        "clocks": [list(q) for q in sorted(set(map(tuple, clocks)))],
                    }
                )
            key = (window.day, window.cutoff)
            item = {"forecast": digest(fc=fc), "vintages": receipts}
            assert times.setdefault(key, item) == item
        return met, fc, sources

    with patch.object(data, "day_weather", trace):
        yield times


def contribution(before, after, models, clocks):
    fr, x, initial, revision = before
    later, adj, final, rev11 = after
    assert fr.day == later.day and fr.t < later.t and later.t.hour == 11
    old = models[STOP, (fr.day - fr.end).days]
    model = models[STOP, (later.day - later.end).days]
    assert old.stop == model.stop <= fr.end <= later.end
    u = relative.design(fr.day, fr.t, x)
    v = relative.design(later.day, later.t, adj)
    assert u.shape == v.shape == (35,)
    np.testing.assert_array_equal(u[:23], v[:23])
    intercept, coef = model.coeff[1]
    counter = intercept + model.scale(u) @ coef
    assert abs(counter) < 1 and abs(final) < 1 and abs(initial) < 1
    assert abs(old.predict(fr.day, fr.t, x)[1] - initial) < 1e-12
    assert abs(model.predict(later.day, later.t, adj)[1] - final) < 1e-12
    delta = (model.scale(v) - model.scale(u)) * coef
    # response.weather: first six features describe temperature, then humidity,
    # hot-degree humidity interaction, two solar and two rain-frequency fields.
    changes = {
        "training_lag": float(counter - initial),
        "calendar": float(delta[:23].sum()),
        "temperature": float(delta[23:29].sum()),
        "humidity": float(delta[29]),
        "temperature_humidity": float(delta[30]),
        "solar": float(delta[31:33].sum()),
        "rain_hours": float(delta[33:].sum()),
    }
    assert abs(sum(changes.values()) - (final - initial)) < 1e-12
    if old is model:
        assert abs(changes["training_lag"]) < 1e-12
    sources = []
    for item, value, rev in ((fr, initial, revision), (later, final, rev11)):
        meta = clocks[item.day, item.t]
        assert meta["forecast"] == digest(fc=item.fc)
        sources.append(
            {
                "cutoff": item.t.isoformat(),
                "through": str(item.end),
                "revision": rev,
                "signal": float(value),
                "weather": meta["vintages"],
            }
        )
    offset = float(np.max(abs((x - fr.fc) - (adj - later.fc))))
    return {
        "day": str(fr.day),
        "versions": sources,
        "effects": changes,
        "calibration_max_diff": offset,
    }


def replay_at_eleven(conn, models):
    result = {}
    for fr, m, p, *_ in basis.december():
        if fr.day not in FOCUS:
            continue
        info, z = data.production(conn, fr.day, fr.t)
        np.testing.assert_array_equal(z["fc"], fr.fc)
        np.testing.assert_array_equal(z["met"], fr.met)
        actual = collective.issued("relative", fr, m, p)
        assert actual["available"]
        temp = collective.issued("temperature", fr, m, p)
        adj = fr.fc.copy()
        adj[:, :, 0] += temp["temperature"][0]
        model = models[STOP, (fr.day - fr.end).days]
        q = float(actual["pred"][relative.TESTS.index("weather")])
        assert abs(model.predict(fr.day, fr.t, adj)[1] - q) < 1e-12
        result[fr.day] = (fr, adj, q, info["revision"])
    assert set(result) == set(FOCUS)
    return result


def issue(bank, conn, models):
    fits = thermal.train(bank, replay=True)
    with forecast_times() as clocks:
        records, weather, earlier, common = cool.original_inputs(conn, bank, fits)
        later = replay_at_eleven(conn, models)
    impacts = []
    stamps = read(archive.WORK / "cool/vintages.json")
    days = defaultdict(list)
    for j, (r, expected, doc) in enumerate(zip(records, weather, stamps, strict=True)):
        fr = r["fr"]
        z = frames.load_npz(archive.WORK / f"cool/vintage_{j}.npz")
        assert digest(**z) == doc["digest"] and doc["proof"] == r["proof"]["batch"]
        np.testing.assert_array_equal(z["p"], r["p"])
        np.testing.assert_array_equal(z["eligible"], r["z"]["eligible"])
        _, proof, adj = as_issued.past_forecasts(
            r, earlier, common, return_adjustment=True
        )
        assert proof == expected and proof["last"] <= str(fr.end)
        model = models[STOP, (fr.day - fr.end).days]
        assert model.stop <= fr.end < fr.t.date() and fr.t.date() + DAY == fr.day
        cal, wx = model.predict(fr.day, fr.t, adj)
        if fr.day in FOCUS:
            impacts.append(
                contribution(
                    (fr, adj, wx, r["proof"]["revision"]), later[fr.day], models, clocks
                )
            )
        weekly = (z["embedded"][0, 0] + proof["shares"][1]) / 2
        days[fr.day].append((fr, z, cal, wx, weekly, doc["proof"]))
    assert len(days) == 8
    issued = []
    for a, b in pairwise(sorted(days)):
        assert a + DAY == b
        prev = sorted(days[a], key=lambda v: v[0].t)
        now = sorted(days[b], key=lambda v: v[0].t)
        for (i, (fl, left, *cl)), (j, (fr, right, cal, wx, week, stamp)) in product(
            enumerate(prev), enumerate(now)
        ):
            assert fl.t < fr.t and fl.day > fr.end
            ids, u, v = np.intersect1d(
                fl.ids, fr.ids, assume_unique=True, return_indices=True
            )
            eligible = left["eligible"][u] & right["eligible"][v]
            ids, u, v = ids[eligible], u[eligible], v[eligible]
            assert len(ids) >= pp.MIN_COHORT
            prior = pp.votes(right["p"][v].sum(1), left["p"][u].sum(1)).mean()
            mixed = (prior + wx) * 0.5
            flags = agreement.directions(prior, cal, wx, mixed)[: len(TAGS)]
            values = np.array([prior, wx, mixed, week])
            row = {
                "date": str(b),
                "earlier": fl.t.isoformat(),
                "cutoff": fr.t.isoformat(),
                "through": str(fr.end),
                "first": i == j == 0,
                "last": i == len(prev) - 1 and j == len(now) - 1,
                "n_prior": len(ids),
                "pred": values.tolist(),
                "calls": flags.tolist(),
                "seal": digest(
                    ids=ids, batches=np.array([cl[-1], stamp]), values=values
                ),
            }
            issued.append((row, ids))
    assert len(impacts) == 3
    return issued, impacts


def assess(issued, raw):
    rows = []
    for r, ids in issued:
        today = date.fromisoformat(r["date"])
        totals = np.array(
            [
                [sum(raw[str(d)][i]) if i in raw[str(d)] else np.nan for i in ids]
                for d in (today - DAY, today)
            ]
        )
        g = np.isfinite(totals).all(0)
        assert g.sum() >= pp.MIN_COHORT
        a, b = totals[:, g]
        votes = pp.votes(b, a)
        truth = float(votes.mean())
        d = int((~g).sum())
        bounds = (votes.sum() + np.array([-d, d])) / len(g)
        rows.append(
            {
                **r,
                "measured": int(g.sum()),
                "truth": truth,
                "net_mwh": float((b - a).sum()),
                "bounds": bounds.tolist(),
                "known": bool(len(set(cr.classes(bounds))) == 1),
            }
        )
    return rows


def stats(rows):
    truth = cr.classes([r["truth"] for r in rows])
    flags = np.array([r["calls"] for r in rows])
    assert len(rows) == len({r["date"] for r in rows}) == 7
    result = {}
    for tag, q in zip(TAGS, flags.T, strict=True):
        result[tag] = {
            "alerts": int((q != 0).sum()),
            "hit": int(((q == truth) & (q != 0)).sum()),
            "false": int(((q != 0) & (truth == 0)).sum()),
            "reverse": int((q * truth < 0).sum()),
            "miss": int(((truth != 0) & (q == 0)).sum()),
        }
    return {"n": len(rows), "actual": int((truth != 0).sum()), "tests": result}


def run():
    with archive.workspace(), reader() as conn:
        check(conn)
        bank = frames.load_bank()
        models = relative.train(bank, replay=True)
        issued, impacts = issue(bank, conn, models)
        proof = digest(keys=np.asarray([r["seal"] for r, _ in issued]))
        raw, _ = basis.labels()
        rows = assess(issued, raw)
        baseline = read(archive.OUT / "agreement.json")["dec"]["days"][-7:]
        timed = {t: stats([r for r in rows if r[t]]) for t in ("first", "last")}
        cases = []
        for day in baseline:
            block = [r for r in rows if r["date"] == day["date"]]
            calls = np.array([s["calls"] for s in block])
            signals = np.array([s["pred"] for s in block])
            truth = cr.classes([s["truth"] for s in block])
            bounds = np.array([r["bounds"] for r in block])
            cases.append(
                {
                    "date": day["date"],
                    "pairs": len(block),
                    "stable": bool((truth == day["truth"]).all()),
                    "early_late": (calls.min(0) != calls.max(0)).tolist(),
                    "any_difference": (calls != np.array(day["calls"][: len(TAGS)]))
                    .any(0)
                    .tolist(),
                    "signed_reverse": ((calls.min(0) * calls.max(0)) < 0).tolist(),
                    "low": signals.min(0).tolist(),
                    "high": signals.max(0).tolist(),
                    "truth_low": float(bounds.min()),
                    "truth_high": float(bounds.max()),
                }
            )
        out = {
            "issued": proof,
            "order": TAGS,
            **timed,
            "days": cases,
            "rows": rows,
            "clock_effect": impacts,
        }
        save(archive.OUT / "direct_vintages.json", out)
        print(timed)
        for r in cases:
            print(r["date"], r["pairs"], r["early_late"], r["any_difference"])


if __name__ == "__main__":
    run()
