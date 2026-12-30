"""Frozen Hainan challenger. Only the two largest historical weekly swings may change."""

from datetime import date, datetime

from ..forecast import periods, similar
from ..markets.hainan.profile_roster import PORTFOLIO, active_profiles
from . import pattern_inputs, similar_base, similar_convergence, similar_profile
from .load_patterns import DAY
from .similar_decision import NoReference

VERSION = "hn_weekday_temperature_v1"
PARAMETERS = {"users": 2, "min_pairs": 12, "min_days": 28, "ridge": 4, "blend": 0.5}


def batch_window(batch):
    """Use only the dates sealed in the original priority forecast."""
    origin = batch["origin"]
    day = date.fromisoformat(origin["day"])
    cutoff = datetime.fromisoformat(origin["cutoff"])
    end = date.fromisoformat(batch["load_through"])
    if batch["version"] != VERSION or not end < cutoff.date() < day:
        raise ValueError("需要有效的海南重点户冻结批次")
    return day, cutoff, end


def features(day, temperatures):
    import numpy as np

    return [1, *np.eye(7)[day.weekday()], *((np.array(temperatures) - 24) / 5)]


def ridge(x, y):
    """Shared weekday/temperature regression. Leave only the intercept unpenalized."""
    import numpy as np

    penalty = np.diag([0] + [PARAMETERS["ridge"]] * (x.shape[1] - 1))
    return np.linalg.solve(x.T @ x + penalty, x.T @ y)


def predict(window, baseline):
    import numpy as np

    day, end = window.day, window.end
    if not end < window.cutoff.date() < day:
        raise ValueError("重点户训练窗口越界")
    calendar = window.calendar
    raw = {
        u: similar_profile.raw_history(window.history, window.valid, u, end)
        for u in window.cities
    }
    ranked = []
    for u, curves in raw.items():
        pairs = [
            t
            for t in sorted(curves)
            if t - 7 * DAY in curves and calendar[t] == calendar[t - 7 * DAY]
        ]
        if len(pairs) < PARAMETERS["min_pairs"]:
            continue
        weekly = np.array([curves[t] for t in pairs], float) - np.array(
            [curves[t - 7 * DAY] for t in pairs], float
        )
        ranked.append((float(np.abs(weekly).sum(1).mean()), u, len(pairs)))

    result, evidence = dict(baseline), {}
    for swing, u, count in sorted(ranked, key=lambda item: (-item[0], item[1]))[
        : PARAMETERS["users"]
    ]:
        city = window.cities[u]
        info = evidence[u] = {"city": city, "weekly_mwh": swing, "pairs": count}
        if u not in baseline or not any(map(float, baseline[u])):
            info["skip"] = "缺样或零预测"
            continue
        forecast = window.issued.get(city, {}).get(day)
        if not forecast:
            info["skip"] = "城市预报不足"
            continue
        if any(
            datetime.fromisoformat(forecast[k]) > window.cutoff
            for k in ("issued_at", "available_at")
        ):
            raise ValueError("城市气温预报晚于资料截止")
        observed = window.observed.get(city, {})
        dates = sorted(
            t
            for t in raw[u]
            if t in observed and calendar[t] in ("一", "六", "日", "工")
        )
        info["training_dates"] = dates
        if len(dates) < PARAMETERS["min_days"]:
            info["skip"] = "训练天数不足"
            continue
        x = np.array([features(t, observed[t]) for t in dates])
        y = np.array([raw[u][t] for t in dates], float)
        coef = ridge(x, y)
        fitted = (features(day, forecast["blocks"]) @ coef).clip(min=0)
        weight = PARAMETERS["blend"]
        curve = (1 - weight) * np.array(baseline[u], float) + weight * fitted
        if not np.isfinite(curve).all() or curve.shape != (24,):
            raise ValueError("重点户曲线无效")
        # Mark extrapolation without clipping or retuning the frozen forecast.
        limits = list(zip(*(observed[t] for t in dates), strict=True))
        info.update(
            forecast=forecast,
            regression=fitted.tolist(),
            outside_blocks=[
                6 * i
                for i, (values, temp) in enumerate(
                    zip(limits, forecast["blocks"], strict=True)
                )
                if not min(values) <= temp <= max(values)
            ],
        )
        result[u] = [format(v, ".12f") for v in curve]
    return result, evidence


def prepare(conn, day, cutoff, *, include_ranked=False, base_only=False, pinned_batches=None):
    lead = (day - cutoff.date()).days
    if lead not in range(1, 8):
        raise ValueError("海南研究只支持提前 1 至 7 天")
    limit = similar_convergence.LIMIT if lead == 1 else periods.MULTI_DAY_MAX_GAP_DAYS
    source, roster = pattern_inputs._inputs(conn, "hainan", PORTFOLIO, day, cutoff, None)
    if not roster["members"]:
        raise NoReference("roster", f"{day:%Y-%m} 交付名单为空")
    pack, window = similar_base.operational(
        conn, "hainan", PORTFOLIO, day, cutoff, max_gap_days=limit, pinned_batches=pinned_batches,
        inputs=(source, roster),
    )
    if pack["pool_trial"]["status"] != "trial":
        raise NoReference("weather", "可比气象候选不足，保留缺口")
    rows, meta = similar.from_pack(
        roster, pack, window.history, window.valid, similar_convergence.VERSION, limit
    )
    baseline = {r["user_code"]: r["values"] for r in rows if not r["gap"]}
    profiles = active_profiles(roster)
    batch = {
        "version": VERSION,
        "parameters": PARAMETERS,
        "market": "hainan",
        "portfolio": PORTFOLIO,
        "origin": window.origin,
        "source": window.source,
        "load_through": str(window.end),
        "members": len(rows),
        "max_gap_days": limit,
        "methods": {"workbench": similar_convergence.VERSION},
        "curves": {"workbench": baseline},
        "baseline": "workbench",
        "missing": {r["user_code"]: r["gap"] for r in rows if r["gap"]},
        "zeroed": {
            r["user_code"]: r["zero_dates"] for r in rows if r.get("zero_dates")
        },
        "month_absent": pack["month_absent"],
        "roster_rule": pack["roster_rule"],
        "plan": meta["similar_days"],
        "reference_source": meta["reference_source"],
    }
    if references := {r["user_code"]: r["january_reference"] for r in rows if "january_reference" in r}:
        batch["january_references"] = references
    if not base_only:
        priority, evidence = predict(window, baseline)
        for code, item in evidence.items():
            mapping = profiles.get(code, {}).get("account_cities") or {}
            item["city_count"] = len(set(mapping.values()) - {None})
        batch["evidence"] = evidence
        batch["methods"]["priority"] = VERSION
        batch["curves"]["priority"] = priority
    if include_ranked:
        batch["reference_weights"] = {
            r["user_code"]: r["reference_weights"] for r in rows if r.get("reference_weights") and not r["gap"]
        }
        batch["ranked_users"] = list(batch["reference_weights"])
    return batch, window, profiles
