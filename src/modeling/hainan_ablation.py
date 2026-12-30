"""Paired read-only removals. All inputs and routes precede settlement labels."""

from collections import defaultdict
from datetime import date

from . import hainan_layered as layered
from . import similar_convergence as pool
from . import similar_factors, similar_profile
from .load_patterns import DAY

RANKING = ("age", "temperature", "profile", "solar", "humidity", "rain", "weather")
EPS = 1e-8


def reference_trials(window, scores, ranked, baseline, profiles, site_g):
    """Re-rank the same eligible days, keep fallbacks, then reapply frozen V4."""
    inputs = {date.fromisoformat(k): v for k, v in scores.items()}
    if any(d > window.end for d in inputs):
        raise ValueError("消融候选日超过结算截止")
    curves = {}
    for u in ranked:
        raw = similar_profile.raw_history(window.history, window.valid, u, window.end)
        curves[u] = {d: list(map(float, raw[d])) for d in inputs if d in raw}

    def penalty(row, i, key):
        if key == "weather":
            return sum(row["weather"][i].values())
        if key in similar_factors.WEATHER:
            return row["weather"][i].get(key, 0.)
        return row[key]

    for key in RANKING:
        distances = [{d: row["total"][i] - penalty(row, i, key) for d, row in inputs.items()}
                     for i in range(len(pool.SEGMENTS))]
        changed = {}
        for u, values in curves.items():
            plans = [pool.weights(dist, values) for dist in distances]
            if not all(plans):
                raise ValueError("消融丢失了原分时选日样本")
            changed[u] = pool.blend(values, baseline[u], plans)
        yield "rank_" + key, layered.predict(window, profiles, changed, site_g)[0]


def layer_trials(window, profiles, baseline, v4, decisions):
    """Replace one term at a time. Return only affected users, plus a V1 control."""
    import numpy as np

    p = layered.PARAMETERS
    dates = [window.end - i * DAY for i in reversed(range(p["daily_days"]))]
    trials = {k: {} for k in (
        "daily", "weekday", "temperature", "shape", "pooled_shape", "day_type", "uniform_shape",
        "state", "low_days", "recent", "industrial", "both_guards", "site_g",
    )}
    for u, info in decisions.items():
        mode, kind = info["mode"], info["shape"]
        if mode == "keep":
            continue
        base, pred = np.asarray(baseline[u], float), np.asarray(v4[u], float)
        level, total = base.sum(), pred.sum()
        if not level or not total:
            continue
        share, original = pred / total, base / level
        if kind != "keep":
            trials["shape"][u] = original * total
            if kind != "weekday":
                trials["pooled_shape"][u] = original * total
        if mode == "temperature":
            trials["daily"][u] = share * level
            trials["weekday"][u] = share * (total - p["weekday_weight"] * (info["weekday"] - level))
            # Remove the temperature deviation only, retaining the weekday intercept.
            deviation = p["temperature_weight"] * (info["fitted"] - info["weekday"])
            trials["temperature"][u] = share * (total - deviation)
        if kind != "weekday" and mode not in ("state", "site_g"):
            continue
        raw = similar_profile.raw_history(window.history, window.valid, u, window.end)
        h = np.array([raw.get(d, [np.nan] * 24) for d in dates], float)
        if kind == "weekday":
            delta = layered._share(h[-p["shape_days"]:]) - original
            trials["day_type"][u] = total * (original + p["day_weight"] * delta)
            trials["uniform_shape"][u] = total * (original + p["share_weight"] * delta)
        if mode not in ("state", "site_g"):
            continue
        profile = profiles.get(u, {})

        def daily(with_state, with_industry):
            data = profile if with_industry else dict(profile, industry=None)
            amount, _ = layered._daily(window, dates, data, window.cities[u], h.sum(1),
                                       with_state and kind == "state", level)
            return amount * share

        if mode == "site_g":
            trials["site_g"][u] = daily(True, True)
        else:
            trials["state"][u] = daily(False, True)
            if kind == "state":
                low, recent = layered._state_flags(h[-p["shape_days"]:].sum(1))
                if low and not recent:
                    trials["low_days"][u] = trials["state"][u]
                if recent and not low:
                    trials["recent"][u] = trials["state"][u]
            trials["industrial"][u] = daily(True, False)
            trials["both_guards"][u] = daily(False, False)
    return {"workbench": baseline, **trials}


def plan(window, profiles, batch, site_g):
    baseline = batch["curves"]["workbench"]
    result = layer_trials(window, profiles, baseline, batch["curves"][layered.METHOD],
                          batch["layered"]["decisions"])
    result.update(reference_trials(window, batch["plan"]["scores"], batch["ranked_users"],
                                   baseline, profiles, site_g))
    return result


def score(trials, v4, actual):
    """Use matched labels only. Combine signed errors before portfolio absolute loss."""
    import numpy as np

    users = sorted(actual)
    y = np.array([actual[u] for u in users], float)
    if y.shape != (len(users), 24) or not np.isfinite(y).all():
        raise ValueError("消融仅允许完整的逐户24小时实绩")
    original = np.array([v4[u] for u in users], float)
    methods = {}
    for name, replacements in {"v4": {}, **trials}.items():
        f = np.array([replacements.get(u, v4[u]) for u in users], float)
        if f.shape != (len(users), 24) or f.shape != y.shape or not np.isfinite(f).all():
            raise ValueError("消融预测缺段或非有限数值")
        error = f - y
        portfolio = error.sum(0)
        methods[name] = {
            "losses": dict(zip(users, abs(error).sum(1), strict=True)),
            "changed": {u for u, delta in zip(users, abs(f - original).sum(1), strict=True) if delta > EPS},
            "portfolio": float(abs(portfolio).sum()), "daily": float(abs(portfolio.sum())),
            "gross_daily": abs(error.sum(1)).sum(),
        }
    return {"energy": abs(y).sum(), "portfolio_energy": abs(y.sum(0)).sum(), "methods": methods}


def summarize(rows):
    """Report removal minus V4. One prediction per delivery date within each lead."""
    groups = defaultdict(list)
    for row in rows:
        if row.get("ablation"):
            groups[row["lead"]].append(row["ablation"])
    result = []
    for lead, parts in sorted(groups.items()):
        energy = sum(p["energy"] for p in parts)
        total = sum(p["portfolio_energy"] for p in parts)
        for key in parts[0]["methods"]:
            changed, losses = set(), defaultdict(float)
            portfolio, daily, gross, gross_daily = [], [], [], []
            for p in parts:
                v4, alt = p["methods"]["v4"], p["methods"][key]
                changed.update(alt["changed"])
                for user, loss in alt["losses"].items():
                    losses[user] += loss - v4["losses"][user]
                portfolio.append(alt["portfolio"] - v4["portfolio"])
                gross.append(sum(alt["losses"].values()))
                gross_daily.append(alt["gross_daily"])
                daily.append(alt["daily"])
            absolute = sum(p["methods"][key]["portfolio"] for p in parts)
            result.append(dict(
                lead=lead, method=key, days=len(parts), users=len(losses), affected=len(changed),
                improved=sum(1 for v in losses.values() if v < -EPS),
                worsened=sum(1 for v in losses.values() if v > EPS),
                user_wape=float(100 * sum(gross) / energy) if energy else None,
                portfolio_wape=float(100 * absolute / total) if total else None,
                user_daily=float(100 * sum(gross_daily) / energy) if energy else None,
                portfolio_daily=float(100 * sum(daily) / total) if total else None,
                improved_days=sum(1 for v in portfolio if v < -EPS),
                worsened_days=sum(1 for v in portfolio if v > EPS),
                user_delta_mwh=float(sum(losses.values())), portfolio_delta_mwh=float(sum(portfolio)),
                leave_one_out_min_mwh=float(sum(portfolio) - max(portfolio)) if len(parts) > 1 else None,
                leave_one_out_max_mwh=float(sum(portfolio) - min(portfolio)) if len(parts) > 1 else None,
            ))
    return result
