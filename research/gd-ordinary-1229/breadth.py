"""Use only the issue-time comparison with matched past weekdays to confirm a change."""

import balance
import basis
import frames
import numpy as np
import signals
import trial
from data import DAY
from predict_total import Window
from separate import budget

METHODS = (
    "joint",
    "aligned",
    "lag_breadth",
    "weekday_breadth",
    "weekday_sum",
    "agreement",
    "two_signals",
    "ex_max",
    "guard_skip",
    "weekday_level",
    "robust_level",
    "level_step",
    "latest",
)


def weekday_estimate(win, p, rest, last_only=False):
    # Compare the same weekday and same day type only. Re-use the trained aggregate weather contrast.
    idx = np.flatnonzero(win.dow & win.same & win.reg & (win.age <= 21))
    if last_only:
        idx = idx[-1:]
    if not len(idx) or not rest.any():
        return 0.0, 0.0, 0.0
    ds = win.age[idx]
    obs = win.valid[idx]
    multiplier = (win.x[-1] - win.x[idx]) @ win.fit.coeff
    multiplier = 1 + multiplier.clip(-0.45, 0.45).mean(1)
    hist = np.nansum(win.past[idx], 2) * multiplier[:, None]
    w = obs * np.where(ds == ds[-1], 2.0, 1.0)[:, None]
    smooth = (w * hist).sum(0) / np.maximum(w.sum(0), 1.0)
    use = rest & (w.sum(0) > 0) & (p > 1e-6)
    if p[use].sum() < 0.8 * p[rest].sum() or use.sum() < 0.75 * rest.sum():
        return 0.0, 0.0, 0.0
    gap = smooth[use] - p[use]
    rate = gap / np.maximum(0.1, p[use])
    return (
        float(np.median(rate)),
        float(gap.sum()),
        float((rate.clip(-0.25, 0.25) * p[use]).sum()),
    )


def propose(fr, m, pred, ledger, fit, ignore_signal=()):
    assert fit.stop == frames.freeze_for(fr.day) <= fr.end
    win = Window(fr, fr.fc, fit)
    win.reg &= np.array([not signals.is_last(fr.day - int(a) * DAY) for a in win.age])
    p = pred.sum(1)
    past, used = ledger.update(fr, p)
    change, _ = signals.steps(signals.daily(fr), p, m)
    if len(ignore_signal):
        change[np.isin(fr.ids, ignore_signal)] = 0.0
    rest = m & (abs(change * 0.5) <= 1e-8)
    step = change.sum() * 0.5
    rest_gap = np.nansum(past[rest])
    available = rest & np.isfinite(past) & (p > 1e-6)
    earlier = (
        np.median(past[available] / np.maximum(p[available], 0.1))
        if available.sum() > 0.75 * rest.sum()
        else 0.0
    )
    rate, amount, robust = weekday_estimate(win, p, rest)
    recent = weekday_estimate(win, p, rest, True)[0]
    agree = rest_gap * step > 0
    broad = rate * step > 0
    lagged = earlier * step > 0
    support = int(agree) + int(broad) + int(lagged) >= 2
    skip = budget(win, m, fr.base.sum(1)) - p[m].sum()
    moves = {
        "joint": 0.0,
        "aligned": step * agree,
        "lag_breadth": step * lagged,
        "weekday_breadth": step * broad,
        "weekday_sum": step * (amount * step > 0),
        "agreement": step * agree * broad,
        "two_signals": step * support,
        "ex_max": (step - change[np.argmax(abs(change))] * 0.5) * agree,
        "guard_skip": step * agree + skip,
        "weekday_level": amount * 0.25,
        "robust_level": robust * 0.25,
        "level_step": robust * 0.25 + step,
        "latest": step * (recent * step > 0),
    }
    assert tuple(moves) == METHODS
    return (
        np.array(list(moves.values())),
        {"features": np.array([step, rest_gap, earlier, rate, amount, robust, recent])},
        used,
    )


def run():
    with basis.workspace():
        bank = frames.load_bank()
        fits = balance.train(bank)
        trial.issue(
            bank,
            "breadth",
            METHODS,
            lambda fr, m, p, ledger: propose(
                fr, m, p, ledger, fits[frames.freeze_for(fr.day)]
            ),
        )
        raw, fixed = basis.labels()
        trial.evaluate(bank, raw, fixed, "breadth", METHODS)
        for key in trial.KEYS:
            for rec in basis.read(basis.WORK / "balance" / "issued.json")["records"][
                key
            ]:
                name = rec["day"] + ".npz"
                old = frames.load_npz(basis.WORK / "balance" / key / name)
                new = frames.load_npz(basis.WORK / "breadth" / key / name)
                before = old["levels"][balance.METHODS.index("aligned")]
                after = new["levels"][METHODS.index("aligned")]
                assert abs(before - after) < 1e-12


if __name__ == "__main__":
    run()
