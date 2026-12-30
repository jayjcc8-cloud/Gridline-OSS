"""Estimate incremental change using the issued weekday and one-day predictions only."""

import archive
import basis
import collective
import cool
import frames
import guard
import labs
import numpy as np
import population as pp
import relative
import signals
from data import DAY, digest, pack, save

BASE = ("joint", "references", "primary", "hour", "hour_blend")
TESTS = ("shrink", "stop", "mix_opposed", "mean", "smaller", "agree_add", "add", "same")
METHODS = (*BASE, *TESTS)
INDEX = METHODS.index("hour_blend")


def choices(weekday, change, valid, same):
    if not valid:
        return np.repeat(weekday, len(TESTS))
    opposite = weekday * change < 0
    agree = weekday * change > 0
    middle = (weekday + change) / 2
    return np.array(
        [
            weekday * 0.5 if opposite else weekday,
            0.0 if opposite else weekday,
            middle if opposite else weekday,
            middle,
            change if agree and abs(change) < abs(weekday) else weekday,
            weekday + 0.5 * change * agree,
            weekday + 0.5 * change,
            weekday + 0.5 * change * same,
        ]
    )


def prior(fr, m, p, alt):
    z = collective.issued("collective", fr, m, p, alt)
    valid = z["eligible"]
    return relative.Prior(
        fr.day, fr.t, fr.ids[valid], m[valid], z["anchor"][valid], p[valid].sum(1)
    )


def previous_effect(fr, m, p, old, wx, n):
    z = collective.issued("collective", fr, m, p)
    i, j = relative.common(old, fr, z)
    assert len(i) == n and old.day > fr.end
    prev = pp.votes(p[j].sum(1), old.amount[i])
    size, impact, _ = relative.contribution(fr, m, p, False, old, i, j, prev, wx, z)
    return size, impact


def proposed(fr, m, p, alt, *, other=None):
    day = collective.issued("relative", fr, m, p, alt)
    level = collective.issued("cool", fr, m, p, alt)
    ref = collective.issued("guard", fr, m, p, alt)["shifts"][
        guard.METHODS.index("references")
    ]
    main = level["shifts"][[cool.METHODS.index(k) for k in BASE[2:]]]
    base = float(main[-1] - ref)
    same = bool(day["pair"][0] == day["pair"][1])
    n = int(day["n_active"])
    delta = float(day["amount"])
    if other is not None:
        assert (
            not alt
            and other.day + DAY == fr.day
            and fr.day.day == 24
            and day["available"]
        )
        n, delta = previous_effect(
            fr, m, p, other, day["pred"][relative.TESTS.index("weather")], day["n"]
        )
    valid = bool(day["available"] and n >= pp.MIN_COHORT)
    if not valid:
        assert delta == 0.0
    chosen = choices(base, delta, valid, same)
    shifts = np.r_[0.0, ref, main, ref + chosen]
    if other is None:
        assert (
            abs(day["shifts"][relative.METHODS.index("half")] - main[1] - 0.5 * delta)
            < 1e-8
        )
    equal = abs(chosen - base) < 1e-12
    shifts[len(BASE) :][equal] = main[-1]
    assert not signals.is_last(fr.day) or not valid
    return {
        "shifts": shifts,
        "evidence": np.array([base, delta]),
        "same": np.array(same),
        "valid": np.array(valid),
        "support": np.array(n),
    }


def run():
    with archive.workspace():
        bank = frames.load_bank()
        labs.issue(bank, "overlap", METHODS, proposed)
        # On the 24th let the prior prediction for the 23rd use the earlier receipt, too.
        a, m, p, _ = labs.alternate("relative")
        old = prior(a, m, p, True)
        previous, current = [
            t[:3] for t in basis.december() if t[0].day.day in (23, 24)
        ]
        fr, m, p = current
        expected = collective.issued("overlap", fr, m, p)
        same = proposed(fr, m, p, False, other=prior(*previous, False))
        for key, val in same.items():
            np.testing.assert_array_equal(val, expected[key])
        extra = proposed(fr, m, p, False, other=old)
        extra["levels"] = signals.apply_level(fr, m, p, extra["shifts"])
        path = archive.WORK / "overlap"
        pack(path / "next.npz", **extra)
        save(
            path / "next.json",
            {
                "inputs": fr.signature(),
                "prior": a.signature(),
                "digest": digest(**extra),
            },
        )


if __name__ == "__main__":
    run()
