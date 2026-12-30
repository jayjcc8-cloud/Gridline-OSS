"""Hainan reference selection for the primary forecast and historical controls."""

from datetime import date, datetime
from statistics import median

from . import hainan_hourly, hainan_layered, similar_base, similar_decision
from . import similar_convergence as pool
from . import similar_factor_weather, similar_factors, similar_profile
from .load_patterns import DAY
from .similar_temperature import distance

METHOD = "weekend_state"
LEGACY_VERSION = hainan_layered.VERSION + "+weekend_state_v1"
COLD_VERSION = hainan_layered.VERSION + "+weekend_state_v2"
VERSION = hainan_layered.VERSION + "+weekend_state_v3"
TRIALS = ("weekday", "local", "weekend", "state", "no_temp", "relax")


def _weekend(window, fields):
    """Score the opposite weekend day separately, with the same cutoff, fields and units."""
    other = {"六": "日", "日": "六"}.get(window.origin["target_kind"])
    if not other:
        return {}, set()
    dates = similar_base.eligible_dates(window.calendar, other, window.end, window.quarantine)
    audit = window.rerank(dates, window.issued)
    if not audit["weather_used"] or len(similar_decision.ordered(audit["candidates"])) < 2:
        return {}, set()
    base = window.forecast(audit["choices"]["similar"], dates)
    target, past = similar_factor_weather.as_of("hainan", window, audit["weights"])
    trial = similar_factors.evaluate(
        window.day, window.end, audit, window.history, window.valid, window.masses,
        window.calendar, target, past, base,
    )
    if trial["status"] != "trial" or set(trial["fields"]).intersection(similar_factors.WEATHER) != set(fields):
        return {}, set()
    scores = {r["day"]: [pool.pool_score(r, i) for i in range(len(pool.SEGMENTS))]
              for r in trial["candidates"]}
    return scores, set(audit["weights"])


def _reference_weather(window, days, weekend_cities, local_cities):
    """Share one as-of hourly read across the weekend and segment comparisons."""
    cities = weekend_cities | local_cities
    if not cities:
        return {}, {}
    forecast = hainan_hourly._hourly_archive(window, cities, {window.day}, forecast=True)
    observed = hainan_hourly._hourly_archive(window, cities, days, forecast=False)
    gaps = {c: {d: float(abs(forecast[c][window.day] - v).mean()) for d, v in observed[c].items()}
            for c in weekend_cities if window.day in forecast[c]}
    penalties = {}
    for city in local_cities:
        if window.day not in forecast[city]:
            continue
        target = [float(forecast[city][window.day][a:b].mean()) for a, b in pool.SEGMENTS]
        penalties[city] = {
            d: [max(0., abs(t - float(row[a:b].mean())) - 2.) / 2.
                for t, (a, b) in zip(target, pool.SEGMENTS, strict=True)]
            for d, row in observed[city].items()
        }
    return gaps, penalties


def _weekly(h, dates, calendar):
    """Same weekday must beat yesterday by at least 20% on ordinary days."""
    import numpy as np

    valid = np.array([calendar.get(d) in ("一", "工", "六", "日") for d in dates])
    keep = valid[7:] & valid[:-7] & valid[6:-1]
    if keep.sum() < 7:
        return False
    cost = abs(h[7:] - h[6:-1])[keep].sum()
    return cost > 0 and 1 - abs(h[7:] - h[:-7])[keep].sum() / cost >= .2


def _responsive(window, city, profile, curves):
    """Screen the last six weeks independently of the daily industrial guard."""
    import numpy as np

    if not city or len(set((profile.get("account_cities") or {}).values())) > 1:
        return False
    dates = [window.end - i * DAY for i in reversed(range(hainan_layered.P["daily_days"]))]
    weather = window.observed.get(city, {})
    if not all(d in curves and d in weather for d in dates):
        return False
    h = np.array([curves[d] for d in dates], float)
    t = np.array([weather[d] for d in dates], float).mean(1)
    if not np.isfinite(h).all() or h.min() < 0 or not np.isfinite(t).all():
        return False
    e = h.sum(1)
    level = np.median(e)
    if level <= 0 or not e[-3:].any() or any(hainan_layered._state_flags(e[-hainan_layered.P["shape_days"]:])):
        return False
    normal = (e >= .5 * level) & (e <= 1.5 * level)
    spike = (e <= .1 * level) | (e >= 3 * level)
    if (spike[1:-1] & normal[:-2] & normal[2:]).any() or (spike[-1] and normal[-2]):
        return False
    mid = len(h) // 2
    if _weekly(h[:mid], dates[:mid], window.calendar) and _weekly(h[mid:], dates[mid:], window.calendar):
        return False
    return hainan_layered._temperature_signal(e, t) is not None


def _scale(curves, calendar, other):
    """Only prior complete Sat/Sun pairs, excluding the selected weekend itself."""
    saturday = other if calendar[other] == "六" else other - DAY
    ratios = []
    for k in range(1, 6):
        sat = saturday - k * 7 * DAY
        sun = sat + DAY
        if (calendar.get(sat) != "六" or calendar.get(sun) != "日"
                or sat not in curves or sun not in curves):
            return 1.
        a, b = sum(curves[sat]), sum(curves[sun])
        if min(a, b) <= 0:
            return 1.
        ratios.append(a / b)
    if max(sum(x > 1 for x in ratios), sum(x < 1 for x in ratios)) < 4:
        return 1.
    ratio = median(ratios)
    return ratio if calendar[other] == "日" else 1 / ratio


def _local(window, city, scores, lag):
    """Replace only the portfolio temperature distance, preserving the original lag."""
    issued, past = window.issued.get(city, {}), window.observed.get(city, {})
    required = [window.day, window.day - DAY] if lag else [window.day]
    if any(d not in issued for d in required):
        return {}
    if any(datetime.fromisoformat(issued[d][k]) > window.cutoff
           for d in required for k in ("issued_at", "available_at")):
        raise ValueError("市县气温预报晚于选日截止")
    result = {}
    for d, row in scores.items():
        if d not in past or (lag and d - DAY not in past):
            return {}
        today = distance(issued[window.day]["blocks"], past[d])
        previous = distance(issued[window.day - DAY]["blocks"], past[d - DAY]) if lag else None
        result[d] = similar_decision.thermal(today, previous) - row["temperature"]
    return result


def _state(curves, end):
    """Bound the recent level penalty to [0, 2] even near zero."""
    days = [end - i * DAY for i in range(hainan_layered.P["shape_days"])]
    if not all(d in curves for d in days):
        return {}, False
    recent = [sum(curves[d]) for d in days[:3]]
    typical = median(sum(curves[d]) for d in days[3:])
    shift = hainan_layered.P["recent_change"]
    persistent = typical > 0 and (max(recent) <= (1 - shift) * typical or min(recent) >= (1 + shift) * typical)
    level = sum(recent) / len(recent)
    penalties = {}
    for d, row in curves.items():
        x = sum(row)
        penalties[d] = 2 * abs(x - level) / (x + level) if x + level > 0 else 0.
    return penalties, persistent


def _blend(curves, scores, original, offsets=None, *, penalties=None):
    dates = set(curves).intersection(scores)
    if len(dates) < 2:
        return original
    delta = offsets or {}
    plans = [pool.weights({d: scores[d][i] + delta.get(d, 0.) + (penalties[d][i] if penalties else 0.)
                           for d in dates}, dates)
             for i in range(len(pool.SEGMENTS))]
    return pool.blend(curves, original, plans)


def plan(window, profiles, batch, *, primary_only=False, version=VERSION):
    """Classify from history, then edit only the V4 input curve of eligible customers."""
    if version not in (LEGACY_VERSION, COLD_VERSION, VERSION):
        raise ValueError("海南分层选日版本不可用")
    data = batch["plan"]
    scores = {date.fromisoformat(d): row for d, row in data["scores"].items()}
    if (not window.end < window.cutoff.date() < window.day or not scores.keys() <= set(window.dates)
            or any(d > window.end or d in window.quarantine for d in scores)):
        raise ValueError("行为选日样本超过预测截止")
    common = {d: row["total"] for d, row in scores.items()}
    extra, weekend_cities = _weekend(window, data["fields"])
    if any(d > window.end or d in window.quarantine for d in extra):
        raise ValueError("跨周末候选日不可用")
    ranked = set(batch["ranked_users"])
    decisions = batch["layered"]["decisions"]
    cities = {window.cities[u] for u in ranked & decisions.keys()
              if decisions[u]["mode"] in ("temperature", "state") and window.cities.get(u)} if primary_only and version == VERSION else set()
    gaps, penalties = _reference_weather(window, common.keys() | extra.keys(), weekend_cities, cities)
    changes = {k: {} for k in ((METHOD,) if primary_only else TRIALS)}
    groups = dict.fromkeys(batch["missing"], "missing")
    local = {}
    lag = not primary_only and window.ranking()["lag"]
    for u, info in decisions.items():
        mode = info["mode"]
        if u not in ranked or mode in ("keep", "site_g", "multi_city") or info["shape"] == "keep":
            groups[u] = "protected"
            continue
        if primary_only and mode not in ("state", "temperature"):
            groups[u] = "unchanged"
            continue
        raw = similar_profile.raw_history(window.history, window.valid, u, window.end)
        curves = {d: list(map(float, row)) for d, row in raw.items()}
        original = batch["curves"]["workbench"][u]
        city = window.cities[u]
        costs = penalties.get(city)
        if costs and common.keys() & curves.keys() <= costs.keys() and _responsive(
                window, city, profiles.get(u, {}), curves):
            info["local_temperature"] = True
        else:
            costs = None
        if mode == "state":
            offsets, persistent = _state(curves, window.end)
            groups[u] = "persistent" if persistent else "state"
            if not offsets:
                continue
            changes[METHOD if primary_only else "state"][u] = _blend(curves, common, original, offsets,
                                                                      penalties=costs)
        elif mode == "temperature":
            groups[u] = "temperature"
            if not primary_only:
                if city not in local:
                    local[city] = _local(window, city, scores, lag)
                changes["local"][u] = _blend(curves, common, original, local[city])
            gap = gaps.get(city, {})
            selected = common
            valid = set(common) & curves.keys()
            other = set(extra) & curves.keys() & gap.keys()
            if other and valid and valid <= gap.keys():
                best = min(other, key=lambda d: (gap[d], -d.toordinal()))
                if gap[best] < min(gap[d] for d in valid):
                    factor = _scale(curves, window.calendar, best)
                    curves[best] = [v * factor for v in curves[best]]
                    selected = {**common, best: extra[best]}
            if selected is not common or costs:
                changes[METHOD if primary_only else "weekend"][u] = _blend(curves, selected, original,
                                                                           penalties=costs)
        elif similar_profile.periodic(curves, window.calendar, window.day):
            groups[u] = "weekday"
            offsets = {d: float(d.weekday() != window.day.weekday()) for d in common}
            changes["weekday"][u] = _blend(curves, common, original, offsets)
        elif info["shape"] == "weekday":
            groups[u] = "day_type"
            continue
        else:
            groups[u] = "ordinary"
            offsets = {d: -row["temperature"] for d, row in scores.items()}
            changes["no_temp"][u] = _blend(curves, common, original, offsets)
            if extra:
                changes["relax"][u] = _blend(curves, {**common, **extra}, original)

    predictions = {}
    for key, inputs in changes.items():
        predictions[key], _ = hainan_layered.predict(window, profiles, inputs, None,
                                                     extrapolate_cold=primary_only and version != LEGACY_VERSION)
    if primary_only:
        return predictions, groups
    predictions[METHOD] = predictions["weekend"] | predictions["state"]
    predictions["persistent"] = {u: row for u, row in predictions["state"].items()
                                 if groups[u] == "persistent"}
    # The unrestricted weekend trial is a control. Prefer the closer day over local-only reranking.
    predictions["joint"] = (predictions["weekday"] | predictions["state"] | predictions["no_temp"]
                            | predictions["local"] | predictions["weekend"])
    return predictions, groups
