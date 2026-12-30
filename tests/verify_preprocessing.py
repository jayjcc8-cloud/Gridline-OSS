"""Mask complete historical measurements in one frozen origin, without editing the database."""

from argparse import ArgumentParser
from collections import Counter, defaultdict
from datetime import date, datetime
from hashlib import sha256
import json
from pathlib import Path

from src.local_db import local_connection
from src.markets import read_snapshot
from src.markets.day_types import known_day_type
from src.markets.history import window_history
from src.modeling import preprocessing as prep, reference_benchmark
from src.modeling.load_patterns import DAY, WINDOW, group


def masks(code, day):
    seed = sha256(f"{code}/{day}".encode()).digest()
    h = 1 + int.from_bytes(seed[:4]) % 22
    a = 1 + int.from_bytes(seed[4:8]) % 21
    b = 1 + int.from_bytes(seed[8:12]) % 9
    c = 12 + int.from_bytes(seed[12:16]) % 11
    return {"single": (h,), "adjacent": (a, a + 1), "separate": (b, c)}


def interpolate(masked, hour):
    left = right = hour
    while masked[left] is None:
        left -= 1
    while masked[right] is None:
        right += 1
    return (masked[left] * (right - hour) + masked[right] * (hour - left)) / (right - left)


def evaluate_gap(curve, gap, label, refs, weights):
    masked = list(curve)
    for h in gap:
        masked[h] = None
    outcome = prep.reconstruct(masked, label, refs, weights)
    result = Counter(masked=1, hidden_hours=len(gap))
    for h in gap:
        linear = abs(interpolate(masked, h) - curve[h])
        result["all_interpolation_absolute_mwh"] += linear
        if outcome:
            result["paired_hours"] += 1
            result["absolute_mwh"] += abs(outcome[0][h] - curve[h])
            result["interpolation_absolute_mwh"] += linear
            result["measured_absolute_mwh"] += abs(curve[h])
    if outcome:
        result["reconstructed"] = 1
    return result


def check(directory, days=1):
    data, stamp = reference_benchmark.load(directory)
    origin = next(r for r in data["rows"] if r["day"] in data["daily"])
    end = date.fromisoformat(origin["last"])
    cutoff = datetime.fromisoformat(origin["cutoff"])
    calendar = {end-i*DAY: known_day_type(end-i*DAY, cutoff) for i in range(WINDOW)}
    market = data["market"]
    with read_snapshot(local_connection(), market) as conn:
        history = window_history(conn, min(calendar), end, origin["input_revision"], cutoff,
                                 data["common"], market=market)
    totals, daily, kinds = defaultdict(Counter), defaultdict(Counter), defaultdict(Counter)
    first = end - (days-1) * DAY
    for code in data["common"]:
        rows = history.get(code, {})
        measured, _, _ = prep.usable(market, rows)
        _, weights, _ = prep.prepare(market, rows, calendar, measured, end)
        for d, label, refs in prep.prior_samples(calendar, measured, end):
            if d < first or d not in measured or rows[d].get("sample_changes"):
                continue
            # Each scenario is independent. Only earlier donor weights may enter the estimate.
            if days == 1:
                gaps = {"single": (1 + int(sha256(code.encode()).hexdigest(), 16) % 22,)}
            else:
                gaps = masks(code, d)
            earlier = {day: weights[day] for day, _ in refs}
            for name, gap in gaps.items():
                result = evaluate_gap(measured[d], gap, label, refs, earlier)
                totals[name].update(result)
                daily[d.isoformat(), name].update(result)
                kinds[group(label) or "未知", name].update(result)
    if days == 1:
        legacy = {k: totals["single"][k] for k in ("masked", "reconstructed", "absolute_mwh",
                  "interpolation_absolute_mwh", "measured_absolute_mwh")}
        return {"market": market, "id": stamp, "day": end.isoformat(), **legacy}

    def summary(counts):
        n = counts["paired_hours"]
        return {**counts, "coverage": counts["reconstructed"] / counts["masked"],
                "mae": counts["absolute_mwh"] / n if n else None,
                "linear_mae": counts["interpolation_absolute_mwh"] / n if n else None,
                "all_linear_mae": counts["all_interpolation_absolute_mwh"] / counts["hidden_hours"]}

    return {"market": market, "id": stamp, "first": first.isoformat(), "last": end.isoformat(),
            "cutoff": origin["cutoff"], "revision": origin["input_revision"],
            "common": len(data["common"]), "version": prep.VERSION,
            "totals": {key: summary(v) for key, v in totals.items()},
            "by_day": [{"day": d, "gap": key, **summary(v)} for (d, key), v in sorted(daily.items())],
            "by_kind": [{"kind": k, "gap": key, **summary(v)} for (k, key), v in sorted(kinds.items())]}


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("directories", nargs="+", type=Path)
    parser.add_argument("--days", type=int, default=1, choices=range(1, 57), metavar="1..56")
    args = parser.parse_args()
    print(json.dumps([check(p, args.days) for p in args.directories], ensure_ascii=False, indent=2))
