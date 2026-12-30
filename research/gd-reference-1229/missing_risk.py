"""Partial identification of gains on the full roster. Missing energy stays unknown."""

from datetime import date, datetime

import archive
import basis
import cool
import explain
import frames
import numpy as np
import trial
from data import ASOF, LOCAL, M, check, f, reader, received_source, save
from inputs_local import read

from src.modeling.settlement_clock import receipt_times

PAIRS = (("joint", "hour_blend"), ("hour", "hour_blend"))


def interval(a, before, after, lower):
    """Each coordinate of |x-before|-|x-after| is monotone between its two knots."""
    assert a.shape == before.shape == after.shape == lower.shape
    assert np.isfinite([a, before, after]).all() and (lower <= 0).all()
    high = after - before
    start = a + np.where(np.isfinite(lower), lower, 0.0)
    left = np.where(np.isfinite(lower), abs(start - before) - abs(start - after), -high)
    return np.array([np.minimum(left, high).sum(), np.maximum(left, high).sum()])


def ranges(a, p, q, history):
    if not history.shape[1]:
        gain = float((abs(a - p) - abs(a - q)).sum())
        return np.full((3, 2), gain)
    upper = np.isfinite(history).any(0)
    low = np.minimum(
        0.0, np.min(np.where(np.isfinite(history), history, np.inf), axis=0)
    )
    floor = np.where(upper, low, -np.inf).sum(0)
    return np.stack(
        [
            interval(a, p, q, lower)
            for lower in (np.zeros_like(a), floor, np.full_like(a, -np.inf))
        ]
    )


def receipt_examples(raw, users):
    pairs = {9: (20, 21), 17: (27, 28)}
    examples = []
    with reader() as conn:
        check(conn)
        start = datetime(2026, 12, 9, tzinfo=LOCAL)
        times = {}
        for t in receipt_times(M, conn, start, ASOF):
            row = received_source(M, conn, t, forecast_scores=True)
            times.setdefault(row["revision"], t)
        for num, revisions in pairs.items():
            day = date(2026, 12, num)
            snapshots = []
            for rev in revisions:
                t = times[rev]
                src, actual, issues = f.similar_pairs.received_labels(
                    conn, M, day, t, "settlement_user", users
                )
                assert src["revision"] == rev and actual.keys() | issues.keys() == users
                assert datetime.fromisoformat(src["available_at"]) <= t <= ASOF
                assert set(actual) <= set(raw[str(day)])
                if actual:
                    np.testing.assert_allclose(
                        np.asarray([actual[i] for i in actual], dtype=float),
                        [raw[str(day)][i] for i in actual],
                        rtol=0,
                        atol=1e-10,
                    )
                snapshots.append(
                    {
                        "revision": rev,
                        "received": t.astimezone(LOCAL).isoformat(),
                        "observed": len(actual),
                    }
                )
            examples.append({"day": str(day), "snapshots": snapshots})
    return examples


def priorities(base, fc, observed, names):
    ever = observed.any(0)
    missing = np.flatnonzero(ever & ~observed[-1])
    ranked = missing[np.argsort(-fc[-1, missing], kind="stable")]
    total = float(fc[-1, missing].sum())
    assert len(ranked) == 48 and np.all(fc[-1, ranked] > 0)
    cases = []
    for j in ranked[:5]:
        last = int(np.flatnonzero(observed[:, j])[-1])
        cases.append(
            {
                "name": names[base[j]],
                "mwh": float(fc[-1, j]),
                "last_observed": str(date(2026, 12, 8 + last)),
            }
        )
    return {
        "day": "2026-12-25",
        "users": len(ranked),
        "mwh": total,
        "top": cases,
        "shares": {str(n): float(fc[-1, ranked[:n]].sum() / total) for n in (3, 5, 10)},
    }


def run():
    with archive.workspace():
        bank = frames.load_bank()
        raw, _ = basis.labels()
        inputs = read(archive.OUT / "overlap_check.json")["dec"]["bounds"]
        dates = []
        membership = []
        forecast = []
        observed_limits = []
        names = explain.names()
        ever = {
            i
            for ds, items in raw.items()
            if "2026-12-08" <= ds <= "2026-12-25"
            for i in items
        }
        assert len(ever) == 496 and ever <= set(names)
        for fr, m, p, g, y, z in trial.join(bank, "dec", raw, "cool", cool.METHODS):
            if fr.day.day < 8:
                continue
            if not membership:
                base = fr.ids.copy()
            np.testing.assert_array_equal(base, fr.ids)
            assert g.sum() and (~g).sum() and np.isnan(y[~g]).all()
            known = np.isin(fr.ids, sorted(ever))
            assert known.sum() == 496 and not g[~known].any()
            assert not m[~known].any() and not p[~known].any()
            membership.append(g.copy())
            forecast.append(p.sum(1))
            before = p[~m].sum(0) + p[m].sum(0) * z["levels"][:, None]
            a = y[g].sum(0)
            history = fr.x[:, ~g]
            ok = np.isfinite(history).all(2)
            usable = ok.any(0)
            limits = []
            observed_day = []
            for first, second in PAIRS:
                i, j = cool.METHODS.index(first), cool.METHODS.index(second)
                limits.append(ranges(a, before[i], before[j], history))
                observed_day.append(
                    ranges(a, before[i], before[j], fr.x[:, known & ~g])
                )
            observed_limits.append(np.stack(observed_day))
            v = y[g]
            dates.append(
                {
                    "date": str(fr.day),
                    "through": str(fr.end),
                    "missing": int((~g).sum()),
                    "active_missing": int((m & ~g).sum()),
                    "missing_mwh_forecast": float(p[~g].sum()),
                    "missing_no_history": int((~usable).sum()),
                    "history_negative": int((history < 0).any((0, 2)).sum()),
                    "negative_hours": int((v < 0).sum()),
                    "negative_amount": float(v[v < 0].sum()),
                    "negative_days": int((v.sum(1) < 0).sum()),
                    "limits": np.stack(limits).tolist(),
                }
            )
        observed = np.array(membership)
        fc = np.array(forecast)
        persistent = ~observed.any(0)
        fixed = observed.all(0)
        changes = observed[:-1].astype(int) - observed[1:].astype(int)
        first = ~observed[0]
        previously = np.cumsum(observed, axis=0) > 0
        assert (
            observed.shape == (18, 520)
            and observed.sum() == 8831
            and fixed.sum() == 448
        )
        assert set(base[~persistent]) == ever and set(base) == set(names)
        limited = np.stack(observed_limits)
        width496 = np.diff(limited, axis=-1)[..., 0]
        assert (width496 >= -1e-8).all() and (np.diff(width496, axis=2) >= -1e-8).all()
        assert not np.any(width496[observed.sum(1) == 496])
        categories = {}
        for name, mask in (
            ("persistent", persistent),
            ("mixed", ~persistent & ~fixed),
            ("fixed", fixed),
        ):
            unavailable = (~observed) & mask
            categories[name] = {
                "users": int(mask.sum()),
                "missing": int(unavailable.sum()),
                "forecast": float(fc[unavailable].sum()),
                "positive": int((fc[unavailable] > 1e-8).sum()),
            }
        limits = np.array([d["limits"] for d in dates])
        assert limits.shape == (18, 2, 3, 2)
        sum_all = limits.sum(0)
        np.testing.assert_allclose(
            sum_all[:, 0], np.array(inputs)[:, 2:], atol=1e-8, rtol=0
        )
        np.testing.assert_allclose(
            sum_all[:, 2], np.array(inputs)[:, :2], atol=1e-8, rtol=0
        )
        widths = np.diff(limits, axis=-1)[:, :, :, 0]
        assert (widths >= -1e-8).all() and (np.diff(widths, axis=2) >= -1e-8).all()
        order = []
        for i in range(len(PAIRS)):
            ranking = np.argsort(-widths[:, i, 0], kind="stable")
            order.append(
                [
                    {
                        "date": dates[j]["date"],
                        "width": float(widths[j, i, 0]),
                        "missing": dates[j]["missing"],
                    }
                    for j in ranking[:3]
                ]
            )
        out = {
            "comparisons": PAIRS,
            "scenarios": ["nonnegative", "history_floor", "unbounded"],
            "parts": categories,
            "limits": sum_all.tolist(),
            "top": order,
            "initial_missing": int(first.sum()),
            "first_later_seen": int((first & ~persistent).sum()),
            "lost": int((changes > 0).sum()),
            "returned": int((changes < 0).sum()),
            "after_observed": int(((~observed) & previously).sum()),
            "forecast": float(fc.sum()),
            "missing_forecast": float(fc[~observed].sum()),
            "signed_hours": sum(d["negative_hours"] for d in dates),
            "signed_mwh": sum(d["negative_amount"] for d in dates),
            "signed_days": sum(d["negative_days"] for d in dates),
            "days": dates,
        }
        out["seen"] = {
            "users": len(ever),
            "complete_days": int((observed.sum(1) == 496).sum()),
            "limits": limited.sum(0).tolist(),
            "last_limits": limited[-1].tolist(),
            "priority": priorities(base, fc, observed, names),
            "examples": receipt_examples(raw, set(names)),
        }
        print(out["seen"])
        save(archive.OUT / "missing_risk.json", out)


if __name__ == "__main__":
    run()
