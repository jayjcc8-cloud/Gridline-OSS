"""Read-only hourly temperature comparisons for frozen Hainan forecasts."""

from datetime import date

from ..markets.hainan import store
from ..markets.hainan.profile_roster import PORTFOLIO, active_profiles
from ..markets.history import curve_issue
from ..markets.registry import weather_directory
from ..portfolio.rosters import resolve
from . import hainan_layered as layered
from . import hainan_priority as priority
from . import similar_profile
from .hainan_watch import SITE_B
from .load_patterns import DAY
from .similar_factor_weather import batches, city_rows, window_cities

ACTIVE = slice(13, 22)
WEIGHT_DAYS = 28
RESPONSE_WINDOWS = {"site_b": "mean_3", "hospital": "mean_12"}


def account_window(meters, totals, end, days, accounts):
    """Return consecutive, reconciled days in a fixed account order."""
    import numpy as np

    history = []
    for offset in reversed(range(days)):
        day = end - offset * DAY
        rows = meters.get(day, {})
        if not accounts or rows.keys() != set(accounts) or day not in totals:
            raise ValueError(f"{day} 户号或用户电量不完整")
        values = np.array([rows[k] for k in accounts], float)
        if (
            values.shape != (len(accounts), 24)
            or not np.isfinite(values).all()
            or (values < 0).any()
        ):
            raise ValueError(f"{day} 户号分时电量无效")
        if not np.allclose(values.sum(0), totals[day], rtol=0, atol=1e-8):
            raise ValueError(f"{day} 户号与用户分时电量不符")
        history.append(values)
    return np.stack(history)


def city_weights(mapping, meters, totals, end):
    """Freeze a different spatial mix for each hour, shared by training and prediction."""
    import numpy as np

    if not mapping or not all(mapping.values()):
        raise ValueError("缺少户号市县归属")
    energy = {city: np.zeros(24) for city in sorted(set(mapping.values()))}
    history = account_window(meters, totals, end, WEIGHT_DAYS, mapping)
    for account, curve in zip(mapping, history.sum(axis=0), strict=True):
        energy[mapping[account]] += curve
    total = sum(energy.values())
    if (total <= 0).any():
        raise ValueError("存在无电量占比的小时")
    return {c: v / total for c, v in energy.items() if v.any()}


def temperatures(days, cutoff, weights, *, forecast):
    """Use one complete, locally received weather vintage per day across all cities."""
    import numpy as np

    name = "weather_forecasts.csv.gz" if forecast else "weather_observations.csv.gz"
    result = {}
    path = weather_directory("hainan") / name
    for day, _, cells in batches(path, days, cutoff, weights, forecast=forecast):
        if day in result:
            continue
        rows = {c: city_rows(cells, c) for c in weights}
        if all(rows.values()):
            result[day] = sum(
                weights[c] * np.array([row[0] for row in hours], float)
                for c, hours in rows.items()
            )
    if missing := set(days) - result.keys():
        raise ValueError(f"{min(missing)} 缺少同批次完整市县气温")
    return result


def predict(day, baseline, history, observed, forecast):
    """Only the matching hour's temperature enters each regression."""
    import numpy as np

    dates = sorted(observed)
    if len(dates) < priority.PARAMETERS["min_days"] or dates[-1] >= day:
        raise ValueError("分时训练日期不足或越界")
    y = np.array([history[d] for d in dates], float)
    temps = np.array([observed[d] for d in dates], float)
    forecast = np.asarray(forecast, float)
    floor = temps.min(axis=0)
    scenarios = np.stack([forecast, np.maximum(forecast, floor)])
    fitted = np.empty((2, 24))
    for h in range(24):
        x = np.array(
            [priority.features(d, [t]) for d, t in zip(dates, temps[:, h], strict=True)]
        )
        targets = np.array([priority.features(day, [t]) for t in scenarios[:, h]])
        fitted[:, h] = targets @ priority.ridge(x, y[:, h])
    weight = priority.PARAMETERS["blend"]
    curves = (1 - weight) * np.array(baseline, float) + weight * fitted.clip(min=0)
    if not np.isfinite(curves).all():
        raise ValueError("分时预测含无效数值")
    return {
        "temperature": forecast.tolist(),
        "lower": floor.tolist(),
        "linear": curves[0].tolist(),
        "limited": curves[1].tolist(),
    }


def history_rows(conn, user, revision, end, start, *, training_start=None):
    totals = {
        r["reading_date"]: list(map(float, r["amounts"]))
        for r in store._user_days(
            conn, end, revision, start_date=training_start or start, user_code=user
        )
        if not curve_issue(r, 24)
    }
    meters = {}
    for r in store._account_days(conn, end, revision, start_date=start, user_code=user):
        if curve_issue(r, 24):
            raise ValueError("户号分时电量不完整")
        meters.setdefault(r["reading_date"], {})[r["account"]] = r["amounts"]
    return meters, totals


def compare(conn, batch, user):
    import numpy as np

    day, cutoff, end = priority.batch_window(batch)
    origin = batch["origin"]
    info = batch["evidence"].get(user)
    if not info or "skip" in info:
        raise ValueError("该批次没有此用户的有效重点户预测")
    dates = {date.fromisoformat(t) for t in info["training_dates"]}
    if not dates or max(dates) > end:
        raise ValueError("分时研究窗口越界")
    roster = resolve(conn, "hainan", PORTFOLIO, day, cutoff, persist=False)
    if roster["roster_version"] != origin["roster_version"]:
        raise ValueError("无法复现原预测名单")
    mapping = active_profiles(roster)[user].get("account_cities")
    start = end - (WEIGHT_DAYS - 1) * DAY
    revision = origin["input_revision"]
    meters, totals = history_rows(
        conn, user, revision, end, start, training_start=min(start, min(dates))
    )
    if not dates <= totals.keys():
        raise ValueError("无法复现原训练电量")
    weights = city_weights(mapping, meters, totals, end)
    observed = temperatures(dates, cutoff, weights, forecast=False)
    forecast = temperatures({day}, cutoff, weights, forecast=True)[day]
    result = predict(
        day, batch["curves"]["workbench"][user], totals, observed, forecast
    )
    prior = np.array(batch["curves"]["priority"][user], float)
    return dict(
        day=day,
        cutoff=cutoff,
        through=end,
        user=user,
        prior=prior.tolist(),
        delta=(result["linear"] - prior).tolist(),
        **result,
    )


def _hourly_archive(window, cities, days, *, forecast):
    """Select complete hourly series from the original as-of city weather vintages."""
    import numpy as np

    file = "weather_forecasts.csv.gz" if forecast else "weather_observations.csv.gz"
    result = {city: {} for city in cities}
    if not cities or not days:
        return result
    for day, source, cells in batches(weather_directory("hainan") / file, days, window.cutoff, window_cities(window),
                                      forecast=forecast):
        for city, profiles in result.items():
            if day in profiles:
                continue
            issued = window.issued.get(city, {}).get(day, {})
            if forecast and (not issued or any(issued.get(k) != v for k, v in source.items())):
                continue
            rows = city_rows(cells, city)
            if not rows:
                continue
            series = np.array([row[0] for row in rows], float)
            blocks = issued["blocks"] if forecast else window.observed.get(city, {}).get(day)
            if blocks is None:
                continue
            if not np.allclose(series.reshape(4, 6).mean(1), blocks, rtol=0, atol=1e-8):
                raise ValueError("小时气温与原预测批次不一致")
            profiles[day] = series
    return result


def _exposure(temperatures):
    """Lagged features span midnight. Daily mean is a separate whole-day control."""
    import numpy as np

    current = temperatures[1:]
    features = {"weekday": np.zeros_like(current),
                "daily": np.broadcast_to(current.mean(1, keepdims=True), current.shape)}
    windows = np.lib.stride_tricks.sliding_window_view(temperatures.ravel(), 25)
    windows = windows.reshape(-1, 24, 25)
    for lag in (0, 1, 3, 6, 12, 24):
        features[f"lag_{lag}"] = windows[:, :, 24 - lag]
    for hours in (3, 6, 12, 24):
        features[f"mean_{hours}"] = windows[:, :, -hours:].mean(2)
    return features


def _hourly_fit(history, exposure, forecast, gap):
    """Remove each weekday-hour mean before fitting a bounded cooling response."""
    import numpy as np

    def center(values):
        weeks = values.reshape(-1, 7, 24)
        return (weeks - weeks.mean(0)).reshape(-1, 24)

    x, y = center(exposure), center(history)
    slope = np.maximum(0., (x * y).sum(0) / ((x * x).sum(0) + layered.PARAMETERS["ridge"]))
    peers = slice((gap - 1) % 7, None, 7)
    clipped = np.clip(forecast, exposure.min(0), exposure.max(0))
    return np.maximum(0., history[peers].mean(0) + slope * (clipped - exposure[peers].mean(0)))


def cold_weight(temperature, forecast, reference):
    """Only unusually cool forecasts below pooled references can transfer weight."""
    import numpy as np

    history = temperature[:, ACTIVE].mean(1)
    target = forecast[ACTIVE].mean()
    cold = bool(target < np.quantile(history, 0.2))
    gap = reference[ACTIVE].mean() - target
    spread = history.std()
    fraction = np.clip(gap / (2 * spread), 0., 1.) if cold and spread > 0 else 0.
    params = layered.PARAMETERS
    weight = 1 - params["temperature_weight"] - params["weekday_weight"]
    return cold, float(weight * fraction)


def response_plan(window, profiles, curves):
    """Freeze a common study panel. Both forecast dates must be available at cutoff."""
    import numpy as np

    users = {u: window.cities.get(u) for u in curves
             if u == SITE_B or profiles.get(u, {}).get("industry") == "卫生"}
    cities = set(users.values()) - {None}
    dates = [window.end - i * DAY for i in reversed(range(layered.PARAMETERS["daily_days"] + 1))]
    delivery = [window.day - DAY, window.day]
    observed = _hourly_archive(window, cities, set(dates), forecast=False)
    issued = _hourly_archive(window, cities, set(delivery), forecast=True)
    features = {}
    for city in cities:
        if not all(d in observed[city] for d in dates) or not all(d in issued[city] for d in delivery):
            continue
        train = _exposure(np.stack([observed[city][d] for d in dates]))
        future = _exposure(np.stack([issued[city][d] for d in delivery]))
        features[city] = {k: (v, future[k][0]) for k, v in train.items()}

    plan = {}
    for u, city in users.items():
        if city not in features or u not in window.valid:
            continue
        raw = similar_profile.raw_history(window.history, window.valid, u, window.end)
        if not all(d in raw for d in dates[1:]):
            continue
        history = np.array([raw[d] for d in dates[1:]], float)
        if not np.isfinite(history).all() or history.min() < 0:
            continue
        base = np.asarray(curves[u], float)
        group = "site_b" if u == SITE_B else "hospital"
        shifts = {}
        for key, (x, forecast) in features[city].items():
            fit = _hourly_fit(history, x, forecast, (window.day - window.end).days)
            if not base.sum() or not fit.sum():
                fit = base
            shifts[key] = 0.5 * (fit - base)
            if key == RESPONSE_WINDOWS[group]:
                ratio = fit.sum() / base.sum() if base.sum() else 1.
                shifts["level_only"] = 0.5 * (base * ratio - base)
                shifts["shape_only"] = 0.5 * (fit / ratio - base)
        plan[u] = group, shifts
    return plan, sorted(users.keys() - plan.keys())
