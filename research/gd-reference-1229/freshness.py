"""Test separate local cutoffs for earlier weather and later electricity. No current consumption labels."""

import csv
import gzip
from collections import deque
from datetime import datetime

import archive
import collective
import frames
import labs
import numpy as np
import population as pp
import temperature
import trial
from data import DAY, FIRST, TRIO, WEIGHTS, M, digest, fw, weather_directory
from inputs_local import read

VARIANTS = ("hour", "full", "early", "whole", "agree")
METHODS = ("joint", "primary", *VARIANTS)


def locations():
    with gzip.open(
        weather_directory(M) / "weather_locations.csv.gz", "rt", encoding="utf-8-sig"
    ) as f:
        cities = {row["location_id"] for row in csv.DictReader(f)}
    assert len(cities) == 21 and set(TRIO) <= cities
    return cities


def local_history(fr, required):
    assert not required or max(required) < fr.t.date()
    if not required:
        return {}, []
    readings = {}
    sources = []
    path = weather_directory(M) / "weather_observations.csv.gz"
    for d, s, cells in fw.batches(path, required, fr.t, locations(), forecast=False):
        if d in readings:
            continue
        rows = {k: fw.city_rows(cells, k) for k in TRIO}
        if not all(rows.values()):
            continue
        assert d in required and datetime.fromisoformat(s["available_at"]) <= fr.t
        assert s["date"] == str(d) and s["model"] == "ECMWF IFS"
        readings[d] = np.asarray(fw.aggregate(rows, WEIGHTS)["temperature"], float)
        sources.append(
            (
                str(d),
                s["available_at"],
                s["acquired_at"],
                s["model"],
                s["source_version"],
            )
        )
    return readings, sorted(sources)


def correction(errors):
    if len(errors) < 4:
        return np.zeros((3, 2, 24))
    a = np.stack(errors)
    mean = a.mean(0)
    lo, hi = np.array_split(a, 2)
    agree = lo.mean(0) * hi.mean(0) > 0
    return np.stack([0.5 * mean, mean, mean * agree]).clip(-2, 2)


def dated(fr, past, projected):
    last = fr.t.date() - DAY
    assert last == fr.day - 2 * DAY and fr.end < last
    earlier = {d: pair for d, pair in past if last - 20 * DAY <= d <= last}
    required = {s for d in earlier for s in (d - DAY, d)}
    if fr.day.month == 12:
        assert projected is None
        history, sources = local_history(fr, required)
    else:
        assert len(projected) == (last - FIRST).days + 1
        history = {s: projected[(s - FIRST).days, :, 0] for s in sorted(required)}
        sources = []
    dates = [d for d in earlier if d in history and d - DAY in history]
    assert dates == sorted(set(dates))
    if dates:
        assert min(dates) >= last - 20 * DAY and max(dates) <= last
    residuals = [
        np.stack([history[d - DAY], history[d]]) - earlier[d][:, :, 0] for d in dates
    ]
    changes = []
    for d in sorted(history):
        if d <= fr.end:
            j = (d - fr.day).days + 56
            assert 0 <= j < len(fr.met)
            changes.append(float(abs(fr.met[j, :, 0] - history[d]).max()))
    latest = max([r[1] for r in sources], key=datetime.fromisoformat, default="")
    meta = {
        "days_observed": np.asarray([str(d) for d in dates], dtype="U10"),
        "source": np.array(digest(sources=np.array(sources, dtype=str))),
        "latest_receipt": np.asarray(latest),
        "common_dates": np.asarray(len(changes)),
        "wx_revisions": np.asarray(sum(q > 1e-9 for q in changes)),
        "max_change": np.asarray(max(changes, default=0.0)),
    }
    return correction(residuals), meta


def propose(fr, m, p, models, past, projected, alt):
    prior = collective.issued("temperature", fr, m, p, alt)
    offsets, meta = dated(fr, past, projected)
    cached = prior["temperature"][[temperature.VARIANTS.index(k) for k in VARIANTS[:2]]]
    variants = {}
    for key, offset in zip(VARIANTS, np.concatenate((cached, offsets)), strict=True):
        mat = fr.fc.copy()
        mat[:, :, 0] += offset
        variants[key] = mat
    shifts, extra, _ = temperature.calculate(
        fr, m, p, None, models, alt, weather_inputs=(variants, [])
    )
    np.testing.assert_allclose(
        shifts[:4],
        prior["shifts"][[temperature.METHODS.index(k) for k in METHODS[:4]]],
        atol=1e-10,
        rtol=0,
    )
    return {**meta, **extra, "shifts": shifts}


def issue(bank):
    collective.receipts.cache_clear()
    models = pp.prepare(bank)
    assert {f"{s}-{lag}": f.record for (s, lag), f in models.items()} == read(
        archive.WORK / "collective" / "fit.json"
    )
    past = {k: deque(maxlen=30) for k in trial.KEYS}
    alt_history = None

    def policy(fr, m, p, alt):
        nonlocal alt_history
        k = collective.series(fr)
        history = past[k]
        if k == "dec" and fr.day.day == 23:
            if not alt:
                alt_history = list(history)
            else:
                history = alt_history
        assert all(d < fr.day for d, pair in history)
        # The simulated D-2 assumption is separate from the real local receipt clock.
        projected = (
            None
            if k == "dec"
            else bank["weather"][: (fr.day - 2 * DAY - FIRST).days + 1]
        )
        out = propose(fr, m, p, models, history, projected, alt)
        if not alt:
            history.append((fr.day, fr.fc))
        return out

    labs.issue(bank, "freshness", METHODS, policy)


if __name__ == "__main__":
    with archive.workspace():
        issue(frames.load_bank())
