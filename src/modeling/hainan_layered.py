"""Hainan daily totals and hourly allocation shared by the primary model and V4 trials."""

from datetime import datetime

from ..markets.day_types import known_day_type
from . import similar_profile
from .hainan_run_hours import SITE_G
from .load_patterns import DAY

METHOD = "layered"
VERSION = "hn_layered_v1"
SIMPLE = "layered_no_state"
SIMPLE_VERSION = VERSION + "+no_general_state_v1"
PARAMETERS = {
    "shape_days": 28, "share_weight": 0.5, "day_weight": 0.25,
    "separation": 0.05, "gain": 0.05, "min_days_per_type": 2,
    "low_ratio": 0.5, "low_days": 4, "recent_change": 0.3,
    "daily_days": 42, "weekday_r": 0.5, "weekly_change_r": 0.3,
    "ridge": 4, "weekday_weight": 0.25, "temperature_weight": 0.25,
    "industrial_ratio": 0.7, "industrial_days": 3,
    "industrial": ["制造业", "建筑业", "电力、热力、燃气及水生产和供应业"],
}
P = PARAMETERS


def _kind(label):
    return {"一": 1, "工": 1, "六": 0, "日": 0}.get(label, -1)


def _share(curves):
    amounts = curves.sum(axis=0)
    return amounts / amounts.sum() if amounts.sum() else amounts


def _split_helps(train, labels, test, targets):
    """Test the shape with known historical totals, never the delivery day's total."""
    import numpy as np

    peers = [train[labels == k] for k in (0, 1)]
    if any((rows.sum(1) > 0).sum() < P["min_days_per_type"] for rows in peers):
        return False
    ordinary = targets >= 0
    y = test[ordinary]
    split = np.stack([_share(rows) for rows in peers])[targets[ordinary]]
    pooled = _share(train[labels >= 0])

    def loss(shape):
        return abs(y - shape * y.sum(1, keepdims=True)).sum()

    return loss(split) < (1 - P["gain"]) * loss(pooled)


def _state_flags(e):
    import numpy as np

    low = (e <= P["low_ratio"] * np.percentile(e, 75)).sum()
    typical, recent = np.median(e[:-3]), e[-3:].mean()
    changed = typical > 0 and (recent <= (1 - P["recent_change"]) * typical
                               or recent >= (1 + P["recent_change"]) * typical)
    return low >= P["low_days"], changed


def _shape(h, labels, target, base):
    import numpy as np

    original = base / base.sum()
    if not np.isfinite(h).all() or h.min() < 0 or not h.sum():
        return original, "keep"
    work, weekend = (_share(h[labels == k]) for k in (1, 0))
    mid = len(h) // 2
    if (abs(work - weekend).sum() / 2 >= P["separation"]
            and _split_helps(h[:mid], labels[:mid], h[mid:], labels[mid:])
            and _split_helps(h[mid:], labels[mid:], h[:mid], labels[:mid])):
        ref = (weekend, work)[target] if target >= 0 else _share(h)
        return original + P["day_weight"] * (ref - original), "weekday"
    e = h.sum(1)
    low, changed = _state_flags(e)
    kind = "state" if low or changed else "pool"
    return original + P["share_weight"] * (_share(h) - original), kind


def _temperature_signal(e, t):
    """Remove weekday means and confirm weekly differences in both 21-day halves."""
    import numpy as np

    def residual(x):
        weeks = x.reshape(-1, 7)
        return (weeks - weeks.mean(0)).ravel()

    def corr(x, y):
        return float((x @ y) / np.sqrt((x @ x) * (y @ y) + 1e-15))

    def change(x):
        dx = x[7:] - x[:-7]
        return dx - dx.mean()

    a, b = residual(e), residual(t)
    r = corr(a, b)
    halves = list(zip(np.split(e, 2), np.split(t, 2), strict=True))
    weekly = [corr(change(y), change(x)) for y, x in halves]
    if (r < P["weekday_r"] or min(weekly) < P["weekly_change_r"]
            or any(corr(residual(y), residual(x)) <= 0 for y, x in halves)):
        return None
    return a, b, r, weekly


def _thermal(e, t, forecast, gap, *, extrapolate_cold):
    import numpy as np

    signal = _temperature_signal(e, t)
    if signal is None:
        return None
    a, b, r, weekly = signal
    peers = slice((gap - 1) % 7, None, 7)
    weekday = e[peers].mean()
    slope = (a @ b) / (b @ b + P["ridge"])
    # V4 controls retain the historical floor. Both paths cap high temperatures.
    temperature = min(forecast, t.max()) if extrapolate_cold else np.clip(forecast, t.min(), t.max())
    delta = temperature - t[peers].mean()
    fitted = max(0., weekday + slope * delta)
    return {"r": r, "weekly_r": weekly, "weekday": float(weekday), "fitted": float(fitted),
            "slope": float(slope), "outside": bool(not t.min() <= forecast <= t.max())}


def industrial_level(e):
    """Use the same pre-week baseline for industrial protection and event review."""
    import numpy as np

    typical = np.percentile(e[:-7], 75)
    level = P["industrial_ratio"] * typical
    age = int(np.cumprod(e[-7:][::-1] < level).sum())
    return float(typical), float(level), age


def _daily(window, dates, profile, city, e, state, total, *, extrapolate_cold=False):
    import numpy as np

    info = {"industry": profile.get("industry"), "mode": "base"}
    if not np.isfinite(e).all() or e.min() < 0 or not e.sum():
        return total, info
    if info["industry"] in P["industrial"]:
        _, level, age = industrial_level(e)
        info.update(age=age, threshold=level, recent=float(e[-3:].mean()))
        state |= age >= P["industrial_days"]
    cities = set((profile.get("account_cities") or {}).values()) - {None}
    if state or len(cities) > 1:
        info["mode"] = "state" if state else "multi_city"
        return total, info
    issued = window.issued.get(city, {}).get(window.day)
    observed = window.observed.get(city, {})
    if not issued or not all(d in observed for d in dates):
        return total, info
    if any(datetime.fromisoformat(issued[k]) > window.cutoff for k in ("issued_at", "available_at")):
        raise ValueError("综合方案气温预报晚于资料截止")
    t = np.array([observed[d] for d in dates], float).mean(1)
    forecast = np.mean(issued["blocks"])
    if not np.isfinite(t).all() or not np.isfinite(forecast):
        return total, info
    fit = _thermal(e, t, forecast, (window.day - window.end).days, extrapolate_cold=extrapolate_cold)
    if fit:
        info.update(mode="temperature", **fit)
        total += (P["weekday_weight"] * (fit["weekday"] - total)
                  + P["temperature_weight"] * (fit["fitted"] - total))
    return total, info


def predict(window, profiles, baseline, site_g, *, protect_state=True, extrapolate_cold=False):
    import numpy as np

    if not window.end < window.cutoff.date() < window.day:
        raise ValueError("综合方案结算窗口越界")
    dates = [window.end - i * DAY for i in reversed(range(P["daily_days"]))]
    days = P["shape_days"]
    labels = np.array([_kind(window.calendar.get(d)) for d in dates[-days:]])
    target = _kind(known_day_type(window.day, window.cutoff))
    curves, evidence = dict(baseline), {}
    for u, values in baseline.items():
        base = np.array(values, float)
        if u not in window.cities or base.min() < 0 or not base.sum():
            evidence[u] = {"mode": "keep", "shape": "keep"}
            continue
        raw = similar_profile.raw_history(window.history, window.valid, u, window.end)
        h = np.array([raw.get(d, [np.nan] * 24) for d in dates], float)
        shape, kind = _shape(h[-days:], labels, target, base)
        total, info = _daily(window, dates, profiles.get(u, {}), window.cities[u],
                             h.sum(1), protect_state and kind == "state", base.sum(),
                             extrapolate_cold=extrapolate_cold)
        if u == SITE_G and site_g is not None:
            total = sum(map(float, site_g))
            info["mode"] = "site_g"
        evidence[u] = dict(info, shape=kind)
        prediction = total * shape
        if not np.isfinite(prediction).all() or prediction.min() < 0:
            raise ValueError("综合方案分时预测无效")
        curves[u] = [format(v, ".12f") for v in prediction]
    return curves, evidence


def without_state(window, profiles, baseline, v4, decisions):
    """Revisit only blocked users. The industrial guard and SiteG override still apply."""
    eligible = {u: baseline[u] for u, info in decisions.items()
                if info["mode"] == "state" and info["shape"] == "state"
                and info.get("age", 0) < P["industrial_days"]}
    if not eligible:
        return dict(v4), {}
    curves, evidence = predict(window, profiles, eligible, None, protect_state=False)
    changed = {u: evidence[u] for u in curves if curves[u] != v4[u]}
    return {**v4, **curves}, changed
