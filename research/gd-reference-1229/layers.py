"""Disjoint sources of portfolio changes. Frozen forecasts only, no settlement data here."""

import archive
import collective
import expiry
import frames
import labs
import numpy as np
import polling
import population as pp
import signals
from inputs_local import read
from weights_view import evidence

METHODS = (
    "joint",
    "prior",
    "point",
    "breadth",
    "clean_prior",
    "primary",
    "point_breadth",
    "step_breadth",
    "old_breadth",
    "replace",
    "replace_only",
    "replace_clean",
    "raw_sum",
    "fixed_scale",
    "constant",
    "weather_alone",
    "strong",
    "trim",
    "without_step",
    "no_weather",
    "unchanged",
    "shrink",
    "wide",
    "quiet",
    "independent",
)
PARTS = (
    "step",
    "clean",
    "weather",
    "rest_size",
    "modeled",
    "embedded",
    "rate",
    "fraction",
    "reselected",
    "old_share",
    "steps",
    "affected",
    "residual",
)


def replacement(fr, m, move, days, alt=False):
    null = np.zeros_like(move)
    if not (abs(move) > 1e-8).any():
        return null, null
    view = evidence(fr, m, alt)
    active = abs(move) > 1e-8
    info = expiry.Alert(
        np.where(active, days, 0), np.sign(move), np.ones_like(move), days
    )
    updated, share, _ = expiry.renew(view, info, "same")
    assert np.all(updated * move >= 0)
    return updated * 0.5, share


def parts(fr, m, p, zc, ze, alt=False, omit=None, refresh=True):
    signal, length = signals.steps(signals.daily(fr), p.sum(1), m)
    point = ze["moves"][-1] * 0.5
    if omit is not None:
        signal[omit] = 0.0
        point = np.where(omit, 0.0, point)
    raw = signal * 0.5
    prior_rate = float(zc["previous"])
    conf = raw if raw.sum() * prior_rate > 0 else np.zeros_like(raw)
    if omit is None:
        old = float(zc["shifts"][collective.METHODS.index("prior")])
        assert abs(conf.sum() - old) < 1e-8
    clean = np.where(abs(conf) > 1e-8, 0.0, point)
    assert not np.any(clean * conf)
    if refresh:
        other, share = replacement(fr, m, conf, length, alt)
    else:
        other = share = np.zeros_like(conf)
    return conf, clean, point, other, share


def calc(fr, m, p, zc, ze, ratio, alt=False, omit=None, refresh=True):
    step, clean, point, other, share = parts(fr, m, p, zc, ze, alt, omit, refresh)
    q = p.sum(1)
    group = m & zc["eligible"]
    y = zc["modeled"][pp.FAMILY.index("weather"), 0]
    a = zc["anchor"]
    size = group & (abs(step) < 1e-8) & (abs(clean) < 1e-8)
    assert 0.15 < ratio < 0.25

    def changed(v):
        return group & (abs(v) < 1e-8)

    if omit is not None:
        group = group & ~omit
        size = size & ~omit

    def amount(mask, scale=ratio, wx=y, base=True):
        if mask.sum() < pp.MIN_COHORT:
            return 0.0, 0.0, 0.0
        b = pp.votes(q[mask], a[mask]).mean() if base else 0.0
        den = a[mask].sum()
        return 0.25 * scale * (wx - b) * den, b, den

    all_weather = amount(group)[0]
    direct, rate, volume = amount(size)
    prior = step.sum()
    t = prior + clean.sum()
    only_point = point.sum() + amount(changed(point))[0]
    only_step = prior + amount(changed(step))[0]
    old_group = np.where(share > 1e-9, step, 0.0)
    old_points = np.where(abs(old_group) > 1e-8, 0.0, point)
    converted = other + np.where(abs(other) > 1e-8, 0.0, point)
    shift = t + direct
    fixed = amount(size, scale=0.20)[0]
    slope = amount(size, wx=0.0)[0]
    wx = amount(size, base=False)[0]
    guard = abs(y - rate) >= pp.WIDTH
    assert abs(slope + wx - direct) < 1e-8 and not np.any(
        size & ((abs(step) > 1e-8) | (abs(clean) > 1e-8))
    )
    out = {
        "joint": 0.0,
        "prior": prior,
        "point": point.sum(),
        "breadth": all_weather,
        "clean_prior": t,
        "primary": shift,
        "point_breadth": only_point,
        "step_breadth": only_step,
        "old_breadth": (old_group + old_points).sum()
        + amount(changed(old_group + old_points))[0],
        "replace": converted.sum() + amount(changed(converted))[0],
        "replace_only": other.sum(),
        "replace_clean": converted.sum(),
        "raw_sum": t + all_weather,
        "fixed_scale": t + fixed,
        "constant": amount(group, scale=0.2)[0],
        "weather_alone": wx,
        "strong": t + direct * guard,
        "trim": t + amount(size & zc["small"])[0],
        "without_step": clean.sum() + direct,
        "no_weather": t + slope,
        "unchanged": t + wx,
        "shrink": slope,
        "wide": t + direct * 2,
        "quiet": t + direct * 0.5,
        "independent": direct,
    }
    info = [
        prior,
        clean.sum(),
        direct,
        volume,
        y,
        rate,
        ratio,
        group.sum(),
        other.sum(),
        np.sum(share),
        (abs(step) > 1e-8).sum(),
        (abs(clean) > 1e-8).sum(),
        size.sum(),
    ]
    assert tuple(out) == METHODS and len(info) == len(PARTS)
    return {"shifts": np.array(list(out.values())), "parts": np.array(info)}


def scale_table():
    records = read(archive.WORK / "collective" / "fit.json")
    for k, s in records.items():
        assert s["last"] <= s["stop"] and k == str(s["stop"]) + "-" + str(s["lag"])
    return {(s["stop"], s["lag"]): s["scale"] for s in records.values()}


def scale_for(fr, scales):
    stop = frames.freeze_for(fr.day)
    assert stop <= fr.end
    return scales[str(stop), (fr.day - fr.end).days]


def issue(bank):
    collective.receipts.cache_clear()
    scales = scale_table()

    def propose(fr, m, p, alt):
        z = collective.issued("collective", fr, m, p, alt)
        e = collective.issued("expiry", fr, m, p, alt)
        prior = collective.issued("polling", fr, m, p, alt)
        out = calc(fr, m, p, z, e, scale_for(fr, scales), alt)
        for name, before in (
            ("clean_prior", "prior_clean"),
            ("constant", "weather_vote"),
        ):
            assert (
                abs(
                    out["shifts"][METHODS.index(name)]
                    - prior["shifts"][polling.METHODS.index(before)]
                )
                < 1e-7
            )
        return out

    labs.issue(bank, "layers", METHODS, propose)


if __name__ == "__main__":
    with archive.workspace():
        issue(frames.load_bank())
