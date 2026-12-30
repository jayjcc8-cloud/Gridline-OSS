"""Forecast-only diagnostic for dates with weather and load receipts but no operational roster."""

from collections import defaultdict
from datetime import date, datetime

import archive
import frames
import numpy as np
import population as pp
import signals
import thermal
from data import (
    ASOF,
    BOOK,
    DAY,
    FIRST,
    TRIO,
    WEIGHTS,
    M,
    check,
    curve_issue,
    dates,
    digest,
    f,
    fingerprint,
    fw,
    market_store,
    preprocessing,
    reader,
    received_source,
    save,
    weather_directory,
    wx,
)

FREEZE = date(2026, 9, 25)


def batches(days, t, forecast):
    name = "forecasts" if forecast else "observations"
    seen = defaultdict(dict)
    clock = []
    for d, source, cells in fw.batches(
        weather_directory(M) / f"weather_{name}.csv.gz",
        set(days),
        t,
        set(TRIO),
        forecast=forecast,
    ):
        when = datetime.fromisoformat(source["available_at"])
        assert when <= t
        if forecast:
            assert datetime.fromisoformat(source["issued_at"]) <= when
        for city in TRIO:
            if city in seen[d]:
                continue
            rows = fw.city_rows(cells, city)
            if rows:
                seen[d][city] = rows
                clock.append((city, str(d), source))
    matrix = np.stack([wx(fw.aggregate(seen[d], WEIGHTS)) for d in days])
    return matrix, clock


def available(c):
    out = {}
    skipped = {}
    for day in dates(date(2026, 11, 24), date(2026, 12, 2)):
        if signals.is_last(day):
            continue
        t = frames.issue(day, 11)
        try:
            f.pattern_inputs._inputs(c, M, BOOK, day, t, None)
        except f.NoRosterBaseline:
            pass
        else:
            raise AssertionError("名单历史已变化，请重核该日能否完整回放")
        fc, clock = batches([day - DAY, day], t, True)
        if not np.isfinite(fc).all():
            skipped[str(day)] = np.isfinite(fc).all(-1).sum(1).tolist()
            continue
        assert len(clock) == 2 * len(TRIO)
        out[day] = (t, fc, clock)
    assert list(map(str, out)) == ["2026-11-28", "2026-11-29", "2026-12-02"]
    return out, skipped


def loads_at(c, revision, end):
    store = market_store(M)
    values = {}
    for d in dates(FIRST, end)[::21]:
        for r in store._user_days(c, min(end, d + 20 * DAY), revision, start_date=d):
            if curve_issue(r, 24):
                continue
            day = r["reading_date"]
            assert FIRST <= day <= end and not preprocessing.export_error(
                M, day, r["amounts"]
            )
            v = values.get(r["user_code"])
            if v is None:
                v = np.full(((end - FIRST).days + 1, 24), np.nan)
                values[r["user_code"]] = v
            assert np.isnan(v[(day - FIRST).days]).all()
            v[(day - FIRST).days] = r["amounts"]
    ids = np.array(sorted(values))
    matrix = np.stack([values[u] for u in ids], axis=1)
    assert np.isfinite(matrix[:, :, 0]).any(1).all()
    return ids, matrix


def predict(day, t, fc, proof, source, ids, x, met, clock):
    end = source["date_to"]
    lag = (day - end).days
    assert (
        FREEZE < end < t.date() and datetime.fromisoformat(source["available_at"]) <= t
    )
    assert source["unit"] == "MWh" and x.shape[0] == len(met) == (end - FIRST).days + 1
    n = (FREEZE - FIRST).days + 1
    old = np.isfinite(x[:n, :, 0]).any(0)
    bank = {"ids": ids[old], "loads": x[:n, old], "weather": met[:n]}
    samples = []

    def collect(stop, horizon, z, y):
        assert z.day <= stop == FREEZE and z.gap == horizon == lag
        samples.append((z.day, z.design, y, thermal.exposure(z)))

    model = pp.Estimate(*pp.fit_rows(bank, FREEZE, lag, collect), FREEZE, lag)
    fit = thermal.Fit(model, samples)
    q = (day - FIRST).days - 56
    active = np.isfinite(x[-28:, :, 0]).any(0)
    fr = frames.Frame(
        day,
        t,
        end,
        ids[active],
        x[q:, active],
        met[q:],
        fc,
        None,
        np.zeros(active.sum(), bool),
    )
    z = pp.Population(fr)
    assert z.use.sum() >= pp.MIN_COHORT
    base = model.predict(z)[pp.FAMILY.index("weather"), 0]
    outputs, temperatures = fit.predict(z, base)
    mid = outputs[thermal.TESTS.index("midpoint")]
    mixed = base + (mid - base) * (1 - thermal.thermal(temperatures[0]))
    scores = np.array([base, mid, mixed])
    result = {
        "day": str(day),
        "cutoff": t.isoformat(),
        "revision": source["revision"],
        "received": source["available_at"],
        "through": str(end),
        "latest_wx": max(r["available_at"] for _, _, r in proof + clock),
        "features": digest(
            ids=fr.ids, x=fr.x, met=fr.met, fc=fr.fc, d=str(day), t=str(t), end=str(end)
        ),
        "sources": fingerprint(proof + clock),
        "training": fit.proof,
        "population": int(z.use.sum()),
        "temperatures": temperatures.tolist(),
        "signals": scores.tolist(),
        "forecast": digest(eligible=fr.ids[z.use], anchor=z.a[z.use], net=scores),
    }
    return result, fr.ids[z.use], z.a[z.use]


def score(c, rec):
    result, ids, anchor = rec
    datekey = date.fromisoformat(result["day"])
    source, y, issues = f.similar_pairs.received_labels(
        c, M, datekey, ASOF, "settlement_user", set(ids.tolist())
    )
    assert (
        source["revision"] == 28
        and (y.keys() | issues.keys()) == set(ids)
        and not issues.keys() & y.keys()
    )
    valid = np.isin(ids, list(y))
    assert valid.sum() >= pp.MIN_COHORT
    values = np.array([y[u] for u in ids[valid]], float)
    assert values.shape == (len(y), 24) and np.isfinite(values).all()
    votes = pp.votes(values.sum(1), anchor[valid])
    lower = (votes.sum() - len(issues)) / len(ids)
    upper = (votes.sum() + len(issues)) / len(ids)
    return dict(
        result,
        measured=len(y),
        truth=float(votes.mean()),
        voters=[int((votes > 0).sum()), int((votes < 0).sum())],
        bounds=[float(lower), float(upper)],
        actual=digest(ids=ids[valid], values=values),
    )


def run():
    with archive.workspace(), reader() as c:
        check(c)
        out, skipped = available(c)
        saved = {}
        issued = []
        for day, (t, fc, proof) in out.items():
            source = received_source(M, c, t)
            r = source["revision"]
            if r not in saved:
                saved[r] = loads_at(c, r, source["date_to"])
            ids, x = saved[r]
            met, clock = batches(dates(FIRST, source["date_to"]), t, False)
            assert len(clock) == len(met) * len(TRIO) and np.isfinite(met).all()
            issued.append(predict(day, t, fc, proof, source, ids, x, met, clock))
            print("issued", day, r, flush=True)
        rows = [score(c, v) for v in issued]
        for a in rows:
            print(
                a["day"],
                a["population"],
                a["measured"],
                a["temperatures"],
                a["signals"],
                a["truth"],
                a["bounds"],
            )
        save(
            archive.OUT / "outside_wx.json",
            {"issued": rows, "excluded": skipped, "label_revision": 28},
        )


if __name__ == "__main__":
    run()
