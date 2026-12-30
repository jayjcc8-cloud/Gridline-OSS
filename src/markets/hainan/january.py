"""Apply the approved January 2027 reference to the live Hainan portfolio."""

from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP, localcontext
from zlib import error as CompressionError

from ...local_db import ROOT
from ...portfolio.scope import member_scope_issue
from ...versions import load_frozen
from ..day_types import day_type
from . import profile_roster, store


WEEKEND = "普通周末"
RELEASE = "hn_january_2027_ny19_v1"
PRIOR = "hn_january_2027_prior_january_v1"
REFERENCE = ROOT / "private-data/hainan/users/2027-01/new-year-19.json.gz"
_WEEKENDS = {"2027-01-09", "2027-01-10", "2027-01-16", "2027-01-17"}
_HOLIDAYS = {date(2027, 1, 1): "法", date(2027, 1, 2): "法2", date(2027, 1, 3): "法3"}


def new_year(day, label):
    return day in _HOLIDAYS and label == _HOLIDAYS[day]


def weekend_calendar(calendar):
    # Use the published day labels. A working Saturday is not a weekend sample.
    return {day: WEEKEND if kind in ("六", "日") else kind for day, kind in calendar.items()}


def _read(cutoff, *, prior=False):
    try:
        data = load_frozen(REFERENCE.with_name("prior-january.json.gz") if prior else REFERENCE)
        stamp = datetime.fromisoformat(data["known_at"])
        source = datetime.fromisoformat(data["source_cutoff"])
        digest = data["source_sha256"]
        if (data["version"] != (PRIOR if prior else RELEASE) or not source <= stamp <= cutoff
                or not isinstance(data["users"], dict) or not isinstance(digest, str)
                or len(digest) != 64 or set(digest) - set("0123456789abcdef")):
            raise ValueError("月度参考资料不可用")
        return {k: data[k] for k in ("version", "known_at", "source_cutoff", "source_sha256")}, data["users"]
    except (OSError, EOFError, CompressionError, ValueError, KeyError, TypeError):
        # An unavailable private release must not erase a valid weekend forecast.
        return {"version": PRIOR if prior else RELEASE, "unavailable": True}, {}


def prior_curve(samples, day, cutoff):
    """Use the corresponding New Year day or the hourly mean for the same January day type."""
    if not isinstance(samples, dict) or (day.year, day.month) != (2027, 1):
        raise ValueError("同期参考范围不符")
    label = day_type(day, cutoff)
    selected = {}
    for stamp, hours in sorted(samples.items()):
        d = date.fromisoformat(stamp)
        if (d.year, d.month) != (2026, 1) or str(d) != stamp or d >= cutoff.date():
            raise ValueError("同期参考日期不符")
        if day_type(d, cutoff) != label:
            continue
        if (not isinstance(hours, list) or len(hours) != 24
                or any(not x.is_finite() or x < 0 for x in map(Decimal, hours))):
            raise ValueError("同期分时不完整")
        selected[stamp] = hours
    if len(selected) < (1 if new_year(day, label) else 2):
        raise ValueError("同期同日型参考不足")
    with localcontext() as ctx:
        ctx.prec = 40
        ctx.rounding = ROUND_HALF_UP
        curve = [format(sum(map(Decimal, hour)) / len(selected), ".8f")
                 for hour in zip(*selected.values(), strict=True)]
    return selected, curve


def calculate(reference, ordinary):
    """Reproduce from the frozen monthly inputs and this run's ordinary-weekend curve."""
    if not isinstance(reference["monthly_hours"], list) or len(reference["monthly_hours"]) != 24:
        raise ValueError("月度参考曲线不完整")
    values = list(map(Decimal, reference["monthly_hours"]))
    if any(not v.is_finite() or v < 0 for v in values):
        raise ValueError("月度参考曲线不完整")
    if reference["mode"] == "monthly":
        return [format(v, "f") for v in values]
    if (reference["mode"] not in ("holiday", "separate") or not isinstance(reference["weekend"], dict)
            or set(reference["weekend"]) != _WEEKENDS or len(ordinary) != 24 or None in ordinary):
        raise ValueError("元旦参考依据不全")
    with localcontext() as ctx:
        ctx.prec = 40
        weekend = [Decimal(v) for v in reference["weekend"].values()]
        base = sum(map(Decimal, ordinary))
        if not base.is_finite() or base < 0 or any(not v.is_finite() or v <= 0 for v in weekend):
            raise ValueError("元旦参考日量无效")
        # Scale the *final* holiday shape once. Do not deduct the 19 reductions again.
        exact = [v * base * len(weekend) / sum(weekend) * 10**8 for v in values]
        units = list(map(int, exact))
        residual = int(sum(exact).to_integral_value(rounding=ROUND_HALF_UP)) - sum(units)
        for h in sorted(range(24), key=lambda i: units[i] - exact[i])[:residual]:
            units[h] += 1
        return [format(Decimal(v).scaleb(-8), ".8f") for v in units]


def apply(roster, origin, users, valid, limit):
    """Keep only matching in-scope users. Never infer membership from a forecast file."""
    day = date.fromisoformat(origin["day"])
    holiday = new_year(day, origin["target_kind"])
    cutoff = datetime.fromisoformat(origin["cutoff"])
    metadata, records = _read(cutoff)
    prior, history = _read(cutoff, prior=True) if not metadata.get("unavailable") else ({}, {})
    profiles = profile_roster.active_profiles(roster)
    counts = Counter()
    last = date.fromisoformat(origin["last"])
    for row in users:
        code = row["user_code"]
        use_prior = code not in records and code in history and bool(row["gap"])
        entry = history[code] if use_prior else records.get(code)
        if (entry is None or row.get("zeroed") or code not in profiles
                or profiles[code].get("history_start") or profiles[code].get("history_review")
                or member_scope_issue(roster, code, store.METER_SCOPE)):
            continue
        if (not isinstance(entry, dict) or entry.get("name") not in profiles[code].get("source_names", [])
                or entry.get("mode") not in ("monthly", "holiday", "separate")):
            counts["invalid"] += 1
            continue
        mode = entry["mode"]
        if mode == "monthly":
            # A new customer's own recent usable samples take priority over a proxy.
            if not row["gap"] and max(valid[code], default=date.min) >= last - timedelta(days=limit):
                continue
        elif not holiday or row["gap"]:
            continue
        try:
            if use_prior:
                if mode != "monthly":
                    raise ValueError("同期参考只能用于月度缺样户")
                samples, hours = prior_curve(entry["samples"], day, cutoff)
                basis = "上年 1 月同户同日型逐时均值 · 低置信 · " + "、".join(samples)
                if any(len(set(map(Decimal, h))) == 1 for h in samples.values()):
                    basis += " · 含日内均摊记录"
                ref = dict(mode=mode, monthly_hours=hours, prior_hours=samples, basis=basis)
            else:
                ref = dict(mode=mode, monthly_hours=entry["values"][str(day)],
                           basis="1 月月度缺样参考 · " + entry["method"] if mode == "monthly"
                           else "元旦同户周末比例 · " + entry["method"])
            if mode != "monthly":
                ref.update(weekend=entry["weekend"], events=entry["events"], ordinary_hours=row["values"])
            values = calculate(ref, row["values"])
        except (KeyError, ArithmeticError, TypeError, ValueError):
            counts["invalid"] += 1
            continue
        if mode == "monthly":
            ref["reason"] = row["gap"] or "近期无完整实绩"
            row.update(gap=None, reference_dates=[])
            for key in ("reference_weights", "reference_fallback", "sample_changes"):
                row.pop(key, None)
        row.update(values=values, january_reference=ref)
        counts[mode] += 1
    count = sum("prior_hours" in row.get("january_reference", {}) for row in users)
    if count:
        metadata["prior_january"] = {**prior, "count": count}
    return {**metadata, "counts": dict(counts)}
