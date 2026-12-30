"""Regression checks for the distinguishing cases and release clock. Reads no target labels."""

from contextlib import nullcontext
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import patch

import agreement
import as_issued
import calibration
import collective_review
import decision
import expiry
import frames
import freshness
import guard
import missing_risk
import numpy as np
import origins
import overlap
import population as pp
import priority
import recurring
import relative
import remainder
import signals
import supplement
import temperature
import thermal
import watchlist
from data import DAY, LOCAL, digest
from predict_total import History
from weights_view import BRIDGE, View


def rejects(fn):
    try:
        fn()
    except AssertionError:
        return
    raise AssertionError("应拒绝不完整或越过截止的记录")


def example(rows):
    x = np.asarray(rows, float)
    n, days = x.shape
    good = np.isfinite(x)
    v = np.nan_to_num(x)[:, :, None] * BRIDGE.sum(1) / 24
    weights = np.zeros_like(v)
    weights[:, 0] = 0.5
    weights[:, 3] = 0.5
    regular = np.ones(days, bool)
    return View(
        weights,
        v,
        list(range(days)),
        np.repeat("工", days),
        regular,
        "工",
        good,
        (weights * v).sum((1, 2)),
        np.repeat("sample", n),
    )


def references():
    x = np.ones((9, 18))
    x[0, 3] = 0.0
    x[1, 3] = np.nan
    x[2, 3:5] = 2.0
    x[3, 2] = 2.0
    x[4, -1] = 0.0
    x[5, 3] = 1.20
    x[6, 3] = np.nextafter(1.20, 2.0)
    x[7, 3] = 1.200001
    x[8, 3] = 0.0
    v = example(x)
    m = np.arange(len(v.use)) != 8
    have, norm, abnormal = expiry.recovery_mask(v, m)
    assert have[0, 3] and not have[1, 3] and not have[8].any()
    drop = expiry.recovered(have, norm, abnormal)
    assert set(map(tuple, np.argwhere(drop))) == {(0, 3), (2, 3), (2, 4), (7, 3)}
    assert expiry.recovered(have, norm, abnormal, 2)[3, 2]
    assert not drop[3, 2] and not drop[4, -1]
    delta, lost = expiry.isolated(v, m)
    np.testing.assert_allclose(
        delta, [0.5, 0, -0.5, 0, 0, 0, 0, -0.1000005, 0], atol=1e-10, rtol=0
    )
    assert abs(lost[0] - 0.5) < 1e-10
    # No remaining member within a segment means that segment is unchanged.
    v.weights[0, 0] = 0
    v.weights[0, 3] = 1
    assert expiry.isolated(v, m)[0][0] == 0.0
    v.weights[0, 3, 0] = 0.25
    v.weights[0, 0, 0] = 0.75
    assert abs(expiry.isolated(v, m)[0][0] - 0.25 * BRIDGE[0].sum() / 24) < 1e-12
    assert np.allclose(BRIDGE.sum(0), 1.0) and (BRIDGE == 0.5).any()
    x = np.ones((6, 47))
    x[0, :3] = 2.0
    x[1, :2] = 2.0
    x[2, :4] = 0.0
    x[3, :4] = [2, 2, np.nan, 2]
    x[4, :3] = [2, np.nan, 2]
    x[5, :4] = 3.0
    v = example(x)
    m = np.arange(6) != 5
    state = expiry.detect(v, m)
    np.testing.assert_array_equal(state["three"].length, [3, 0, 4, 4, 0, 0])
    np.testing.assert_array_equal(state["strict"].length, [3, 0, 4, 0, 0, 0])
    assert state["two"].length[1] == 2
    assert state["three"].direction[2] == -1
    v.regular[0] = False
    assert not expiry.detect(v, m)["two"].length.any()
    step, _ = signals.steps(x, np.ones(6), m)
    np.testing.assert_allclose(step, [1.0, 0.0, -1.0, 0.0, 0.0, 0.0])


def warnings():
    x = np.array([1.05, 0.95, 2.100001, 1.899999, 0.15, 0.15001, 0.0])
    a = np.array([1.0, 1.0, 2.0, 2.0, 0.1, 0.1, 0.1])
    np.testing.assert_array_equal(pp.votes(x, a), [0, 0, 1, -1, 0, 1, -1])
    np.testing.assert_array_equal(
        collective_review.classes([-0.1, -0.099, 0, 0.1]), [-1, 0, 0, 1]
    )
    assert decision.classify(0.2, 0.0, True) == "new"
    assert decision.classify(-0.15, -0.1, True) == "same"
    assert decision.classify(-0.5, 0.15, True) == "opposite"
    assert decision.classify(0.1, -0.1, True) == "silent"
    assert decision.classify(0.2, 0.0, False) == "unavailable"
    fr = SimpleNamespace(
        lock=np.array([False, True]), base=np.array([[2.0] * 24, [-0.1] * 24])
    )
    m = ~fr.lock
    np.testing.assert_allclose(
        signals.apply_level(fr, m, fr.base, [0.0, -1e4, 1e4]), [1.0, 0.94, 1.06]
    )
    rejects(lambda: signals.apply_level(fr, ~m, fr.base, [0.0]))
    altered = fr.base.copy()
    altered[1] = 0.0
    rejects(lambda: signals.apply_level(fr, m, altered, [0.0]))
    # The 10 percentage point alert threshold does not discard exactly neutral voters.
    assert (
        pp.vector(np.array([1.0, 1.0, 1.1]), np.ones(3), np.ones(3, bool))[0] == 1 / 3
    )


def clocks():
    d = date(2026, 12, 20)
    end = d - 5 * DAY
    ids = np.array([str(j) for j in range(100)])
    load = np.ones((52, 100, 24)) / 24
    weather = np.full((52, 24, 4), 2.0)
    frame = frames.Frame(
        d,
        frames.issue(d, 11),
        end,
        ids,
        load,
        weather,
        np.zeros((2, 24, 4)),
        load[-1],
        np.zeros(100, bool),
    )
    unavailable = frames.Frame(
        d,
        frame.t,
        end,
        ids,
        np.full_like(load, np.nan),
        weather,
        frame.fc,
        frame.base,
        frame.lock,
    )
    assert not pp.Population(unavailable).use.any()
    rejects(
        lambda: frames.Frame(
            d, frame.t, d - DAY, ids, load, weather, frame.fc, frame.base, frame.lock
        )
    )
    h = History()
    h.issued = []
    for age in (21, 7, 2, 1, 0, -1):
        # Deliberately extreme forecast values on dates that cannot be used.
        z = frame.fc.copy()
        z[:, :, 0] = 1000.0 if age in (21, -1) else 0.0
        h.previous.append((end - age * DAY, ids, frame.base, z[-1]))
        h.issued.append((end - age * DAY, z))
    inputs, ds = temperature.adjust(frame, h)
    assert len(ds) == 4 and ds[-1] == str(end)
    np.testing.assert_array_equal(inputs["hour"][:, :, 0], np.ones((2, 24)))
    np.testing.assert_array_equal(inputs["full"][:, :, 0], np.full((2, 24), 2.0))
    old = calibration.Known(end, ids, np.ones(100), np.ones(100), 0.2, 0.3)
    future = calibration.Known(end + DAY, ids, np.zeros(100), np.ones(100), -0.4, -0.5)
    assert calibration.evidence([old, future], frame)[0] == [str(end)]
    assert calibration.evidence([old], unavailable)[0] == []
    h.issued.pop()
    h.issued.pop()
    h.previous.pop()
    h.previous.pop()
    assert not temperature.adjust(frame, h)[0]["hour"].any()
    assert not freshness.correction([np.ones((2, 24))] * 3).any()
    errors = [np.ones((2, 24)) * 10] * 4
    assert freshness.correction(errors).max() == 2.0
    rejects(lambda: freshness.local_history(frame, {frame.t.date()}))
    locked = np.zeros_like(frame.lock)
    locked[0] = True
    v = np.copy(load)
    v[:, 0, :] = 0.0
    v[:, 1, :] = np.nan
    limited = frames.Frame(
        d, frame.t, end, ids, v, weather, frame.fc, np.nan_to_num(v[-1]), locked
    )
    assert not pp.Population(limited).use[:2].any()


def release():
    # Stub the clock and all I/O together. No real after-delivery query is made here.
    ids = np.array(["first", "second"])
    p = np.array([[1.0] * 24, [2.0] * 24])
    q = np.array([[1.5] * 24, [2.0] * 24])
    u = SimpleNamespace(a=np.ones(2), use=np.ones(2, bool))
    t = datetime(2026, 12, 31, 10, tzinfo=LOCAL)
    card = {
        "sealed": {
            "cutoff": str(t - 2 * DAY),
            "total": [72.0, 84.0],
            "anchor": digest(a=u.a, u=u.use),
            "inputs": "xyz",
        },
        "generated": str(t - 2 * DAY),
    }
    fr = SimpleNamespace(ids=ids, signature=lambda: "xyz")

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return t.astimezone(tz)

    batch = {"ids": ids, "base": p, "active": np.array([True, False])}
    args = (card, batch, p, q)
    extra = {
        tag: supplement.apply(p, batch, v)
        for tag, v in zip(supplement.TAGS, (1.0, 1.02, 1.05), strict=True)
    }
    record = {
        "generated": card["generated"],
        "sealed": {"models": {tag: {"total": q0.sum()} for tag, q0 in extra.items()}},
    }
    rejects(lambda: supplement.apply(p, batch, 1.1))
    incorrect = p.copy()
    incorrect[1, 0] = 0.0
    rejects(lambda: supplement.apply(incorrect, batch, 1.0))
    with (
        patch.object(as_issued, "datetime", Clock),
        patch.object(as_issued, "verify_observation", return_value=args),
        patch.object(supplement, "verify", return_value=(record, extra)),
        patch.object(as_issued, "reader", return_value=nullcontext(None)) as rd,
        patch.object(as_issued, "check"),
        patch.object(as_issued, "production", return_value=({}, {})),
        patch.object(as_issued, "as_frame", return_value=fr),
        patch.object(pp, "Population", return_value=u),
        patch.object(as_issued.f.similar_pairs, "received_labels") as read_labels,
    ):
        assert as_issued.compare(t - DAY)["status"] == "before_delivery_end"
        assert as_issued.compare(t - DAY, additional=extra)["scored"] == 0
        rd.assert_not_called()
        read_labels.assert_not_called()
        for n, key in enumerate(("pending", "partial", "complete")):
            actual = {row: [2.0] * 24 for row in ids[:n]}
            read_labels.return_value = (
                {"revision": 99, "available_at": str(t)},
                actual,
                dict.fromkeys(ids[n:], "missing"),
            )
            read_labels.reset_mock()
            info = supplement.compare()
            read_labels.assert_called_once()
            assert info["status"] == key and info["scored"] == n
            assert info["supplement"]["generated"] == record["generated"]
            if n:
                assert info["measured_mwh"] == 48 * n and info["voters"] == n
                assert (
                    info["scores"]["joint"]["net_mwh"] == -24.0
                    and info["scores"]["primary"]["net_mwh"] == -12.0
                )
                assert info["scores"]["stable"] == info["scores"]["joint"]
                np.testing.assert_allclose(
                    info["scores"]["hour_blend"]["net_mwh"], -22.8
                )
                np.testing.assert_allclose(info["scores"]["hour"]["hourly_abs"], 23.52)
                rejects(lambda: as_issued.compare(t, additional={"bad": incorrect}))
                rejects(lambda: as_issued.compare(t, additional={"primary": p}))
            else:
                assert "scores" not in info
        read_labels.return_value = (
            {"revision": 99, "available_at": str(t + DAY)},
            {},
            dict.fromkeys(ids, "late"),
        )
        rejects(lambda: as_issued.compare(t))
    args = (p, q, u.a, u.use)
    assert (
        as_issued.measure(ids, {"first": [0.0] * 24}, *args)["scores"]["joint"][
            "hourly_pct"
        ]
        is None
    )
    for bad in (
        {"first": [1.0] * 23},
        {"first": [np.nan] * 24},
        {"other": [1.0] * 24},
        {},
    ):
        rejects(lambda invalid=bad: as_issued.measure(ids, invalid, *args))


def lookahead_boundaries():
    x = np.ones((3, 18))
    x[:, 3] = 0.0
    x[0, 0] = 1.12
    x[1, 7] = np.nan
    v = example(x)
    m = np.array([True, True, False])
    flags, normal = watchlist.flagged(v, m)
    assert flags[0, 3] and flags[1, 3] and not flags[2].any()
    assert not (flags & normal).any() and not normal[1, 7]
    not_ready = example(np.array([[np.nan, 1, 1, 0, 1, 1, 1, 1]], float))
    assert not watchlist.flagged(not_ready, np.ones(1, bool))[0].any()
    v.weights[1, 0] = 0.0
    v.weights[1, 3] = 1.0
    changes, masks = remainder.alternatives(v, m)
    # Normalized lone survivor 1.12 vs replacing half with the recent median 1.00.
    np.testing.assert_allclose(changes[:3, 0], [0.28, 0.25, 0.25], atol=1e-10, rtol=0)
    np.testing.assert_allclose(changes[:3, 1], [0, 0, 0.5], atol=1e-10, rtol=0)
    assert masks[0, 0] and masks[1, 1] and not masks[:, 2].any()
    assert not changes[:, 2].any()
    point = date(2026, 12, 23)
    earlier = {
        point - i * DAY: (point - (i + 1) * DAY, {i}, set()) for i in (-2, 0, 1, 7, 8)
    }
    assert watchlist.earlier(earlier, SimpleNamespace(day=point, t=point - DAY)) == (
        {1, 7},
        set(),
    )
    probe = np.array([0, 2, 2, 1, 3])
    np.testing.assert_array_equal(priority.ranked(probe, probe, 2), [4, 1])
    np.testing.assert_array_equal(priority.ranked(probe, probe, 10), [4, 1, 2, 3])


def group_checks():
    day = date(2026, 12, 20)
    ids = np.arange(125).astype(str)
    end = day - 5 * DAY
    load = np.ones((52, 125, 24)) / 24
    load[:, :25, :] = np.nan
    fr = SimpleNamespace(day=day, end=end, t=frames.issue(day, 11), ids=ids, x=load)

    def record(age, when=None):
        d = end - age * DAY
        pred = np.tile(np.array([[0.8], [1.2]]), (1, len(ids)))
        return guard.Issued(
            d,
            when or frames.issue(d, 11),
            ids[::-1],
            pred,
            np.ones(len(ids), bool),
            np.ones(len(ids)),
        )

    past = [record(i) for i in (14, 13, 5, 2, 0, -1)]
    center, times, proof = guard.recent(past, fr)
    assert times == [str(end - i * DAY) for i in (13, 5, 2, 0)]
    assert guard.recent(past[1:-1], fr)[2] == proof
    np.testing.assert_allclose(center, [[0.25, 1], [-1 / 6, -1]], atol=1e-10, rtol=0)
    assert not guard.recent(past[:-2], fr)[0].any()
    load[-1, 25, :] = np.nan
    assert not guard.recent(past, fr)[0].any()
    load[-1, 25, :] = 0.0
    assert guard.recent(past, fr)[1] == times
    rejects(lambda: guard.recent([record(0, fr.t)], fr))
    rejects(lambda: guard.recent([record(0), record(0)], fr))
    prior = np.array([0.04, 0.02])
    terms = np.array([-0.20, 0.07, 0.02, 0.01, 0.0])
    np.testing.assert_array_equal(
        guard.decisions(-0.10, 0.0, 0.04, prior, terms), [0, 0.5, 0, 0, 0, 0, 0.5, 0]
    )
    assert guard.decisions(-0.1, 0.0, 0.04, [0.04, -0.02], terms)[0] == 1
    assert guard.decisions(-0.1, 0.0, -0.1, prior, terms)[3] == 1
    np.testing.assert_allclose(
        thermal.thermal(np.array([16, 17, 20, 23, 30])), [0, 0, 0.5, 1, 1]
    )
    x = np.linspace(-1, 1, 26)
    for option in thermal.TESTS:
        values = thermal.design(
            option, np.stack([x, x]), np.array([[23, 17], [17, 23]])
        )
        np.testing.assert_array_equal(
            values[0], thermal.design(option, x, np.array([23, 17]))
        )
        np.testing.assert_array_equal(
            values[1], thermal.design(option, x, np.array([17, 23]))
        )


def changes():
    base = np.ones(4)
    higher = base + 0.2
    _, load, anchor = origins.decomposition(base, higher, base, base)
    assert load == 0 and anchor == -1
    _, load, anchor = origins.decomposition(base, base, base, higher)
    assert load == 1 and anchor == 0

    day = date(2026, 12, 24)
    ids = np.array(list("abcdef"))
    end = day - 5 * DAY
    x = np.full((52, 6, 24), 1 / 24)
    x[-4:, :, 0] += 0.4
    x[-4:, 1] = 0.0
    x[-2:, 2, :] = 1 / 24
    x[-1, 3, :] = np.nan
    fr = SimpleNamespace(day=day, end=end, t=frames.issue(day, 11), ids=ids, x=x)
    past = [
        origins.Earlier(end - i * DAY, ids[::-1], np.ones(6), np.ones(6))
        for i in (7, 3, 2, 1, 0, -1)
    ]
    mark, used, err = origins.evidence(past, fr)
    assert used == [str(end - i * DAY) for i in (3, 2, 1, 0)]
    np.testing.assert_array_equal(mark, [0, 1, 2, 3, 0, 0])
    assert np.isnan(err[-1, 3]) and err[-1, 1] == -1.0
    rejects(lambda: origins.evidence([past[2], past[2]], fr))
    mask = np.array([True, True, True, True, False, True])
    daily = np.ones(6)
    daily[-1] = 1.20
    moves = recurring.corrections(err, mark, mask, mask, np.ones(6), daily)
    np.testing.assert_allclose(moves[0], [0.0625, -0.0625, 0, 0, 0, 0.0625])
    assert not moves[:, 3:5].any()
    assert moves[recurring.TESTS.index("pending"), -1] == 0
    np.testing.assert_allclose(moves[recurring.TESTS.index("deduct"), -1], 0.0125)
    assert not recurring.corrections(
        err[:3], np.full(6, 3), mask, mask, np.ones(6), daily
    ).any()

    frame = SimpleNamespace(
        day=day,
        t=fr.t,
        end=end,
        x=np.full((52, 100, 24), np.nan),
        met=np.zeros((52, 24, 4)),
    )
    model = SimpleNamespace(predict=lambda d, t, m: (0.0, 0.2))
    for j in (49, 42, 35):
        frame.x[j - 1] = 0.0
        frame.x[j] = 1.0
    median, history = relative.week(frame, np.arange(100), model)
    assert len(history) == 3 and max(history) <= str(end)
    np.testing.assert_allclose(median, [1.0, 0.8])
    frame.x[49, 0] = np.nan
    assert relative.week(frame, np.arange(100), model)[0] is None
    frame.end = day - 8 * DAY
    rejects(lambda: relative.week(frame, np.arange(100), model))

    for sign in (-1, 1):
        conflict = agreement.directions(0.1 * sign, 0.1 * sign, -0.1 * sign, 0.0)
        np.testing.assert_array_equal(
            conflict, sign * np.array([1, -1, 0, 0, 0, 0, 1, 1])
        )
        weak = agreement.directions(0.09 * sign, 0.0, 0.1 * sign, 0.095 * sign)
        np.testing.assert_array_equal(weak, sign * np.array([0, 1, 0, 1, 0, 1, 1, 0]))
        assert (
            agreement.directions(0.1 * sign, 0.0, 0.1 * sign, 0.1 * sign) == sign
        ).all()
    assert not agreement.directions(0, 0, 0, 0).any()
    np.testing.assert_allclose(
        overlap.choices(4.0, -2.0, True, False), [2, 0, 1, 1, 4, 4, 3, 4]
    )
    np.testing.assert_allclose(
        overlap.choices(-4.0, -2.0, True, True), [-4, -4, -4, -3, -2, -5, -5, -5]
    )
    assert (overlap.choices(4.0, -2.0, False, True) == 4.0).all()


def missing():
    a, b, c = (np.array([n]) for n in (3.0, 2.0, 4.0))
    hist = np.full((2, 1, 1), -0.5)
    bounds = missing_risk.ranges(a, b, c, hist)
    np.testing.assert_array_equal(bounds, [[0, 2], [-1, 2], [-2, 2]])
    np.testing.assert_array_equal(missing_risk.ranges(a, c, b, hist), -bounds[:, ::-1])
    hist[:] = np.nan
    np.testing.assert_array_equal(missing_risk.ranges(a, b, c, hist)[1], [-2, 2])
    np.testing.assert_array_equal(
        missing_risk.ranges(b, b, c, hist[:, :0, :]), np.full((3, 2), -2.0)
    )


def check():
    references()
    warnings()
    clocks()
    release()
    lookahead_boundaries()
    group_checks()
    changes()
    missing()


if __name__ == "__main__":
    check()
    print("参考日、分时衔接、同星期和环比、资料截止、缺报敏感性与双留样评分边界通过。")
