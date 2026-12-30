"""Read-only Guangdong research inputs. Settlement labels are absent from delivery batches."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
from datetime import date, datetime, time, timedelta
from pathlib import Path

import numpy as np

from src.local_db import local_connection
from src.markets import LOCAL, market_store, read_snapshot
from src.markets.day_types import known_day_type
from src.markets.history import curve_issue
from src.markets.registry import weather_directory
from src.modeling import forward_validation as f
from src.modeling import preprocessing
from src.modeling import similar_factor_weather as fw
from src.modeling.settlement_clock import received_source
from src.sample_processing import changes
from src.versions import fingerprint

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
CACHE = Path(os.environ.get("GD_STUDY_OUTPUT", HERE / "run")).resolve()
if CACHE.parent != HERE or CACHE.name in ("first", "forward"):
    raise ValueError("研究结果只能写进本研究目录")
M = "guangdong"
BOOK = "广东零售"
TRIO = ("GD_440100", "GD_441900", "GD_440300")
WEIGHTS = {c: 1 / 3 for c in TRIO}
DAY = timedelta(days=1)
FIRST = date(2025, 11, 1)
STOP = date(2026, 11, 26)
TRAIN_CUT = datetime(2026, 12, 2, 11, tzinfo=LOCAL)
ASOF = datetime(2026, 12, 29, 11, 45, 13, 625592, LOCAL)


def dates(a, b):
    return [a + i * DAY for i in range((b - a).days + 1)]


def save(file, data):
    file.parent.mkdir(exist_ok=True, parents=True)
    tmp = file.with_suffix(file.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    tmp.replace(file)


def pack(file, **data):
    file.parent.mkdir(exist_ok=True, parents=True)
    temp = file.with_suffix(".tmp")
    with temp.open("wb") as g:
        np.savez_compressed(g, **data)
    temp.replace(file)


def hashfile(file):
    with file.open("rb") as g:
        return hashlib.file_digest(g, "sha256").hexdigest()


def digest(**kwargs):
    h = hashlib.sha256()
    for k, v in sorted(kwargs.items()):
        arr = np.ascontiguousarray(v)
        if arr.dtype.hasobject:
            raise TypeError(k)
        h.update(str((k, arr.shape, arr.dtype)).encode())
        h.update(arr.tobytes())
    return h.hexdigest()


def reader():
    return read_snapshot(local_connection(), M)


def check(c):
    assert c.execute("show transaction_read_only").fetchone()["transaction_read_only"] == "on"


def wx(row):
    return np.stack(
        [row.get(k, np.full(24, np.nan)) for k in ("temperature", "humidity", "solar", "rain")], axis=-1
    ).astype(float)


def archive(c):
    """One frozen, contiguous record bank known before the first December prediction."""
    s = received_source(M, c, TRAIN_CUT)
    assert s["revision"] == 11 and str(s["date_to"]) == str(STOP) and s["unit"] == "MWh"
    assert datetime.fromisoformat(s["available_at"]) <= TRAIN_CUT
    assert not changes(c, M, 11, FIRST, STOP, TRAIN_CUT, None, None)
    days = dates(FIRST, STOP)
    # Original historical benchmark used revision 21. Not a single later change
    # is allowed to enter its common period with the revision 11 training bank.
    for table in ("settlement_day_versions", "settlement_curve_versions"):
        q = f"select count(*) n from {table} where reading_date between %s and %s and (first_revision between 12 and 21 or next_revision between 12 and 21)"
        assert c.execute(q, (FIRST, date(2026, 11, 19))).fetchone()["n"] == 0
    ids = sorted(
        r["u"]
        for r in c.execute(
            """select distinct electricity_user_code u from settlement_day_versions
        where reading_date between %s and %s and first_revision<=11 and (next_revision is null or next_revision>11)""",
            (FIRST, STOP),
        )
    )
    pos = {u: i for i, u in enumerate(ids)}
    a = np.full((len(days), len(ids), 24), np.nan)
    for start in days[::21]:
        for r in market_store(M)._user_days(c, min(STOP, start + 20 * DAY), 11, start_date=start):
            d = r["reading_date"]
            if curve_issue(r, 24):
                continue
            assert not preprocessing.export_error(M, d, r["amounts"])
            i = (d - FIRST).days
            j = pos[r["user_code"]]
            assert np.isnan(a[i, j]).all()
            a[i, j] = r["amounts"]
    assert np.isfinite(a[:, :, 0]).sum(1).min() > 0
    w = weather_directory(M)
    daily = {}
    sources = {}
    for d, src, cells in fw.batches(
        w / "weather_observations.csv.gz", set(days), TRAIN_CUT, set(TRIO), forecast=False
    ):
        if d in daily:
            continue
        rows = {k: fw.city_rows(cells, k) for k in TRIO}
        if all(rows.values()):
            assert datetime.fromisoformat(src["available_at"]) <= TRAIN_CUT
            daily[d] = wx(fw.aggregate(rows, WEIGHTS))
            sources[d.isoformat()] = src
    met = np.stack([daily[d] for d in days])
    assert np.isfinite(met).all()
    hist = w.parent / "historical-sources/三市提前两日归档预报.json.gz"
    with gzip.open(hist) as g:
        series = json.load(g)
    fc = np.full_like(met, np.nan)
    assert len(series) == 3
    fields = ("temperature_2m", "relative_humidity_2m", "shortwave_radiation", "precipitation")
    for r in series:
        assert r["utc_offset_seconds"] == 28800
        assert [r["hourly_units"][k + "_previous_day2"] for k in fields] == ["°C", "%", "W/m²", "mm"]
        assert r["hourly"]["time"] == series[0]["hourly"]["time"]
    timestamps = series[0]["hourly"]["time"]
    assert len(timestamps) % 24 == 0
    for i in range(0, len(timestamps), 24):
        d = date.fromisoformat(timestamps[i][:10])
        assert timestamps[i : i + 24] == [f"{d}T{h:02}:00" for h in range(24)]
        v = np.array([[r["hourly"][k + "_previous_day2"][i : i + 24] for k in fields] for r in series], float)
        assert np.isfinite(v).all()
        v[:, 3] = v[:, 3] > 0
        fc[(d - FIRST).days] = v.mean(0).T
    payload = {"ids": ids, "loads": a, "weather": met, "hindcast": fc}
    pack(CACHE / "bank.npz", **payload)
    summary = {
        "first": str(FIRST),
        "last": str(STOP),
        "revision": 11,
        "cutoff": str(TRAIN_CUT),
        "available": s["available_at"],
        "users": len(ids),
        "days": len(days),
        "observations": int(np.isfinite(a[:, :, 0]).sum()),
        "n_negative": int((a < 0).sum()),
        "last_weather": max(v["available_at"] for v in sources.values()),
        "source_hash": fingerprint(sources),
        "historical_archive": hashfile(hist),
        "historical_days": len(timestamps) // 24,
        "stream": digest(**payload),
    }
    save(CACHE / "bank.json", summary)
    print(
        "bank", summary["days"], summary["observations"], summary["users"], summary["stream"][:12], flush=True
    )


def day_weather(w):
    """Read only the exact cities/vintages the workbench could access."""
    folder = weather_directory(M)
    cities = fw.window_cities(w)
    assert set(TRIO) <= cities
    historical = dates(w.day - 56 * DAY, w.end)
    target = [w.day - DAY, w.day]
    sheets = []
    sources = []
    for days, forecast, name in ((historical, False, "observations"), (target, True, "forecasts")):
        selected = {d: {} for d in days}
        for d, source, cells in fw.batches(
            folder / f"weather_{name}.csv.gz", set(days), w.cutoff, cities, forecast=forecast
        ):
            for city in TRIO:
                if city in selected[d]:
                    continue
                if forecast and d not in w.issued.get(city, {}):
                    continue
                if not forecast and d not in w.observed.get(city, {}):
                    continue
                r = fw.matched_rows(w, d, source, cells, city, forecast=forecast)
                if not r:
                    continue
                a = datetime.fromisoformat(source["available_at"])
                assert a <= w.cutoff
                if forecast:
                    assert datetime.fromisoformat(source["issued_at"]) <= a
                selected[d][city] = r
                sources.append((city, source))
        sheets.append(np.stack([wx(fw.aggregate(selected[d], WEIGHTS)) for d in days]))
    assert np.isfinite(sheets[-1][-1, :, 0]).all()
    return *sheets, sources


def production(c, d, t, *, out=None):
    s, roster = f.pattern_inputs._inputs(c, M, BOOK, d, t, None)
    pack0, w = f.similar_base.operational(c, M, BOOK, d, t, max_gap_days=f.similar_convergence.LIMIT)
    row = f._curves(pack0, w.source, roster, w.history, w.valid, None)
    assert (
        s["revision"] == row["origin"]["input_revision"] and s["snapshot_id"] == row["origin"]["snapshot_id"]
    )
    assert s["revision"] >= 11 and datetime.fromisoformat(s["available_at"]) <= t and TRAIN_CUT <= t
    assert w.end <= w.received < t.date() < d and w.origin["target_kind"] == known_day_type(d, t)
    assert all(datetime.fromisoformat(r["known_at"]) <= t for r in roster["sources"])
    assert all(
        datetime.fromisoformat(p["issued_at"]) <= datetime.fromisoformat(p["available_at"]) <= t
        for batch in row["forecasts"].values()
        for p in batch
    )
    assert all(max(v, default=date.min) <= w.end for v in w.valid.values())
    assert all(max(h, default=date.min) <= w.received for h in w.history.values())
    preds = row["curves"]["workbench"]
    ids = sorted(preds)
    assert set(preds).isdisjoint(row["missing"]) and set(preds) | set(row["missing"]) == set(
        roster["members"]
    )
    baseline = np.array([preds[u] for u in ids], float)
    lock = np.array([u in row.get("zeroed", {}) or u in row["month_absent"] for u in ids])
    assert not baseline[lock].any()
    hist = dates(d - 56 * DAY, w.end)
    loads = np.full((len(hist), len(ids), 24), np.nan)
    for i, u in enumerate(ids):
        for x in w.valid.get(u, ()):
            assert x not in w.quarantine and hist[0] <= x <= hist[-1]
            loads[(x - hist[0]).days, i] = w.history[u][x]["amounts"]
    obs, fc, sources = day_weather(w)
    assert len(obs) == len(loads)
    payload = {
        "ids": ids,
        "x": loads,
        "met": obs,
        "fc": fc,
        "base": baseline,
        "lock": lock,
        "common": np.ones(len(ids), bool),
    }
    info = {
        "day": str(d),
        "kind": w.origin["target_kind"],
        "cutoff": t.isoformat(),
        "end": str(w.end),
        "revision": s["revision"],
        "roster": len(roster["members"]),
        "predicted": len(ids),
        "missing": len(row["missing"]),
        "absent": len(row["month_absent"]),
        "zero": len(row.get("zeroed", {})),
        "weighted": sum(bool(all(v["pool"])) for v in row.get("details", {}).values()),
        "quarantine": sorted(map(str, w.quarantine)),
        "source_at": s["available_at"],
        "roster_hash": fingerprint(roster["sources"]),
        "origin": fingerprint(row["origin"]),
        "weather": fingerprint(sources),
        "latest_weather": max(src["available_at"] for _, src in sources),
        "fc_missing": np.isnan(fc).sum((0, 1)).tolist(),
        "obs_missing": np.isnan(obs).sum((0, 1)).tolist(),
        "stream": digest(**payload),
        "baseline_total": float(baseline.sum()),
    }
    if out:
        pack(out / f"{d}.npz", **payload)
    return info, payload


def strict(c):
    log = []
    table = {
        (r["day"]): r
        for r in json.loads((HERE.parent / "gd-convergence-1229/roundtrip.json").read_text())
        if r["mode"] == "replay"
    }
    for d in dates(date(2026, 12, 1), date(2026, 12, 25)) + [date(2026, 12, 30), date(2026, 12, 31)]:
        t = datetime.combine(d - DAY, time(11), LOCAL) if d <= ASOF.date() else ASOF
        try:
            info, _ = production(c, d, t, out=CACHE / "inputs")
        except f.NoRosterBaseline:
            assert d.day in (1, 2) and table[str(d)]["skip"] == "NoRosterBaseline"
            continue
        if d <= ASOF.date():
            known = table[str(d)]
            for p, q in [
                ("revision", "revision"),
                ("origin", "versions"),
                ("roster", "roster"),
                ("missing", "missing"),
                ("weighted", "weighted"),
                ("roster_hash", "sources"),
                ("zero", "zero"),
                ("absent", "absent"),
                ("end", "through"),
            ]:
                assert info[p] == known[q], (d, p, info[p], known[q])
        else:
            assert info["revision"] == 28
        log.append(info)
        print(
            d,
            info["end"],
            info["revision"],
            info["predicted"],
            info["fc_missing"],
            info["obs_missing"],
            flush=True,
        )
    assert len(log) == 25
    save(CACHE / "inputs.json", log)


def main():
    import sys

    with reader() as c:
        check(c)
        if "strict" not in sys.argv:
            archive(c)
        if "bank" not in sys.argv:
            strict(c)


if __name__ == "__main__":
    main()
