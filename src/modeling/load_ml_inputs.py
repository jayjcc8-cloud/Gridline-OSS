"""Reconstruct the archived scenario cohort without reranking any reference day."""

import json
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path

from ..local_db import local_connection
from ..markets import LOCAL, market_store, read_snapshot
from ..markets.day_types import known_day_type
from ..markets.history import curve_issue
from ..versions import fingerprint
from . import preprocessing, similar_days
from .load_patterns import DAY, KINDS, group

ROOT = Path(".local")
OUT = ROOT / "load-ml"
REVISIONS = {"guangdong": 21, "hainan": 147}


def available(history, end, limit=42):
    """Keep the latest dated samples visible at the inclusive settlement cutoff."""
    return [row for row in history if row[0] <= end][-limit:]


def segments(values):
    return values.reshape(*values.shape[:-1], 4, 6).sum(-1)


def archive(path):
    with path.open(encoding="utf-8") as f:
        return list(map(json.loads, f))


def profiles(users, hist, valid, pool, end, label):
    # Validate the entire as-of window before reading any values or loading NumPy.
    pool = set(pool)
    dates = {u: sorted(valid[u], reverse=True) for u in users}
    if not dates or any(not days or days[0] > end or pool.isdisjoint(days) for days in dates.values()):
        raise ValueError("缺少同型历史或历史越界")

    import numpy as np

    seq = []
    for u in users:
        days = dates[u]
        same = [t for t in days if t in pool]
        seq.append(
            [hist[u][t]["x"] for t in (days[:7] + [days[-1]] * 7)[:7]]
            + [np.mean([hist[u][t]["x"] for t in same[:4]], axis=0)]
        )
    a = np.array(seq)
    scale = np.maximum(np.abs(a[:, :7]).mean((1, 2)), 0.001)
    kind = np.eye(len(KINDS))[KINDS.index(group(label))]
    profile = np.column_stack(
        [
            np.log1p(scale),
            a[:, :7].mean(2).std(1) / scale,
            [len(valid[u]) / 56 for u in users],
            [(end - max(valid[u])).days / 7 for u in users],
            np.tile(kind, (len(users), 1)),
        ]
    )
    return a, scale, profile


def frame(m, records, v, frozen):
    import numpy as np

    d = date.fromisoformat(v["day"])
    end = date.fromisoformat(v["end"])
    cut = datetime.fromisoformat(frozen["cut"])
    if (
        end != d - (1 + v["lag"]) * DAY
        or cut.astimezone(LOCAL).date() != d - DAY
        or cut.astimezone(LOCAL).time().isoformat() != "21:00:00"
        or frozen["day"] != v["day"]
        or frozen["lag"] != v["lag"]
        or frozen["market"] != m
        or v["revision"] != REVISIONS[m]
        or known_day_type(d, cut) != v["kind"]
        or frozen["end"] != v["end"]
        or frozen["refs"] != v["dates"]["similar"]
    ):
        raise ValueError("截止、版本或参考日不符")
    hist = defaultdict(dict)
    members = set()
    pool = []
    for i in range(56, v["lag"], -1):
        t = d - i * DAY
        if known_day_type(t, cut) == v["kind"]:
            pool.append(t)
        for u, row in records[t].items():
            hist[u][t] = row
            if t > end - 28 * DAY:
                members.add(u)
    valid = {u: set(hist[u]) for u in sorted(members)}
    choices = {
        k: list(map(date.fromisoformat, dates)) for k, dates in v["dates"].items()
    }
    if any(not set(p) <= set(pool) for p in choices.values()):
        raise ValueError("参考日越界")
    base = similar_days.predict(hist, valid, {}, choices["similar"], pool[::-1])[
        "predictions"
    ]
    users = sorted(base)
    common = {
        u
        for u in users
        if len(valid[u].intersection(pool)) >= max(map(len, choices.values()))
    }
    if (
        len(users) != v["covered"]
        or len(common) != v["common"]
        or len(members) != v["members"]
    ):
        raise ValueError(v["day"])
    b = np.array([base[u] for u in users], float)
    a, scale, profile = profiles(users, hist, valid, pool, end, v["kind"])
    temp = frozen["temperature"]["slow_weather"]
    if any(date.fromisoformat(t) > end for t in temp["dates"]):
        raise ValueError("气温校正窗口越界")
    forecast = np.array(temp["forecast"]) - temp["adj"]
    # Keep missing labels out of training and scoring, never out of the prediction batch.
    y = np.array(
        [records[d][u]["x"] if u in records[d] else [np.nan] * 24 for u in users]
    )
    mask = np.array([u in common for u in users]) & np.isfinite(y[:, 0])
    delta = b[mask] - y[mask]
    if (
        fingerprint([u for u, k in zip(users, mask) if k]) != frozen["cohort"]
        or abs(abs(delta).sum() - float(v["stats"]["similar"]["gross"])) > 1e-6
        or abs(abs(delta.sum(0)).sum() - float(v["stats"]["similar"]["absolute"]))
        > 1e-6
    ):
        raise ValueError("名单或基准不符 " + str(d))
    return {
        "users": users,
        "profile": profile,
        "seq": a,
        "scale": scale,
        "temp": forecast,
        "base": b,
        "y": y,
        "mask": mask,
        "day": str(d),
        "end": str(end),
        "members": len(members),
        "kind": v["kind"],
        "refs": v["dates"]["similar"],
    }


def observed_rows(m, start, end):
    with read_snapshot(local_connection(), m) as conn:
        while start <= end:
            for row in market_store(m)._user_days(
                conn, min(start + 27 * DAY, end), REVISIONS[m], start_date=start
            ):
                t = row["reading_date"]
                if not curve_issue(row, 24):
                    if preprocessing.export_error(m, t, row["amounts"]):
                        raise ValueError("异常结算")
                    yield row
            start += 28 * DAY


def prepare(m, *, output=None):
    import numpy as np

    rows = [
        v
        for v in archive(ROOT / f"similar-history/{m}-long.jsonl")
        if v["status"] == "ok"
    ]
    records = defaultdict(dict)
    start, end = (
        min(date.fromisoformat(v["day"]) for v in rows) - 56 * DAY,
        max(date.fromisoformat(v["day"]) for v in rows),
    )
    for row in observed_rows(m, start, end):
        row["x"] = np.asarray(row["amounts"], float)
        records[row["reading_date"]][row["user_code"]] = row
    for lag in (5, 4):
        frozen = {
            v["day"]: v
            for v in archive(ROOT / f"similar-lag-bias/regional{lag}.jsonl")
            if v["market"] == m
        }
        folder = (output or OUT) / f"{m}{lag}"
        folder.mkdir(parents=True, exist_ok=True)
        for v in rows:
            if v["lag"] == lag:
                np.savez(
                    folder / (v["day"] + ".npz"),
                    **frame(m, records, v, frozen[v["day"]]),
                )
        print(folder, len(frozen), flush=True)


if __name__ == "__main__":
    for market in REVISIONS:
        prepare(market)
