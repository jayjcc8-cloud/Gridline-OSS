"""Read-only hospitality level experiment. Keep the V4 share of every hour."""

from collections import defaultdict

from . import hainan_layered, similar_profile
from .load_patterns import DAY

INDUSTRY = "住宿和餐饮业"
WINDOWS = (3, 5, 7)
COASTAL_CITIES = {"三亚", "陵水", "海口", "万宁", "文昌", "琼海", "乐东", "澄迈", "儋州", "东方", "临高", "昌江"}
LEVEL_DAYS = (7, 14, 28)
SYNC = 0.60
BLEND = 0.50
LIMIT = 0.10
METRICS = ("user_daily", "sector_daily", "portfolio_daily", "user_hourly", "sector_hourly", "portfolio_hourly")


def segment(profile):
    """Roster labels are proxies for the type of business, not guest or occupancy data."""
    city = profile.get("city")
    names = " ".join(profile.get("source_names") or [])
    if city in COASTAL_CITIES and "度假" in names:
        return "coastal_resort"
    if city == "海口" and any(k in names for k in ("酒店", "宾馆", "商务旅租")):
        return "haikou_hotel"
    return "other"


def level_changes(totals, curves):
    """Compare windows on the same users. A zero V4 day has no shares to rescale."""
    changes = {}
    for u, values in totals.items():
        base = sum(map(float, curves[u]))
        if len(values) < max(LEVEL_DAYS) or base <= 0 or min(values[:max(LEVEL_DAYS)]) < 0:
            continue
        changes[u] = {n: float(sum(values[:n])) / (n * base) - 1 for n in LEVEL_DAYS}
    return changes


def plan(window, profiles, curves):
    """Freeze membership and all signals before the scoring labels are read."""
    users = sorted(u for u in curves if profiles.get(u, {}).get("industry") == INDUSTRY)
    dates = [window.end - i * DAY for i in range(max(LEVEL_DAYS))]
    calendar = window.calendar
    comparable = all(calendar.get(t) in ("一", "工", "六", "日")
                     and calendar[t] == calendar.get(t - 7 * DAY) for t in dates[:7])
    totals = {}
    for u in users:
        if u not in window.valid or sum(map(float, curves[u])) <= 0:
            continue
        raw = similar_profile.raw_history(window.history, window.valid, u, window.end)
        values = []
        for t in dates:
            if t not in raw:
                break
            values.append(sum(raw[t]))
        totals[u] = values
    paired = {u: v[:14] for u, v in totals.items()
              if comparable and len(v) >= 14 and min(v[:14]) >= 0 and sum(v[7:14]) > 0}
    return dict(signals(users, paired), levels=level_changes(totals, curves),
                segments={u: segment(profiles[u]) for u in users})


def signals(users, totals):
    """Use an identical panel for all windows. Flat users count in the denominator."""
    windows = {}
    changes = {"v4": 0.0}
    for n in WINDOWS:
        pairs = [(sum(v[:n]), sum(v[7:7 + n])) for v in totals.values()]
        recent, previous = sum(x for x, _ in pairs), sum(y for _, y in pairs)
        rate = float((recent - previous) / previous) if previous else None
        up = sum(x > y for x, y in pairs) / len(pairs) if pairs else None
        down = sum(x < y for x, y in pairs) / len(pairs) if pairs else None
        windows[n] = dict(current=float(recent), previous=float(previous), growth=rate, up=up, down=down)
        delta = max(-LIMIT, min(LIMIT, BLEND * (rate or 0.0)))
        changes[f"volume_{n}"] = delta
        aligned = (delta > 0 and up >= SYNC) or (delta < 0 and down >= SYNC)
        changes[f"sync_{n}"] = delta if aligned else 0.0
    confirmed = [changes[f"sync_{n}"] for n in WINDOWS]
    consistent = min(confirmed) > 0 or max(confirmed) < 0
    changes["persistent"] = sum(confirmed) / len(confirmed) if consistent else 0.0
    # Diagnostic controls for weaker adjustments and a direction-independent seasonal uplift.
    changes["half_sync_3"] = changes["sync_3"] / 2
    changes["flat_up_5pct"] = 0.05 if totals else 0.0
    return dict(users=users, eligible=sorted(totals), windows=windows, changes=changes)


def _trend(levels):
    # Ordered means are a trend signal, not three independent confirmations.
    up, down = {}, {}
    for u, rate in levels.items():
        if rate[7] > rate[14] > rate[28] and rate[7] > 0:
            up[u] = BLEND * rate[7]
        elif rate[7] < rate[14] < rate[28] and rate[7] < 0:
            down[u] = BLEND * rate[7]
    return up, down


def industry_plan(hotels, profiles, curves, decisions):
    """Factorial comparison on the whole roster. Resolve both interventions before scoring."""
    labels = {u: profiles.get(u, {}).get("industry") or "未分类" for u in curves}
    up, _ = _trend(hotels["levels"])
    thermal = {}
    for u, info in decisions.items():
        if labels[u] == INDUSTRY or info["mode"] != "temperature":
            continue
        total = sum(map(float, curves[u]))
        if total > 0:
            # Transfer the weekday component to the same clipped fit, retaining V4 shares.
            thermal[u] = hainan_layered.PARAMETERS["weekday_weight"] * (info["fitted"] - info["weekday"]) / total
    return dict(users=sorted(curves), eligible=sorted(hotels["levels"].keys() | thermal.keys()),
                industries=labels, changes=dict(v4=0., hospitality_up=up, other_thermal=thermal, joint=up | thermal))


def evaluate(plan, curves, actual, portfolio, observed):
    """Scale eligible curves uniformly. Include unchanged users in all denominators."""
    result = _score(plan, curves, actual, portfolio, observed)
    if result is None:
        return None
    result.update(windows=plan["windows"], changes=plan["changes"])
    if "levels" not in plan:
        return result
    # Recompute the portfolio delta for each isolated intervention, keeping all other V4 users.
    segments = plan["segments"]
    groups = {"all": plan["users"]}
    for u, label in segments.items():
        groups.setdefault(label, []).append(u)
    result["levels"] = {}
    for label, members in groups.items():
        eligible = sorted(set(members) & plan["levels"].keys())
        changes = {"v4": 0.0}
        for days in LEVEL_DAYS:
            for prefix, weight in (("mean", 1.0), ("blend", BLEND)):
                changes[f"{prefix}_{days}"] = {u: weight * plan["levels"][u][days] for u in eligible}
        up, down = _trend({u: plan["levels"][u] for u in eligible})
        changes.update(trend_up=up, trend_both=up | down)
        trial = dict(users=members, eligible=eligible, changes=changes)
        score = _score(trial, curves, actual, portfolio, observed)
        if score:
            result["levels"][label] = score
    return result


def _score(plan, curves, actual, portfolio, observed):
    import numpy as np

    users = sorted(set(plan["users"]) & actual.keys())
    if not users:
        return None
    eligible = set(plan["eligible"])
    mask = np.array([u in eligible for u in users])
    base = np.array([curves[u] for u in users], float)
    y = np.array([actual[u] for u in users], float)
    observed = np.asarray(observed, float)
    residual = np.asarray(portfolio, float) - observed
    energy = [abs(y.sum(1)).sum(), abs(y.sum()), abs(observed.sum()),
              abs(y).sum(), abs(y.sum(0)).sum(), abs(observed).sum()]
    losses = {}
    user_losses = {}
    adjusted = {}
    bias = {}
    for method, change in plan["changes"].items():
        rates = np.array([change.get(u, 0.) for u in users]) if isinstance(change, dict) else change * mask
        delta = base * rates[:, None]
        adjusted[method] = int(np.count_nonzero(rates))
        err = base + delta - y
        sector = err.sum(0)
        bias[method] = float(sector.sum())
        combined = residual + delta.sum(0)
        daily, hourly = abs(err.sum(1)), abs(err).sum(1)
        losses[method] = [float(x) for x in (daily.sum(), abs(sector.sum()), abs(combined.sum()),
                                             hourly.sum(), abs(sector).sum(), abs(combined).sum())]
        user_losses[method] = dict(zip(users, hourly.tolist(), strict=True))
    return dict(members=len(plan["users"]), eligible=len(eligible), covered=len(users),
                paired=int(mask.sum()), energy=list(map(float, energy)), losses=losses,
                user_losses=user_losses, bias=bias, adjusted=adjusted,
                actual=float(y.sum()), forecast=float(base.sum()), adjustable=float(base[mask].sum()))


def evaluate_industries(plan, curves, actual, portfolio, observed):
    """Keep signed hourly contributions so offsets are measurable at delivery-hour resolution."""
    result = _score(plan, curves, actual, portfolio, observed)
    if result is None:
        return None
    bias = defaultdict(lambda: [0.] * 24)
    for u in sorted(actual):
        hours = bias[plan["industries"][u]]
        for i, (forecast, measured) in enumerate(zip(curves[u], actual[u], strict=True)):
            hours[i] += float(forecast) - float(measured)
    result["v4_hourly_bias"] = dict(bias)
    return result


def summarize(rows, segment_name=None, *, field="hospitality"):
    """Paired WAPE by lead. Count a customer once after summing its hourly losses."""
    groups = defaultdict(list)
    for row in rows:
        part = row.get(field)
        if part and segment_name is not None:
            part = part.get("levels", {}).get(segment_name)
        if part:
            groups[row["lead"]].append(part)
    output = []
    for lead, parts in sorted(groups.items()):
        energy = [sum(col) for col in zip(*(r["energy"] for r in parts), strict=True)]
        for method in parts[0]["losses"]:
            losses = [sum(col) for col in zip(*(r["losses"][method] for r in parts), strict=True)]
            rates = {k: 100 * v / e if e else None for k, v, e in zip(METRICS, losses, energy, strict=True)}
            saved = defaultdict(float)
            for r in parts:
                for u, loss in r["user_losses"][method].items():
                    saved[u] += float(r["user_losses"]["v4"][u] - loss)
            changed = [r for r in parts if r["adjusted"][method]]
            wins = {key: sum(r["losses"][method][i] < r["losses"]["v4"][i] for r in changed)
                    for i, key in enumerate(METRICS)}
            output.append(dict(lead=lead, method=method, days=len(parts), adjusted=len(changed),
                               bias_mwh=sum(r["bias"][method] for r in parts),
                               wins=wins, users=len(saved), improved=sum(v > 1e-8 for v in saved.values()),
                               worsened=sum(v < -1e-8 for v in saved.values()), **rates))
    return output
