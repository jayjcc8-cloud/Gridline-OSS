"""Estimate the residual breadth at the forecast boundary from conditional historical observations."""

import archive
import balance
import collective
import frames
import labs
import numpy as np
import population as pp
import signals
from data import DAY
from predict_total import Window

TAGS = ("uncorrected", "weekday", "mean_first", "direct", "blend")
METHODS = (
    "joint",
    "seven",
    "expired",
    "seven_expired",
    "clean",
    "clean_gate",
    "old_gate",
    "seven_gate",
    "direct",
    "all_days",
    "by_votes",
    "weekday",
    "weather_agree",
    "blend",
    "prior_clean",
    "combined",
    "point_vote",
    "vote_only",
    "points_all",
    "weather_vote",
    "weather_small",
)


def pool(x, wt, anchor, p):
    values = np.where(wt > 0, x, 0.0)

    def take(v):
        return (v * wt).sum(0)

    mu = take(values)
    exceed = values - p
    clip = np.clip(exceed, -0.25 * anchor, 0.25 * anchor)
    return np.stack(
        [
            take(pp.votes(values, anchor)),
            take(pp.votes(exceed + anchor, anchor)),
            take(clip),
            pp.votes(mu, anchor),
            pp.votes(mu - p + anchor, anchor),
            np.clip(mu - p, -0.25 * anchor, 0.25 * anchor),
        ]
    )


def counterfactual(fr, fit, anchor, elig, p):
    assert fit.stop == frames.freeze_for(fr.day) <= fr.end
    win = Window(fr, fr.fc, fit)
    reg = win.reg & np.array(
        [not signals.is_last(fr.day - int(i) * DAY) for i in win.age]
    )
    valid = (
        win.valid & (win.past.sum(2) >= 0) & (reg & win.same & (win.age <= 42))[:, None]
    )
    assert (valid.sum(0)[elig] >= 3).all()
    above = np.where(elig, anchor, 0.0)
    x = win.past.sum(2)
    amount = (win.x[-1] - win.x[:-1]) @ fit.coeff
    multiplier = 1 + amount.clip(-0.45, 0.45).mean(1)
    values = x * multiplier[:, None]

    def weights(good):
        w = good * win.anchor_weight[:, None]
        w = w / np.maximum(w.sum(0), 1e-10)
        np.testing.assert_allclose(w[:, elig].sum(0), 1, atol=1e-12, rtol=0)
        return w

    cw = weights(valid)
    week = weights(valid & win.dow[:, None])
    full = pool(values, cw, above, p)
    return np.stack(
        [
            pool(x, cw, above, p)[:3],
            pool(values, week, above, p)[:3],
            full[3:],
            full[:3],
        ]
    )


def vote(v, mask):
    assert mask.sum() >= pp.MIN_COHORT
    return np.r_[v[:2, mask].mean(1), v[2, mask].sum()]


def expire_policy(e):
    base = e["moves"][1] * 0.5
    recent = e["streak"][1] > 0
    all_old = e["lost"][1] >= 1 - 1e-9
    week = e["count"] >= 7
    point = e["moves"][-1] * 0.5
    # Separate two mechanisms for the same meter. A persistent candidate has priority.
    point_only = np.where(recent, 0, point)
    return {
        "three": base,
        "expired": base * all_old,
        "seven": base * week,
        "seven_expired": base * week * all_old,
        "isolated": point,
        "clean": point_only,
        "dual": base * week + point_only,
    }


def support(estimate, mask, signals_by_user):
    rest = mask & (abs(signals_by_user) < 1e-8)
    booked = signals_by_user.sum()
    direction = estimate[1, rest].mean() if rest.sum() >= pp.MIN_COHORT else 0.0
    return booked if booked * direction > 0 else 0.0


def moves(fr, m, p, z, e, fit, ignore=None):
    mask = z["eligible"]
    anchor = z["anchor"]
    group = m & mask
    v = expire_policy(e)
    if ignore is not None:
        for key in v:
            v[key] = np.where(ignore, 0.0, v[key])
    vals = dict.fromkeys(METHODS, 0.0)
    for key in ("seven", "expired", "seven_expired", "clean"):
        vals[key] = v[key].sum()
    prev = z["shifts"][collective.METHODS.index("prior")]
    signal, _ = signals.steps(signals.daily(fr), p.sum(1), m)
    vals["prior_clean"] = (
        prev + v["isolated"][(abs(signal) < 1e-8) | (abs(prev) < 1e-8)].sum()
    )
    forecasts = np.zeros((len(TAGS), 3))
    if mask.sum() >= pp.MIN_COHORT:
        all_est = counterfactual(fr, fit, anchor, mask, p.sum(1))
        i = pp.FAMILY.index("weather")
        gap = z["modeled"][i] - z["embedded"][0]
        weather = np.r_[z["modeled"][i, 0], gap[0], gap[1] * anchor[mask].sum()]
        forecasts[:-1] = np.stack([vote(a, mask) for a in all_est])
        forecasts[-1] = 0.5 * (forecasts[-2] + weather)
        if group.sum() >= pp.MIN_COHORT:
            central = all_est[-1]
            u = vote(central, group)
            week = vote(all_est[1], group)
            ref = pp.vector(p.sum(1), anchor, group)
            vol = anchor[group].sum()
            change = z["modeled"][i] - ref
            q = change[0]
            wx = change[1] * vol
            strong = abs(u[1]) >= pp.WIDTH
            same = q * u[1] > 0
            size = 0.25 * u[2]
            vals["direct"] = size if strong else 0.0
            vals["all_days"] = size
            vals["by_votes"] = 0.25 * vol * 0.2 * u[1]
            vals["weekday"] = 0.25 * week[2]
            vals["weather_agree"] = size if same else 0.0
            vals["blend"] = 0.125 * (u[2] + wx)
            vals["clean_gate"] = support(central, group, v["clean"])
            vals["old_gate"] = support(central, group, v["expired"])
            vals["seven_gate"] = support(central, group, v["seven"])
            pts = v["dual"]
            vals["point_vote"] = support(central, group, v["isolated"])
            vals["points_all"] = support(central, group, pts)
            vals["vote_only"] = 0.25 * vol * 0.2 * u[1] if strong else 0.0
            vals["weather_vote"] = 0.25 * vol * 0.2 * q
            vals["weather_small"] = 0.25 * wx
            rest = group & (abs(pts) < 1e-8)
            if rest.sum() >= pp.MIN_COHORT:
                r = vote(central, rest)
                direct = (
                    0.25 * r[2] if abs(r[1]) >= pp.WIDTH and r[1] * r[2] > 0 else 0.0
                )
                confirmed = pts.sum() if r[1] * pts.sum() > 0 else 0.0
                vals["combined"] = direct + confirmed
    assert tuple(vals) == METHODS and np.isfinite(forecasts).all()
    return {"forecasts": forecasts, "shifts": np.array(list(vals.values()))}


def issue(bank):
    collective.receipts.cache_clear()
    fits = balance.train(bank)

    def propose(fr, m, p, alt):
        z = collective.issued("collective", fr, m, p, alt)
        e = collective.issued("expiry", fr, m, p, alt)
        return moves(fr, m, p, z, e, fits[frames.freeze_for(fr.day)])

    labs.issue(bank, "polling", METHODS, propose)


if __name__ == "__main__":
    with archive.workspace():
        issue(frames.load_bank())
