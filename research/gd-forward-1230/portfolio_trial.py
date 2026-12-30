"""Only the manual Guangdong research process imports the verified ordinary-day estimator."""

import hashlib
import json
import pickle
from dataclasses import replace
from datetime import date, datetime
from unittest.mock import patch

import as_issued
import cool
import data
import expiry
import frames
import layers
import numpy as np
import population as pp
import signals
import supplement
import weights_view as views
from data import BOOK, DAY, STOP, TRIO, WEIGHTS, M, check, f, fw, reader
from features import Features
from prepare import TRAINED, reference
from prepare import WEIGHTS as MODEL

from src.forecast import schedule
from src.modeling import guangdong_portfolio as study
from src.modeling.guangdong_outlook import unknown_absences
from src.versions import fingerprint, load_frozen

assert pp.MIN_COHORT == study.MIN_COHORT
METHODS = {k: f"gd_ordinary_20261229_{k}_v1" for k in study.METHODS}


def _models():
    if TRAINED is None:
        raise ValueError("研究源码不附带训练权重，无法执行定版推理")
    if not __debug__ or MODEL.is_symlink():
        raise ValueError("仅使用上轮已核验的本机研究归档，须启用断言")
    reference()
    raw = MODEL.read_bytes()
    if hashlib.sha256(raw).hexdigest() != TRAINED:
        raise ValueError("组合模型文件与已复核权重不符")
    fit, fits = pickle.loads(raw)
    assert fit.stop == STOP and all(ft.model.stop == STOP and ft.model.lag == k for k, ft in fits.items())
    return fit, {(STOP, k): ft for k, ft in fits.items()}


def _frame(conn, day, cutoff, source, roster):
    pack, w = f.similar_base.operational(
        conn, M, BOOK, day, cutoff, max_gap_days=f.similar_convergence.LIMIT, inputs=(source, roster)
    )
    if (
        pack["roster_rule"] != f.similar_base.MONTH_ABSENCE_RULE
        or unknown_absences(conn, pack, w)
        or pack["origin"]["snapshot_id"] != source["snapshot_id"]
    ):
        raise ValueError("工作台样本、计量范围或原始版本不符")
    rows, _ = f.similar.from_pack(roster, pack, w.history, w.valid, f.similar_convergence.VERSION)
    ids = np.array([u["user_code"] for u in rows])
    if list(ids) != sorted(roster["members"]) or any(r["gap"] for r in rows):
        raise ValueError("工作台与组合层需使用同一完整名单")
    loads = np.full((57 - (day - w.end).days, len(ids), 24), np.nan)
    for i, u in enumerate(ids):
        for d in w.valid.get(u, ()):
            assert day - 56 * DAY <= d <= w.end and d not in w.quarantine
            loads[(d - day).days + 56, i] = w.history[u][d]["amounts"]
    if not set(TRIO) <= fw.window_cities(w):
        return None
    met, fc, sources = data.day_weather(w)
    if not np.isfinite(met).all() or not np.isfinite(fc).all():
        return None
    base = np.array([r["values"] for r in rows], float)
    locked = np.array([bool(r.get("zero_dates") or r.get("month_absent")) for r in rows])
    fr = frames.Frame(day, cutoff, w.end, ids, loads, met, fc, base, locked)
    return fr, rows, pack, fw.window_cities(w), sources


def _references(fr, mask, rows):
    """Use exactly the weights reconstructed for this receipt. No retrospective reference cache."""
    days = [fr.end - j * DAY for j in range(len(fr.x))]
    index = {str(d): j for j, d in enumerate(days)}
    weights = np.zeros((len(rows), len(days), len(views.BRIDGE)))
    for i, u in enumerate(rows):
        if not mask[i]:
            continue
        if plans := u.get("reference_weights"):
            for j, part in enumerate(plans):
                for d, value in part.items():
                    weights[i, index[d], j] = value
        else:
            dates = u["reference_dates"]
            assert dates and len(dates) == len(set(dates))
            for d in dates:
                weights[i, index[d], :] = 1.0 / len(dates)
    hist = fr.x[::-1].transpose(1, 0, 2)
    good = np.isfinite(hist).all(-1)
    assert np.all(good | ~weights.any(-1)) and not (weights < 0).any()
    np.testing.assert_allclose(weights[mask].sum(1), 1, atol=1e-9, rtol=0)
    values = np.where(good[:, :, None], hist, 0.0)
    np.testing.assert_allclose(
        ((weights @ views.BRIDGE) * values).sum(1)[mask], fr.base[mask], atol=1e-7, rtol=0
    )
    kind = np.array([data.known_day_type(d, fr.t) for d in days])
    reg = np.array(
        [v in ("工", "一", "六", "日") and not signals.is_last(d) for d, v in zip(days, kind, strict=True)]
    )
    return views.View(
        weights,
        values @ views.BRIDGE.T,
        days,
        kind,
        reg,
        data.known_day_type(fr.day, fr.t),
        good,
        fr.base.sum(1),
        np.array([r.get("reference_fallback", "weighted") for r in rows]),
    )


def _adjust(fr, cities):
    """Rebuild the past 21 D-1 11:00 weather vintages. Limit observations to the visible load end."""
    path = data.weather_directory(M) / "weather_forecasts.csv.gz"
    errors, used = [], {}
    for d in data.dates(fr.end - 20 * DAY, fr.end):
        limit = frames.issue(d, 11)
        selected = {d - DAY: {}, d: {}}
        receipts = {}
        for target, src, cells in fw.batches(path, set(selected), limit, cities, forecast=True):
            assert (
                datetime.fromisoformat(src["issued_at"])
                <= datetime.fromisoformat(src["available_at"])
                <= limit
            )
            for city in TRIO:
                if city not in selected[target] and (hourly := fw.city_rows(cells, city)):
                    selected[target][city] = hourly
                    receipts[str(target), city] = src
        if any(set(part) != set(TRIO) for part in selected.values()):
            continue
        past = np.stack([fw.aggregate(part, WEIGHTS)["temperature"] for part in selected.values()])
        j = (d - fr.day).days + 56
        errors.append(fr.met[j - 1 : j + 1, :, 0] - past)
        used[str(d)] = fingerprint(sorted(receipts.items()))
    if len(used) < 4:
        return None, used
    adj = fr.fc.copy()
    adj[:, :, 0] += np.clip(0.5 * np.mean(errors, axis=0), -2.0, 2.0)
    return adj, used


def _infer(fr, rows, adj):
    fit, fits = _models()
    models = {k: v.model for k, v in fits.items()}
    # The sealed replay maps December to STOP and reads evidence from its discarded scratch tree.
    # Bind the same fold and the live receipt for this call only. Never mutate a signed source file.
    assert STOP <= fr.end and fr.day >= frames.FOLDS[-1][0]
    folds = (*frames.FOLDS[:-1], (frames.FOLDS[-1][0], max(fr.day, frames.FOLDS[-1][1]), STOP))
    with (
        patch.object(frames, "FOLDS", folds),
        patch.object(expiry, "evidence", lambda f, m, _: _references(f, m, rows)),
    ):
        card = as_issued.forecast_pair(fr, fit, models, False, include_splits=False)
        parts = dict(zip(layers.PARTS, card["info"], strict=True))
        trained = fits[STOP, (fr.day - fr.end).days]
        adjusted = pp.Population(replace(fr, fc=adj))
        share = trained.model.predict(adjusted)[pp.FAMILY.index("weather"), 0]
        result = cool.estimate(fr, adj, card["z"], parts, np.array([parts["modeled"], share]), trained)
    levels = signals.apply_level(fr, card["m"], card["p"], result["shifts"])
    factors = {k: float(levels[cool.METHODS.index("primary" if k == "stable" else k)]) for k in study.METHODS}
    assert abs(factors["stable"] - card["levels"][1]) < 1e-10
    return card, factors


def _record(fr, joint, mask, factors, roster, source, weather, history, workbench, eligible):
    np.testing.assert_array_equal(joint[~mask], fr.base[~mask])
    assert np.isfinite(joint).all() and (joint[mask] >= 0).all() and not (mask & fr.lock).any()
    evidence = {
        "workbench": workbench,
        "training": TRAINED,
        "train_through": str(STOP),
        "inputs": fr.signature(),
        "weather": fingerprint(weather),
        "weather_at": max(s["available_at"] for _, s in weather),
        "roster": fingerprint(roster["sources"]),
        "roster_at": max(s["known_at"] for s in roster["sources"]),
        "weather_pairs": len(history),
        "last_pair": max(history),
        "pair_sources": fingerprint(history),
        "eligible": eligible,
    }
    return {
        "day": fr.day,
        "cutoff": fr.t,
        "through": fr.end,
        "source": source,
        "methods": METHODS.copy(),
        "evidence": evidence,
        "roster_rule": f.similar_base.MONTH_ABSENCE_RULE,
        "protected": fr.ids[~mask].tolist(),
        "joint": {str(u): list(map(str, curve)) for u, curve in zip(fr.ids, joint, strict=True)},
        "factors": factors,
        "adjustable_mwh": float(fr.base[mask].sum()),
    }


def _observation(conn):
    """Read both December 30 originals. New predictions are never substituted for these curves."""
    first, batch, joint, old = as_issued.verify_observation()
    extra, revised = supplement.verify()
    proof = first["sealed"]
    day, cutoff = as_issued.FUTURE, data.ASOF
    source, roster = f.pattern_inputs._inputs(conn, M, BOOK, day, cutoff, None)
    fr, rows, _, cities, weather = _frame(conn, day, cutoff, source, roster)
    assert (source["revision"], source["available_at"]) == (proof["revision"], proof["receipt"])
    assert fr.signature() == proof["inputs"] and fingerprint(weather) == proof["weather"]
    assert fingerprint(roster["sources"]) == proof["roster"]
    np.testing.assert_array_equal(fr.ids, batch["ids"])
    np.testing.assert_array_equal(fr.base, batch["base"])
    population = pp.Population(fr)
    assert data.digest(a=population.a, u=population.use) == proof["anchor"]
    adj, history = _adjust(fr, cities)
    assert len(history) == extra["sealed"]["paired"]["pairs"] and max(history) == str(fr.end)
    factors = {
        "joint": 1.0,
        "primary": proof["factor"],
        **{k: v["factor"] for k, v in extra["sealed"]["models"].items()},
    }
    record = _record(
        fr,
        joint,
        batch["active"],
        factors,
        roster,
        source,
        weather,
        history,
        as_issued.paired.RECEIPT,
        int(population.use.sum()),
    )
    record["evidence"]["originals"] = [as_issued.ORIGINAL_SHA, supplement.SHA]
    record["methods"]["primary"] = "gd_ordinary_20261229_primary_before_tie_margin"
    record["observation"] = {
        k: first["generated"] if k in ("joint", "primary") else extra["generated"] for k in factors
    }
    return record, (fr, rows, adj), {"joint": joint, "primary": old, **revised}


def capture(root, day):
    now = f._clock()
    cutoff = schedule.cutoff_at({"cutoff": schedule.DEFAULT_CUTOFF}, day - DAY)
    base = {"day": str(day), "cutoff": cutoff.isoformat()}
    if day != now.date() + DAY or now < cutoff:
        raise ValueError("组合固定留样须在前日截止后、交付日开始前进行")
    if block := study.calendar_block(day, cutoff):
        return dict(base, status=block)
    paths = [
        p
        for folder in study.SCOPE.folders(root, "batches")
        for p in (folder / str(day)).glob("daily-fixed-*/forecast.json.gz")
    ]
    prior = study.path_for(root, day)
    if not paths and not prior.exists():
        return dict(base, status="no_fixed_workbench")
    if len(paths) != 1:
        raise ValueError("缺少唯一的同日工作台固定批")
    b = load_frozen(paths[0])
    origin = b["origin"]
    study.scores._check_time(origin, b["frozen_at"], now)
    if (
        not b.get("fixed_cutoff")
        or (b["market"], b["portfolio"], b["kind"]) != (M, BOOK, "daily")
        or origin["day"] != str(day)
        or datetime.fromisoformat(origin["cutoff"]) != cutoff
        or b["roster_rule"] != f.similar_base.MONTH_ABSENCE_RULE
    ):
        raise ValueError("工作台留样与组合协议不符")
    stamp = fingerprint(b)
    lag = (day - date.fromisoformat(b["load_through"])).days
    base.update(
        through=b["load_through"], lag_days=lag, roster=b["members"], input_revision=origin["input_revision"]
    )
    if prior.exists():
        saved = load_frozen(prior)
        study._expand(saved, now)
        if saved["origin"]["evidence"]["workbench"] != stamp or saved["methods"] != METHODS:
            raise ValueError("原工作台批次或研究方法变化，保留原组合留样")
        return dict(base, status="existing")
    if b["missing"] or "workbench" not in b["curves"]:
        return dict(base, status="incomplete_workbench")
    if b["methods"]["workbench"] != "reference_pool_v1":
        raise ValueError("固定工作台方法已变化，须重新评估")
    if lag not in study.LAGS:
        return dict(base, status="unsupported_lag")
    if b["members"] < pp.MIN_COHORT:
        return dict(base, status="insufficient_cohort", minimum=pp.MIN_COHORT)
    with reader() as conn:
        check(conn)
        source, roster = f.pattern_inputs._inputs(conn, M, BOOK, day, cutoff, None)
        if (
            source["revision"] != origin["input_revision"]
            or source["snapshot_id"] != origin["snapshot_id"]
            or source["available_at"] != b["source"]["available_at"]
        ):
            raise ValueError("固定批的结算版本变化，拒绝补冻")
        values = _frame(conn, day, cutoff, source, roster)
    if values is None:
        return dict(base, status="insufficient_weather")
    fr, rows, pack, cities, weather = values
    if (
        fr.end.isoformat() != b["load_through"]
        or json.loads(f.frozen_json(pack["origin"])) != origin
        or b["curves"]["workbench"] != {u["user_code"]: u["values"] for u in rows}
    ):
        raise ValueError("工作台日期、名单、资料批次或原预测已变化")
    eligible = int(pp.Population(fr).use.sum())
    if eligible < pp.MIN_COHORT:
        return dict(base, status="insufficient_cohort", eligible=eligible, minimum=pp.MIN_COHORT)
    if not Features(fr).active.any():
        return dict(base, status="no_eligible_users")
    adj, history = _adjust(fr, cities)
    if adj is None:
        return dict(base, status="insufficient_weather", pairs=len(history))
    card, factors = _infer(fr, rows, adj)
    inputs = _record(fr, card["p"], card["m"], factors, roster, source, weather, history, stamp, eligible)
    study.retain(root, **inputs, now=f._clock())
    return dict(base, status="frozen", eligible=eligible)
