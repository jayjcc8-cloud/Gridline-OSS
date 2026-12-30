"""Original dated workbench batches and one separate immutable pre-delivery observation."""

from collections import defaultdict
from dataclasses import replace
from datetime import date, datetime
from unittest.mock import patch

import archive
import basis
import collective
import event_review
import expiry
import frames
import issue_round
import layers
import normal
import numpy as np
import observation
import paired
import population as pp
import signals
import temperature
import trial
from data import (
    ASOF,
    DAY,
    LOCAL,
    STOP,
    M,
    check,
    digest,
    f,
    hashfile,
    production,
    reader,
    save,
)
from inputs_local import OLD, RESULT, read
from predict_total import METHODS, History, predict
from response import Difference
from source_round import forecast

from src.versions import load_frozen

PICK = ("joint", "primary")
FUTURE = ASOF.date() + DAY
STAMP = archive.HERE / "observation.json"
ORIGINAL_SHA = "withheld-digest-10"


def learn(bank, loads):
    view = {**{k: bank[k] for k in ("ids", "weather")}, "loads": loads}
    fit = Difference(loads, bank["weather"], STOP)
    assert fit.record == read(basis.PRIOR)["trace"]["fit"]
    checkfits = read(archive.WORK / "collective" / "fit.json")
    estimates = {}
    for lag in (5, 6, 7):
        model = pp.Estimate(*pp.fit_rows(view, STOP, lag), STOP, lag)
        assert model.record == checkfits[f"{STOP}-{lag}"]
        estimates[STOP, lag] = model
    return fit, estimates


def count_card(fr, m, p, models, fit, ignore=()):
    z, scale, embedded, modeled = pp.assess_rows(fr, p, models)
    if len(ignore):
        import breadth

        moves, extras, _ = breadth.propose(fr, m, p, signals.Ledger(), fit, ignore)
        prior = moves[breadth.METHODS.index("weekday_breadth")]
        rate = extras["features"][3]
    else:
        prior, rate = collective.prior(fr, m, p, fit)
    s = np.zeros(len(collective.METHODS))
    s[collective.METHODS.index("prior")] = prior
    return {
        "eligible": z.use,
        "anchor": z.a,
        "small": z.small,
        "embedded": embedded,
        "modeled": modeled,
        "previous": np.array(rate),
        "design": z.design,
        "shifts": s,
    }, scale


def forecast_pair(
    fr, fit, models, label, *, include_splits=True, replay_original=False
):
    assert not signals.is_last(fr.day)
    mask, ratios, _ = predict(fr, fit, History())
    r = ratios[METHODS.index("joint")]
    p = forecast(fr, mask, r)
    if replay_original:
        assert fr.day == FUTURE and hashfile(STAMP) == ORIGINAL_SHA
    ref = expiry.propose(
        fr, mask, p, label, tie_margin=0.0 if replay_original else expiry.TIE_MARGIN
    )
    c, scale = count_card(fr, mask, p, models, fit)
    out = layers.calc(fr, mask, p, c, ref, scale, label, refresh=include_splits)
    levels = signals.apply_level(fr, mask, p, out["shifts"])
    selected = levels[[layers.METHODS.index(k) for k in PICK]]
    proof = {
        "day": str(fr.day),
        "cutoff": fr.t.isoformat(),
        "through": str(fr.end),
        "inputs": fr.signature(),
        "baseline": digest(p=p, m=mask),
        "prediction": digest(p=p, levels=selected),
        "total": [float(p[~mask].sum() + p[mask].sum() * v) for v in selected],
    }
    return {
        "fr": fr,
        "m": mask,
        "p": p,
        "r": r,
        "levels": selected,
        "proof": proof,
        "z": c,
        "info": out["parts"],
    }


def as_frame(info, values):
    assert values.pop("common").all()
    values["ids"] = np.array(values["ids"])
    return frames.Frame(
        date.fromisoformat(info["day"]),
        datetime.fromisoformat(info["cutoff"]),
        date.fromisoformat(info["end"]),
        **values,
    )


def old_cards(c, rows, fit, models):
    docs = read(RESULT / "vintages.json")["batches"]
    paths = {
        hashfile(file): file
        for folder in issue_round.Scope(M, issue_round.BOOK).folders(f.HOME, "batches")
        for file in folder.glob("*/*/forecast.json.gz")
    }
    assert len(docs) == 12
    for n, r in enumerate(docs):
        batch = load_frozen(paths[r["batch"]])
        d, t = date.fromisoformat(r["day"]), datetime.fromisoformat(r["cutoff"])
        assert (
            t <= datetime.fromisoformat(batch["frozen_at"]) < ASOF
            and t.date() + DAY == d
        )
        info, v = issue_round.archive_at(c, d, t, batch["source"])
        before = as_frame(info, v)
        base = batch["curves"]["workbench"]
        assert (
            info["revision"] == r["revision"]
            and info["end"] == r["through"]
            and set(before.ids) == set(base)
        )
        np.testing.assert_array_equal(
            before.base, np.asarray([base[u] for u in before.ids], dtype=float)
        )
        label = "orig" + str(n)
        with (
            patch.object(normal.history, "changes", normal.sample_view(rows)),
            archive.capture(label),
        ):
            meta, z = issue_round.archive_at(c, d, t, batch["source"])
        assert {k for k in info if info[k] != meta[k]} <= {"stream", "baseline_total"}
        revised = as_frame(meta, z)
        diff = (before.x != revised.x) & ~(np.isnan(before.x) & np.isnan(revised.x))
        ix = np.flatnonzero(diff.any((1, 2)))
        if len(ix):
            assert len(ix) == 1 and d - 56 * DAY + int(ix[0]) * DAY == date(
                2026, 10, 31
            )
        np.testing.assert_array_equal(before.ids, revised.ids)
        np.testing.assert_array_equal(before.fc, revised.fc)
        result = forecast_pair(revised, fit, models, label)
        result["proof"].update(revision=r["revision"], batch=r["batch"])
        print(r["cutoff"], "original batch", r["revision"], flush=True)
        yield result


def forecast_observation(c, fit, models):
    assert FUTURE == date(2026, 12, 30) and not signals.is_last(FUTURE)
    details = next(r for r in read(OLD / "inputs.json") if r["day"] == str(FUTURE))
    with archive.capture(str(FUTURE)):
        info, z = production(c, FUTURE, ASOF)
    assert info == details and info["revision"] == 28 and info["end"] == "2026-12-25"
    assert FUTURE - 56 * DAY > date(2026, 10, 31)
    fr = as_frame(info, z)
    item, batch = next(paired.frozen())
    assert item["day"] == str(fr.day) and fr.t == ASOF and len(fr.ids) == 520
    np.testing.assert_array_equal(fr.ids, batch["ids"])
    np.testing.assert_array_equal(fr.base, batch["base"])
    # The sealed 30 December observation predates the summation-boundary correction.
    card = forecast_pair(fr, fit, models, False, replay_original=True)
    np.testing.assert_array_equal(card["m"], batch["active"])
    p = card["p"]
    m = card["m"]
    proof = card["proof"]
    z = card["z"]
    proof.update(
        revision=info["revision"],
        receipt=info["source_at"],
        roster=info["roster_hash"],
        weather=info["weather"],
        predicted=len(p),
        active=int(m.sum()),
        eligible=int(z["eligible"].sum()),
        aggregate=float(z["modeled"][pp.FAMILY.index("weather"), 0]),
        embedded=float(z["embedded"][0, 0]),
        parts={k: float(v) for k, v in zip(layers.PARTS, card["info"], strict=True)},
        prior_observation=read(observation.FILE)["records"][0]["predictions"]["joint"][
            "total"
        ],
        method="primary",
        ratios=card["r"].tolist(),
        factor=float(card["levels"][1]),
        anchor=digest(a=z["anchor"], u=z["eligible"]),
    )
    inc = p.copy()
    inc[m] *= proof["factor"]
    np.testing.assert_array_equal(inc[~m], fr.base[~m])
    np.testing.assert_allclose(proof["total"], [p.sum(), inc.sum()], atol=1e-8, rtol=0)
    proof["hours"] = [p.sum(0).tolist(), inc.sum(0).tolist()]
    proof["adjusted"] = digest(ids=fr.ids, p=inc)
    # Keep the workbench's signed, protected readings exactly. Check the aggregate separately.
    assert (inc.sum(0) > 0).all() and (inc[m] >= 0).all()
    np.testing.assert_array_equal(inc < 0, fr.base < 0)
    proof["protected_negative_hours"] = int((inc[~m] < 0).sum())
    verify_observation(proof)
    stable = forecast_pair(fr, fit, models, False)
    return {
        "absolute_difference_mwh": abs(stable["proof"]["total"][1] - proof["total"][1]),
        "affected_old": int(proof["parts"]["affected"]),
        "affected_new": int(stable["info"][layers.PARTS.index("affected")]),
    }


def verify_observation(card=None):
    assert not STAMP.is_symlink() and hashfile(STAMP) == ORIGINAL_SHA
    record = read(STAMP)
    t = datetime.fromisoformat(record["generated"])
    assert ASOF < t <= datetime.now(LOCAL) and t.date() == ASOF.date()
    proof = record["sealed"]
    assert (
        proof["day"] == str(FUTURE)
        and proof["cutoff"] == ASOF.isoformat()
        and proof["method"] == "primary"
    )
    if card is not None:
        assert card == proof
    item, batch = next(paired.frozen())
    assert item["day"] == str(FUTURE)
    m = batch["active"]
    p = batch["base"].copy()
    p[m] *= np.array(proof["ratios"])
    new = p.copy()
    new[m] *= proof["factor"]
    pair = np.array([1.0, proof["factor"]])
    assert proof["baseline"] == digest(m=m, p=p) and proof["prediction"] == digest(
        p=p, levels=pair
    )
    assert digest(ids=batch["ids"], p=new) == proof["adjusted"]
    np.testing.assert_array_equal(new[~m], batch["base"][~m])
    np.testing.assert_array_equal([p.sum(0), new.sum(0)], proof["hours"])
    np.testing.assert_allclose([p.sum(), new.sum()], proof["total"], atol=1e-8, rtol=0)
    assert abs(new[m].sum() / batch["base"][m].sum() - 1) <= 0.06 + 1e-9
    return record, batch, p, new


def compare(now=None, *, additional=None):
    record, batch, p, new = verify_observation()
    proof = record["sealed"]
    t = now if now is not None else datetime.now(LOCAL)
    assert t.tzinfo and datetime.fromisoformat(
        record["generated"]
    ) <= t <= datetime.now(LOCAL)
    status = {
        "delivery": str(FUTURE),
        "cutoff": proof["cutoff"],
        "generated": record["generated"],
        "asof": t.isoformat(),
        "totals": proof["total"],
        "status": "before_delivery_end",
        "scored": 0,
        "predicted": len(p),
    }
    if t.astimezone(LOCAL).date() <= FUTURE:
        return status
    with reader() as c:
        check(c)
        src, actual, issues = f.similar_pairs.received_labels(
            c, M, FUTURE, t, "settlement_user", set(batch["ids"])
        )
        assert (
            actual.keys() | issues.keys() == set(batch["ids"])
            and not actual.keys() & issues.keys()
        )
        assert datetime.fromisoformat(src["available_at"]) <= t
        status.update(
            revision=src["revision"],
            received=src["available_at"],
            scored=len(actual),
            status="pending"
            if not actual
            else "complete"
            if len(actual) == len(p)
            else "partial",
        )
        if actual:
            info, z = production(c, FUTURE, ASOF)
            fr = as_frame(info, z)
            assert fr.signature() == proof["inputs"]
            u = pp.Population(fr)
            assert digest(a=u.a, u=u.use) == proof["anchor"]
            status.update(measure(fr.ids, actual, p, new, u.a, u.use))
            for tag, candidate in (additional or {}).items():
                assert tag not in status["scores"]
                np.testing.assert_array_equal(
                    candidate[~batch["active"]], p[~batch["active"]]
                )
                extra = measure(fr.ids, actual, p, candidate, u.a, u.use)
                assert extra["scores"]["joint"] == status["scores"]["joint"]
                status["scores"][tag] = extra["scores"]["primary"]
    return status


def measure(ids, actual, p, new, anchor, eligible):
    assert len(ids) == len(set(ids)) and set(actual) <= set(ids)
    assert p.shape == new.shape == (
        len(ids),
        24,
    ) and anchor.shape == eligible.shape == (len(ids),)
    assert all(len(row) == 24 for row in actual.values())
    assert np.isfinite(p).all() and np.isfinite(new).all()
    y = np.array([actual.get(i, [np.nan] * 24) for i in ids], float)
    valid = np.isfinite(y).all(1)
    assert valid.sum() == len(actual) > 0
    a = y[valid].sum(0)
    scores = {}
    for model, pred in zip(PICK, (p, new), strict=True):
        err = pred[valid].sum(0) - a
        scores[model] = {
            "net_mwh": float(err.sum()),
            "hourly_abs": float(abs(err).sum()),
            "daily_pct": float(100 * abs(err.sum()) / a.sum()) if a.sum() > 0 else None,
            "hourly_pct": float(100 * abs(err).sum() / a.sum())
            if a.sum() > 0
            else None,
        }
    use = valid & eligible
    info = {"measured_mwh": float(a.sum()), "scores": scores, "voters": int(use.sum())}
    if use.sum() >= pp.MIN_COHORT:
        x = y[use].sum(1)
        aa = anchor[use]
        info.update(
            observed_move=float(pp.votes(x, aa).mean()),
            observed_residual=float(pp.votes(x - p[use].sum(1) + aa, aa).mean()),
        )
    return info


def past_forecasts(rec, earlier, models, *, return_adjustment=False):
    """Pair original targets with pre-existing 11:00 data only. A sensitivity check."""
    fr, m, p = rec["fr"], rec["m"], rec["p"]
    h = History()
    h.issued = []
    for past in earlier:
        if past.day >= fr.day:
            break
        assert past.t < fr.t
        h.advance(past)
        h.issued.append((past.day, past.fc))
    variants, days = temperature.adjust(fr, h)
    assert all(t <= str(fr.end) for t in days)
    base = dict(zip(layers.PARTS, rec["info"], strict=True))
    fit = models[STOP, (fr.day - fr.end).days]
    changes = [0.0]
    shares = []
    for t in (fr.fc, variants["hour"], variants["full"]):
        u = pp.Population(replace(fr, fc=t))
        np.testing.assert_array_equal(u.use, rec["z"]["eligible"])
        wx = fit.predict(u)[pp.FAMILY.index("weather"), 0]
        shares.append(float(wx))
        amount = (
            base["step"]
            + base["clean"]
            + 0.25 * base["rest_size"] * base["rate"] * (wx - base["embedded"])
        )
        changes.append(amount)
    lv = signals.apply_level(fr, m, p, np.array(changes))
    np.testing.assert_allclose(lv[:2], rec["levels"], atol=1e-12, rtol=0)
    details = {
        "pairs": len(days),
        "last": days[-1] if days else None,
        "shares": shares,
        "digest": digest(levels=lv, dates=np.array(days)),
    }
    return (lv, details, variants["hour"]) if return_adjustment else (lv, details)


def run():
    with archive.workspace(), reader() as c:
        check(c)
        bank = frames.load_bank()
        edits, loads, track = normal.plan(bank, c)
        assert track == read(basis.PRIOR)["source"]
        fit, models = learn(bank, loads)
        sensitivity = forecast_observation(c, fit, models)
        originals = list(old_cards(c, edits, fit, models))
        history = [fr for fr, *_ in basis.december()]
        checks = [past_forecasts(r, history, models) for r in originals]
        raw, _ = basis.labels()
        daily = defaultdict(list)
        second = defaultdict(list)
        records = []
        for rec, (lv, info) in zip(originals, checks, strict=True):
            fr = rec["fr"]
            y = basis.actual(fr, raw)
            g = np.isfinite(y).all(1)
            scoring = trial.score_row(fr, rec["m"], rec["p"], g, y, rec)
            daily[str(fr.day)].append(scoring)
            second[str(fr.day)].append(
                trial.score_row(fr, rec["m"], rec["p"], g, y, {"levels": lv})
            )
            records.append(rec["proof"])
        assert len(daily) == 8
        options = {
            k: trial.score([r[j] for r in daily.values()], PICK)
            for k, j in (("first", 0), ("last", -1))
        }
        for k, r in options.items():
            print(k, [v["hourly"] for v in r["models"].values()])
        save(
            archive.OUT / "vintages.json",
            {"records": records, "options": options, "shadow": hashfile(STAMP)},
        )
        revised = {
            k: trial.score([r[j] for r in second.values()], (*PICK, "hour", "full"))
            for k, j in (("first", 0), ("last", -1))
        }
        for k, scores in revised.items():
            for tag in PICK:
                np.testing.assert_allclose(
                    scores["models"][tag]["hourly"],
                    options[k]["models"][tag]["hourly"],
                    atol=1e-10,
                    rtol=0,
                )
        save(
            archive.OUT / "vintage_weather.json",
            {
                "targets": hashfile(archive.OUT / "vintages.json"),
                "sealed_sensitivity": sensitivity,
                "pairs": [info for _, info in checks],
                "results": revised,
            },
        )
        event_review.review(bank, raw, originals, checks)


if __name__ == "__main__":
    run()
