"""Read-only Hainan industrial load study. All hourly amounts are in MWh."""

from datetime import date, datetime

from ..markets import LOCAL
from ..markets.hainan import forecast_load, store
from ..markets.history import curve_issue
from . import hainan_priority, hainan_recovery, similar_base
from .hainan_focus import load_users
from .load_patterns import DAY

VERSION = "hn_site_g_hours_v1"
FOCUS_USERS = load_users()
SITE_G = FOCUS_USERS["样本户G"]
START = date(2026, 7, 1)
SCREEN_END = date(2026, 11, 30)
WINDOW = 42
RECENT = 3
REFERENCE = 28
ENTER, EXIT = 0.70, 0.90
SITE_G_THRESHOLD = 0.60
MAX_LEAD = 3
SCALE_VERSION = "hn_operating_level_trial_v1"
SCALE_REFERENCE = 14
SCALE_CONFIRM = 3
SCALE_MARGIN = 0.15
SITE_G_PARAMETERS = {
    "version": VERSION, "user": SITE_G, "start": START.isoformat(),
    "window": WINDOW, "recent": RECENT, "reference": REFERENCE,
    "enter": ENTER, "exit": EXIT, "threshold": SITE_G_THRESHOLD, "max_lead": MAX_LEAD,
}


class HistoryUnavailable(ValueError):
    """An optional industrial correction cannot be estimated from this revision."""


def _history(rows):
    import numpy as np

    data = np.asarray(rows, float)
    if data.ndim != 2 or data.shape[1] != 24 or len(data) < WINDOW:
        raise HistoryUnavailable("需要至少 42 天连续的 24 段实绩")
    if not np.isfinite(data).all() or (data < 0).any():
        raise HistoryUnavailable("分时电量缺失或无效")
    return data


def levels(rows):
    """Fit two hourly levels on the 42 days ending at the screening cutoff."""
    import numpy as np

    data = _history(rows)[-WINDOW:]
    x = np.sort(data.ravel())
    # At a fixed split the two means minimize within-group squared error.
    k = np.flatnonzero(np.diff(x) > 0) + 1
    if not len(k):
        return None
    sums = x.cumsum()[k - 1]
    between = (sums - k * x.mean()) ** 2 * len(x) / (k * (len(x) - k))
    split = k[between.argmax()]
    threshold = (x[:split].mean() + x[split:].mean()) / 2
    high = data >= threshold
    floor, running = np.median(data[~high]), np.median(data[high])
    p10, p50, p90 = np.percentile(high.sum(axis=1), [10, 50, 90])
    explained = between.max() / ((x - x.mean()) ** 2).sum()
    daily_mean = data.sum(axis=1).mean()
    return {
        "daily_mean": float(daily_mean),
        "threshold": float(threshold),
        "floor": float(floor),
        "running": float(running),
        "hours": [float(p10), float(p50), float(p90)],
        "explained": float(explained),
        "selected": bool(
            daily_mean >= 1
            and 0.10 <= high.mean() <= 0.90
            and running >= 3 * floor
            and explained >= 0.75
            and p90 - p10 >= 6
        ),
    }


def reduced(data):
    """Replay hysteresis from the same start, including days before the shape window."""
    import numpy as np

    daily = data.sum(axis=1)
    windows = np.lib.stride_tricks.sliding_window_view(daily, REFERENCE + RECENT)
    typical = np.median(windows[:, :REFERENCE], axis=1)
    recent = windows[:, -RECENT:].mean(axis=1)
    ratio = np.divide(recent, typical, out=np.full_like(recent, np.inf), where=typical > 0)
    decisive = ratio[(ratio <= ENTER) | (ratio >= EXIT)]
    return bool(len(decisive) and decisive[-1] <= ENTER)


def run_curve(data, threshold):
    """Distribute median recent run hours by historical clock-hour frequency."""
    import numpy as np

    history = data[-WINDOW:]
    recent = history[-RECENT:]
    low = recent[recent < threshold]
    if not low.size:
        return recent.mean(axis=0)
    floor = np.median(low)
    high = history >= threshold
    if not high.any():
        return np.full(24, floor)
    hours = np.median(high[-RECENT:].sum(axis=1))
    extra = hours * (np.median(history[high]) - floor)
    return floor + extra * high.sum(axis=0) / high.sum()


def predict(rows, baseline, lead, *, threshold=SITE_G_THRESHOLD):
    """An unselected user has no threshold and keeps the workbench forecast."""
    import numpy as np

    data = _history(rows)
    base = np.asarray(baseline, float)
    if base.shape != (24,) or not np.isfinite(base).all() or (base < 0).any():
        raise ValueError("工作台预测缺失或无效")
    if not 1 <= lead <= 7 or (
        threshold is not None and (not np.isfinite(threshold) or threshold <= 0)
    ):
        raise ValueError("提前天数或运行阈值无效")
    alarm = reduced(data)
    apply = threshold is not None and alarm and lead <= MAX_LEAD and base.any()
    curve = run_curve(data, threshold) if apply else base
    # A median of zero is insufficient evidence for a shutdown.
    if not curve.any() and data[-RECENT:].any():
        curve = base
    return {
        "reduced": alarm,
        "changed": not np.array_equal(curve, base),
        "workbench": base.tolist(),
        "candidate": curve.tolist(),
    }


def _level_evidence(history, running, end):
    """Ignore restarts and weekend shifts when checking for a sustained change."""
    import numpy as np

    age = np.arange(len(history) - 1, -1, -1)
    weekday = (end.weekday() - age) % 7 < 5
    regular = np.flatnonzero(weekday & running & np.r_[False, running[:-1]])
    if len(regular) < SCALE_REFERENCE + SCALE_CONFIRM:
        return {"signal": "insufficient"}
    recent = regular[-SCALE_CONFIRM:]
    if weekday[recent[0] :].sum() > 7:
        return {"signal": "stale"}
    prior = regular[-SCALE_REFERENCE - SCALE_CONFIRM : -SCALE_CONFIRM]
    reference = np.median(history[prior].sum(axis=1))
    amounts = history[recent].sum(axis=1)
    signal = "stable"
    if (amounts <= reference * (1 - SCALE_MARGIN)).all():
        signal = "down"
    elif (amounts >= reference * (1 + SCALE_MARGIN)).all():
        signal = "up"

    # A parallel shift of the entire curve can mimic a change in production.
    # Use 00:00–06:00 only as a diagnostic, never as metered equipment load.
    def components(days):
        curves = history[days]
        floor = np.median(curves[:, :6], axis=1) * 24
        return {
            "night_equivalent_mwh": float(np.median(floor)),
            "above_night_mwh": float(np.median(curves.sum(axis=1) - floor)),
        }

    return {
        "signal": signal,
        "dates": [end - int(age[i]) * DAY for i in recent],
        "daily_mwh": amounts.tolist(),
        "reference_mwh": float(reference),
        "recent_mwh": float(np.median(amounts)),
        "reference_components": components(prior),
        "recent_components": components(recent),
    }


def scale_trial(history, threshold, end, baseline, probability):
    """Separate operating probability, daily level and equal-day hourly shares."""
    import numpy as np

    running = (history >= threshold).sum(axis=1) >= hainan_recovery.MIN_HOURS
    active = running[-WINDOW:]
    base = np.asarray(baseline, float)
    result = {"version": SCALE_VERSION, "on_delivery": probability}
    if not base.any() or active.all() or not active[-hainan_recovery.LONG_DAYS:].any():
        return dict(result, signal="skipped", changed=False, candidate=base.tolist())

    recent = history[-WINDOW:]
    work = recent[active]
    totals = work.sum(axis=1)
    shares = (work / totals[:, None]).mean(axis=0)
    rest = recent[~active].mean(axis=0)
    evidence = _level_evidence(history, running, end)
    usual = float(totals.mean())
    level = evidence["recent_mwh"] if evidence["signal"] in ("down", "up") else usual
    expected = probability * level * shares + (1 - probability) * rest
    curve = (base + expected) / 2
    return {
        **result,
        **evidence,
        "usual_mwh": usual,
        "operating_mwh": level,
        "operating_shares": shares.tolist(),
        "changed": not np.array_equal(base, curve),
        "candidate": curve.tolist(),
    }


def pin_earlier_batches(conn, batch, *, frozen=None):
    """Keep the part of the industrial history preceding the shared reference window."""
    origin = batch["origin"]
    last = date.fromisoformat(origin["day"]) - (similar_base.WINDOW + 1) * DAY
    if frozen is not None:
        earlier = frozen.get("run_hour_batches", {})
        forecast_load.validate_selection(earlier, START, last)
    elif last >= START:
        earlier = forecast_load.batches(conn, START, datetime.fromisoformat(origin["cutoff"]),
                                        origin["input_revision"], last=last)
    else:
        return
    if earlier:
        batch["run_hour_batches"] = earlier


def settled_history(conn, user, revision, end, start=START, *, cutoff=None, pinned_batches=None):
    if cutoff is not None:
        if cutoff.utcoffset() is None or end >= cutoff.astimezone(LOCAL).date():
            raise ValueError("运行小时历史只能使用截止前已结束的业务日")
        if pinned_batches is None:
            pinned_batches = forecast_load.batches(conn, start, cutoff, revision, last=end)
    elif pinned_batches:
        raise ValueError("冻结逐户批次需要资料截止时间")
    rows = store._user_days(
        conn, end, revision, start_date=start, user_code=user
    )
    if pinned_batches:
        selected = {d: key for d, key in pinned_batches.items() if start <= date.fromisoformat(d) <= end}
        history = {user: {r["reading_date"]: r for r in rows}}
        forecast_load.apply(history, forecast_load.readings(conn, selected, cutoff, [user]))
        rows = [history[user][d] for d in sorted(history[user])]
    if len(rows) != (end - start).days + 1 or any(
        row["reading_date"] != start + i * DAY or curve_issue(row, 24)
        for i, row in enumerate(rows)
    ):
        raise HistoryUnavailable("该户结算不连续或不完整")
    return _history([row["amounts"] for row in rows])


def batch_history(conn, batch, user, start=START):
    """Use the two disjoint archived selections. An absent selection means settlement only."""
    origin = batch["origin"]
    if user in origin.get("history_start", {}):
        raise HistoryUnavailable("合同主体变化或待核，不沿用原主体运行小时参数")
    cutoff = datetime.fromisoformat(origin["cutoff"])
    boundary = date.fromisoformat(origin["day"]) - similar_base.WINDOW * DAY
    earlier = batch.get("run_hour_batches", {})
    recent = origin.get("user_hourly_batches", {})
    forecast_load.validate_selection(earlier, START, boundary - DAY)
    forecast_load.validate_selection(recent, boundary, cutoff.astimezone(LOCAL).date() - DAY)
    return settled_history(conn, user, origin["input_revision"], date.fromisoformat(batch["load_through"]),
                           start, cutoff=cutoff, pinned_batches={**earlier, **recent})


def compare(conn, batch, user):
    if batch["market"] != "hainan":
        raise ValueError("需要有效的海南重点户冻结批次")
    day, cutoff, end = hainan_priority.batch_window(batch)
    baseline = batch["curves"]["workbench"].get(user)
    if baseline is None:
        raise ValueError("批次中没有该户工作台预测")
    history = batch_history(conn, batch, user)
    lead = (day - cutoff.date()).days
    profile = None
    threshold = SITE_G_THRESHOLD
    if user != SITE_G:
        if end < SCREEN_END:
            raise ValueError("其他用户的运行分层需要截至 2026-11-30 的实绩")
        profile = levels(history[: (SCREEN_END - START).days + 1])
        threshold = profile["threshold"] if profile and profile["selected"] else None
    result = {
        "version": VERSION if user == SITE_G else "hn_industrial_hours_trial_v1",
        "user": user,
        "profile": profile,
        "threshold": threshold,
        "day": day,
        "cutoff": cutoff,
        "through": end,
        "lead_days": lead,
        "gap_days": (day - end).days,
        **predict(history, baseline, lead, threshold=threshold),
    }
    # Keep the frozen SiteG model and the original transfer experiment intact.
    if user != SITE_G and threshold is not None and result["gap_days"] <= 14:
        result["recovery"] = hainan_recovery.trial(
            history, threshold, result["gap_days"], baseline, WINDOW
        )
        result["weekday"] = hainan_recovery.weekday_trial(
            history[-WINDOW:], threshold, result["gap_days"], baseline
        )
        result["scale"] = scale_trial(
            history, threshold, end, baseline, result["weekday"]["on_delivery"]
        )
    return result


def site_g_overlay(conn, batch, lead):
    """Preserve V2, including its ranking, unless the frozen SiteG rule actually fires."""
    curves = batch["curves"]["priority"].copy()
    replacement, reason = site_g_candidate(conn, batch, lead)
    if replacement is not None:
        curves[SITE_G] = replacement
    return curves, reason


def site_g_candidate(conn, batch, lead):
    """Return the running-hours replacement independently of research baselines."""
    if lead > MAX_LEAD:
        return None, "超出修正提前量"
    base = batch["curves"]["workbench"].get(SITE_G)
    if base is None:
        return None, "无该户预测"
    if not any(map(float, base)):
        return None, "保留零预测"
    try:
        trial = compare(conn, batch, SITE_G)
    except HistoryUnavailable as exc:
        return None, str(exc)
    if not trial["changed"]:
        return None, "减载未触发" if not trial["reduced"] else "保留原曲线"
    return [format(x, ".12f") for x in trial["candidate"]], "减载修正"
