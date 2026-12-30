"""Read-only account shape study. No fitted parameters or changes to frozen batches."""

from datetime import date

from . import hainan_hourly, hainan_priority
from .load_patterns import DAY

MIN_SHARE = 0.05
MIN_CHANGE = 0.05
CONFIRM_DAYS = 6


def _stability(days):
    """Typical fraction of daily energy that must move to match its week's shape."""
    import numpy as np

    weeks = days.reshape(5, 7, 24)
    daily = weeks / weeks.sum(axis=2, keepdims=True)
    weekly = weeks.sum(axis=1, keepdims=True)
    weekly /= weekly.sum(axis=2, keepdims=True)
    distance = np.abs(daily - weekly).sum(axis=2) / 2
    spread = np.median(distance, axis=1)
    typical, current = float(np.median(spread[:4])), float(spread[-1])
    weight = typical / current if current > max(typical, 1e-12) else 1.0
    return {"prior_spread": typical, "recent_spread": current, "weight": weight}


def _ev_profiles(month, weighted, week, summer):
    """Keep each account's 28-day band totals. All adjacent pairs start on even hours."""
    import numpy as np

    # Valley, flat, peak. In summer the two parts of the flat band are disjoint.
    hours = np.r_[2:10, 0:2, 10:24] if summer else np.arange(24)

    def distribute(totals, shape, fallback):
        mass = shape.sum(axis=-1, keepdims=True)
        return np.divide(shape * totals, mass, out=fallback.copy(), where=mass > 0)

    historical = month[:, hours].reshape(-1, 3, 8)
    totals = historical.sum(axis=-1, keepdims=True)
    confirmed = distribute(totals, weighted[:, hours].reshape(historical.shape), historical)
    recent = distribute(totals, week[:, hours].reshape(historical.shape), historical)
    pairs = recent.reshape(-1, 12, 2)
    two_hour = distribute(
        pairs.sum(axis=-1, keepdims=True), confirmed.reshape(pairs.shape), pairs
    )
    restore = np.argsort(hours)
    return {
        name: curve.reshape(-1, 24)[:, restore]
        for name, curve in (
            ("confirmed", confirmed),
            ("recent", recent),
            ("two_hour", two_hour),
        )
    }


def predict(baseline, history, accounts, *, ev_summer=None):
    """Compare five weeks in chronological order. All shares use measured energy."""
    import numpy as np

    base = np.asarray(baseline, float)
    if base.shape != (24,) or not np.isfinite(base).all() or (base < 0).any():
        raise ValueError("需要完整非负的工作台预测")
    history = np.asarray(history, float)
    if (
        history.shape != (35, len(accounts), 24)
        or not np.isfinite(history).all()
        or (history < 0).any()
    ):
        raise ValueError("需要连续 35 天的完整户号电量")
    month = history[-28:].sum(axis=0)
    total = month.sum()
    if total <= 0:
        raise ValueError("近期没有可计算占比的电量")
    adjusted = month.copy()
    weighted = month.copy()
    stability = {}
    signals = []
    for i, account in enumerate(accounts):
        energy = month[i].sum()
        days = history[:, i, :]
        if energy < MIN_SHARE * total or (days.sum(axis=1) <= 0).any():
            continue
        # The preceding four weeks align with each day of the evaluation week.
        weeks = days.reshape(5, 7, 6, 4).sum(axis=-1)
        prior, recent = weeks[:4].sum(axis=0), weeks[-1]
        diff = recent / recent.sum(axis=1, keepdims=True) - prior / prior.sum(
            axis=1, keepdims=True
        )
        changed = False
        for sign in (1, -1):
            counts = (sign * diff >= MIN_CHANGE - 1e-12).sum(axis=0)
            for block in np.flatnonzero(counts >= CONFIRM_DAYS):
                changed = True
                signals.append(
                    {
                        "account": account,
                        "hour": 4 * int(block),
                        "direction": "up" if sign == 1 else "down",
                        "days": int(counts[block]),
                    }
                )
        if changed:
            week = days[-7:].sum(axis=0)
            adjusted[i] = energy * week / week.sum()
            evidence = _stability(days)
            stability[account] = evidence
            weighted[i] += evidence["weight"] * (adjusted[i] - month[i])

    def blend(profile):
        return (base + base.sum() * profile.sum(axis=0) / total) / 2

    regular, shifted, candidate = blend(month), blend(adjusted), blend(weighted)
    result = {
        "signals": signals,
        "stability": stability,
        "regular": regular.tolist(),
        "shifted": shifted.tolist(),
        "delta": (shifted - regular).tolist(),
        "weighted": candidate.tolist(),
        "weighted_delta": (candidate - regular).tolist(),
    }
    if ev_summer is not None:
        profiles = _ev_profiles(month, weighted, history[-7:].sum(axis=0), ev_summer)
        curves = {name: blend(profile) for name, profile in profiles.items()}
        curves["half_step"] = (curves["confirmed"] + curves["two_hour"]) / 2
        result["ev_bands"] = {name: curve.tolist() for name, curve in curves.items()}
    return result


def compare(conn, batch, user, *, ev_bands=False):
    day, cutoff, end = hainan_priority.batch_window(batch)
    summer = None
    if ev_bands:
        summer = 4 <= day.month <= 9
        season_start = date(day.year - (day.month < 4), 4 if summer else 10, 1)
        if end - 34 * DAY < season_start:
            raise ValueError("充换电分时试算要求 35 天实绩与交付日处于同一电价季节")
    baseline = batch["curves"]["workbench"].get(user)
    if baseline is None:
        raise ValueError("该户没有工作台预测")
    meters, totals = hainan_hourly.history_rows(
        conn, user, batch["origin"]["input_revision"], end, end - 34 * DAY
    )
    accounts = sorted(meters.get(end, {}))
    history = hainan_hourly.account_window(meters, totals, end, 35, accounts)
    return {
        "day": day,
        "cutoff": cutoff,
        "through": end,
        "lead_days": (day - cutoff.date()).days,
        "gap_days": (day - end).days,
        "user": user,
        **predict(baseline, history, accounts, ev_summer=summer),
    }
