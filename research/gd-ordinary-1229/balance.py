"""Test whether incumbent forecasts for the rest of the portfolio offset a genuine step."""

import basis
import frames
import normal
import numpy as np
import signals
import trial
from data import DAY, FIRST, STOP, check, reader
from predict_total import Window
from response import Difference
from separate import budget

METHODS = (
    "joint",
    "rest_lag",
    "rest_only",
    "aligned",
    "week",
    "separate",
    "skip_end",
    "skip_split",
    "pair_lag",
    "pair_rise",
    "both_lag",
)


def train(bank):
    # Fit each date range without ever supplying samples beyond the specified training stop.
    with reader() as conn:
        check(conn)
        _, revised, proof = normal.plan(bank, conn)
        assert proof == basis.read(basis.PRIOR)["source"]
    result = {}
    audit = basis.read(basis.RESULT / "frozen.json")
    for i, (_, _, end) in enumerate(frames.FOLDS):
        n = (end - FIRST).days + 1
        x = revised if end == STOP else bank["loads"]
        fit = Difference(x[:n], bank["weather"][:n], end)
        ref = (
            audit["fit"][i] if end != STOP else basis.read(basis.PRIOR)["trace"]["fit"]
        )
        assert fit.record == ref
        result[end] = fit
    return result


def adjust(fr, m, pred, ledger, fit):
    assert fit.stop == frames.freeze_for(fr.day) <= fr.end
    p = pred.sum(1)
    x = signals.daily(fr)
    raw = fr.base.sum(1)
    past, used = ledger.update(fr, p)
    change, days = signals.steps(x, p, m)
    last = np.nan_to_num(past) * m * 0.5
    s = change * 0.5
    pick = abs(s) > 1e-8
    assert not (pick & ~m).any()
    other = last[~pick].sum()
    result = {
        "joint": 0.0,
        "rest_lag": other + s.sum(),
        "rest_only": other,
        "aligned": s.sum() if other * s.sum() > 0 else 0.0,
        "week": s[days >= 7].sum(),
    }
    win = Window(fr, fr.fc, fit)
    original = budget(win, m, raw)
    assert (
        abs(np.clip(original, raw[m].sum() * 0.94, raw[m].sum() * 1.06) - p[m].sum())
        < 1e-7
    )

    def recombine():
        z = budget(win, m & ~pick, raw)
        return z - p[m & ~pick].sum() + s.sum()

    result["separate"] = recombine()
    win.reg &= np.array([not signals.is_last(fr.day - int(a) * DAY) for a in win.age])
    result["skip_end"] = budget(win, m, raw) - p[m].sum()
    result["skip_split"] = recombine()
    jump = signals.statistics(x)["rise"]
    for tag, r, move in (
        ("pair_lag", past, last),
        ("pair_rise", jump, 0.5 * m * np.nan_to_num(np.median(x[:, :3], 1) - p)),
    ):
        use = signals.rank(r) | signals.rank(-r)
        result[tag] = move[use].sum()
    result["both_lag"] = last.sum() + s.sum()
    assert tuple(result) == METHODS
    return np.array(list(result.values())), {"other": np.array(other)}, used


def run():
    with basis.workspace():
        bank = frames.load_bank()
        fits = train(bank)

        def policy(fr, m, p, ledger):
            return adjust(fr, m, p, ledger, fits[frames.freeze_for(fr.day)])

        trial.issue(bank, "balance", METHODS, policy)
        raw, fixed = basis.labels()
        trial.evaluate(bank, raw, fixed, "balance", METHODS)


if __name__ == "__main__":
    run()
