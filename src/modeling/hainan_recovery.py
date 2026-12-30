"""Estimate restart before delivery and operation on delivery from settled hours."""

VERSION = "hn_recovery_trial_v1"
WEEKDAY_VERSION = "hn_weekday_operation_trial_v1"
MIN_HOURS = 4
LONG_DAYS = 7
PRIOR_WEIGHT = 4


def episode(on, end):
    """Classify at the observation date, without using the eventual duration."""
    if on[end]:
        return "running", 0
    start = end
    while start and not on[start - 1]:
        start -= 1
    age = end - start + 1
    if age >= LONG_DAYS:
        return "long", age
    if age <= 3 and start >= 56:
        before = on[start - 56 : start]
        same_weekday = before[::7].mean()
        if same_weekday <= 0.25 and before.mean() - same_weekday >= 0.30:
            return "rest", age
    return "short", age


def probabilities(on, gap):
    """Each previous spell contributes at most one fully observed outcome."""
    import numpy as np

    end = len(on) - 1
    if not 1 <= gap <= 14 or len(on) < 42:
        raise ValueError("恢复试算需要至少 42 天连续实绩，交付间隔为 1 至 14 天")
    state, age = episode(on, end)
    if not age:
        return {"state": state, "age_days": age}

    # Match the delivery weekday. The entire outcome window must be settled.
    weekdays = np.arange(end + gap - 7, end + gap - 7 * 13, -7)
    weekdays = weekdays[(weekdays <= end) & (weekdays >= gap)]
    # A spell that started before the sample has no observed start date.
    starts = np.flatnonzero(on[:-1] & ~on[1:]) + 1
    matches = []
    for start in starts:
        t = start + age - 1
        if t + gap <= end and episode(on, t) == (state, age):
            matches.append(t + gap)

    def outcomes(days):
        return np.array(
            [(on[d - gap + 1 : d + 1].any(), on[d]) for d in days], float
        ).reshape(-1, 2)

    prior = outcomes(weekdays).mean(axis=0)
    by_day, on_day = (outcomes(matches).sum(axis=0) + PRIOR_WEIGHT * prior) / (
        len(matches) + PRIOR_WEIGHT
    )
    return {
        "state": state,
        "age_days": age,
        "matched_spells": len(matches),
        "by_delivery": float(by_day),
        "on_delivery": float(on_day),
        "weekday_on_delivery": float(prior[1]),
    }


def _blend(recent, running, base, probability):
    work = recent[running].mean(axis=0)
    rest = recent[~running].mean(axis=0)
    expected = probability * work + (1 - probability) * rest
    return (base + expected) / 2


def trial(history, threshold, gap, baseline, window):
    """Blend a conditional 24-hour mean only for short or recurring interruptions."""
    import numpy as np

    on = (history >= threshold).sum(axis=1) >= MIN_HOURS
    evidence = probabilities(on, gap)
    base = np.asarray(baseline, float)
    curve = base
    recent = history[-window:]
    running = on[-window:]
    if evidence["state"] in ("rest", "short") and base.any() and running.any():
        curve = _blend(recent, running, base, evidence["on_delivery"])
    return {
        "version": VERSION,
        **evidence,
        "changed": not np.array_equal(curve, base),
        "candidate": curve.tolist(),
    }


def weekday_trial(recent, threshold, gap, baseline):
    """Use settled delivery-weekday frequencies and two pooled hourly profiles."""
    import numpy as np

    if len(recent) % 7 or len(recent) < 7 or not 1 <= gap <= 14:
        raise ValueError("星期试算需要完整周实绩，交付间隔为 1 至 14 天")
    running = (recent >= threshold).sum(axis=1) >= MIN_HOURS
    # Each row ends on the settlement weekday. Gaps of 1 and 8 share column 0.
    peers = running.reshape(-1, 7)[:, (gap - 1) % 7]
    p = float(peers.mean())
    base = np.asarray(baseline, float)
    curve = base
    if base.any() and running[-LONG_DAYS:].any() and not running.all():
        curve = _blend(recent, running, base, p)
    return {
        "version": WEEKDAY_VERSION,
        "weeks": len(peers),
        "running_weeks": int(peers.sum()),
        "on_delivery": p,
        "changed": not np.array_equal(curve, base),
        "candidate": curve.tolist(),
    }
