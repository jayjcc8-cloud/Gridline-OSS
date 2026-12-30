"""Ex-post timing scenarios for direction flags. Read no load beyond the named prior date."""

import archive
import basis
import collective
import collective_review as cr
import event_review as ev
import frames
import numpy as np
import population as pp
import signals
import temperature
import trial
from data import DAY, FIRST, save
from inputs_local import read
from levels import percentile
from response import kind

HORIZONS = ("visible", 4, 3, 2, 1)


def previous(fr, pop, lag, load):
    day = fr.day - lag * DAY
    assert fr.end <= day < fr.day
    t = kind(day, fr.t)
    if t == 4 or signals.is_last(day):
        return np.nan, 0
    pos = 7 * np.arange(1, 7) + lag - pop.gap
    assert pos.min() >= 0 and pos.max() < len(fr.x)
    assert all(pop.dates[i] < day and pop.dates[i] <= fr.end for i in pos)
    match = pop.good[:, pos] & (pop.calendar[0][pos + 1] == t)
    take = match & (match.cumsum(1) <= 4)
    level = percentile(np.where(take, pop.values[:, pos], np.nan), 50)
    a = np.where((take.sum(1) >= 3) & (level >= 0.1), level, np.nan)
    if day == fr.end:
        assert lag == pop.gap
        if 0 in pop.comparisons:
            np.testing.assert_array_equal(a, pop.comparisons[0][0])
        else:
            assert not np.isfinite(a).any()
        value = pop.values[:, 0]
    else:
        assert 1 <= lag <= 4
        value = load(day)
    use = np.isfinite(value) & (value >= 0) & np.isfinite(a) & ~fr.lock
    if use.sum() < pp.MIN_COHORT:
        return np.nan, int(use.sum())
    return float(pp.votes(value[use], a[use]).mean()), int(use.sum())


def extend(rows, v):
    base = np.array([r["values"][2] for r in rows])
    truth = np.array([r["truth"] for r in rows])
    book = np.array([r["shortage"] for r in rows])
    b, t = cr.classes(base), cr.classes(truth)
    src = np.where(np.isfinite(v), v, 0.0)
    eligible = (b == 0) & np.isfinite(v) & (cr.classes(src) != 0)
    extended = np.where(eligible, src, base)
    p = cr.classes(extended)
    assert not (eligible & (b != 0)).any()
    h = cr.hits([str(r["date"]) for r in rows], truth, extended, ref=base)
    for k in ("mae", "corr", "wrong_run"):
        h.pop(k)
    data = [
        dict(r, values=np.r_[r["values"][:2], u])
        for r, u in zip(rows, extended, strict=True)
    ]
    g = ev.assess(data)["groups"]
    h.update(
        available=int(np.isfinite(v).sum()),
        added=int(eligible.sum()),
        extra_right=int(((p == t) & eligible).sum()),
        extra_wrong=int(((p * t < 0) & eligible).sum()),
        extra_false=int(((t == 0) & eligible).sum()),
        up_recovered=int(((t == 1) & (p == t) & eligible).sum()),
        extra_book=int((eligible & (p * book > 0)).sum()),
        extra_onset=g["onset"]["corrected"]["hit"] - g["onset"]["average"]["hit"],
        extra_continued=g["continuation"]["corrected"]["hit"]
        - g["continuation"]["average"]["hit"],
        extra_boundary=g["boundary"]["corrected"]["hit"]
        - g["boundary"]["average"]["hit"],
    )
    assert not h["lost"] and h["extra_right"] == h["incremental"] == sum(
        h[k] for k in ("extra_onset", "extra_continued", "extra_boundary")
    )
    assert h["added"] == h["extra_right"] + h["extra_wrong"] + h["extra_false"]
    return h


def review(bank, raw, key):
    ix = {u: i for i, u in enumerate(bank["ids"])}
    rows = []
    amounts = []
    cases = []
    for fr, m, p, g, y, t in trial.join(
        bank, key, raw, "temperature", temperature.METHODS
    ):
        if key == "dec" and fr.day.day < 8:
            continue
        c = collective.issued("collective", fr, m, p)
        row = ev.observation(fr, p, g, y, c, t["weather"])
        if not row:
            continue
        # Set the event-review comparator to the unchanged issued alert.
        row["values"][1] = row["values"][2]
        rows.append(row)
        pop = pp.Population(fr)

        def newer(d, fr=fr):
            assert fr.end < d < fr.day
            if key == "dec":
                readings = raw[str(d)]
                return np.array(
                    [sum(readings[u]) if u in readings else np.nan for u in fr.ids]
                )
            return bank["loads"][(d - FIRST).days, [ix[u] for u in fr.ids]].sum(1)

        def current(d):
            raise AssertionError(f"visible timeline must not fetch {d}")

        contrasts = [previous(fr, pop, pop.gap, current)]
        contrasts.extend(previous(fr, pop, lag, newer) for lag in HORIZONS[1:])
        values = [a for a, n in contrasts]
        amounts.append(values)
        if key == "dec" and cr.classes([row["truth"], row["values"][2]]).tolist() == [
            1,
            0,
        ]:
            cases.append(
                {
                    "day": str(fr.day),
                    "end": str(fr.end),
                    "net": [v if np.isfinite(v) else None for v in values],
                    "count": [n for a, n in contrasts],
                }
            )
    ref = read(archive.OUT / "early_check.json")[key]["tests"]["hour"]["blended"]
    tests = {
        str(k): extend(rows, v)
        for k, v in zip(HORIZONS, np.stack(amounts).T, strict=True)
    }
    for s in tests.values():
        assert (
            s["hit"] - s["extra_right"],
            s["false"] - s["extra_false"],
            s["reverse"] - s["extra_wrong"],
        ) == (ref["hit"], ref["false"], ref["reverse"])
    return {"cases": cases, "timing": tests}


if __name__ == "__main__":
    with archive.workspace():
        bank = frames.load_bank()
        raw, _ = basis.labels()
        result = {key: review(bank, raw, key) for key in trial.KEYS}
        for key, q in result.items():
            for k, r in q["timing"].items():
                print(
                    key,
                    k,
                    *[
                        r[j]
                        for j in (
                            "available",
                            "added",
                            "extra_right",
                            "extra_false",
                            "extra_wrong",
                            "up_recovered",
                            "extra_onset",
                            "extra_continued",
                            "extra_book",
                        )
                    ],
                )
            for r in q["cases"]:
                print(r["day"], r["net"])
        save(archive.OUT / "group_delay.json", result)
