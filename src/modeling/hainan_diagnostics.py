"""Read-only V4 ablations. No alternative here is a selectable forecast."""

from collections import defaultdict
from datetime import date

from . import hainan_layered as layered
from . import hainan_run_hours as run
from . import similar_profile
from .hainan_run_hours import SITE_G
from .hainan_watch import SITE_A, SITE_B
from .load_patterns import DAY

SHARE_WINDOWS = (14, 28, 42)
LARGE_DAILY_MWH = 10
COMMERCIAL = {"住宿和餐饮业", "批发和零售业", "房地产业", "租赁和商务服务业",
              "居民服务、修理和其他服务业", "文化、体育和娱乐业"}


def effects(batch, actual):
    """Return additive errors on the same scored cohort, keeping V4 hourly shares."""
    import numpy as np

    decisions = batch["layered"]["decisions"]
    users = sorted(actual)
    original = np.array([batch["curves"][layered.METHOD][u] for u in users], float)
    totals = original.sum(1)
    temperature = np.zeros(len(users))
    reduction = np.zeros(len(users))
    for i, u in enumerate(users):
        info = decisions[u]
        if info.get("industry") in COMMERCIAL and info["mode"] == "temperature":
            temperature[i] = layered.PARAMETERS["temperature_weight"] * (info["fitted"] - info["weekday"])
        if u != SITE_G and info.get("age", 0) >= 3:
            weight = 0.5 if info["age"] >= 7 else 0.25
            reduction[i] = weight * min(0., info["recent"] - totals[i])

    shares = np.divide(original, totals[:, None], out=np.zeros_like(original), where=totals[:, None] > 0)
    y = np.array([actual[u] for u in users], float)
    result = {"energy": float(y.sum())}
    for key, delta in (("v4", 0.), ("weekday_only", -temperature),
                       ("half_temperature", -temperature / 2), ("reduce_industrial", reduction)):
        errors = original + shares * np.asarray(delta).reshape(-1, 1) - y
        result[key] = [float(value) for value in (
            abs(errors.sum(1)).sum(), abs(errors.sum()), abs(errors).sum(), abs(errors.sum(0)).sum()
        )]

    # The realized state is used only after all forecasts have been formed.
    for i in np.flatnonzero(reduction < -1e-8):
        observed = y[i].sum()
        key = "recovered" if observed >= decisions[users[i]]["threshold"] else "still_low"
        before = totals[i] - observed
        after = before + reduction[i]
        result[key + "_count"] = result.get(key + "_count", 0) + 1
        for suffix, change in (("_absolute", abs(after) - abs(before)),
                               ("_under", max(-after, 0.) - max(-before, 0.))):
            result[key + suffix] = result.get(key + suffix, 0.) + float(change)
    return result


def summarize(rows):
    """Positive loss deltas mean worse. Undershooting counts twice only in the stress test."""
    groups = defaultdict(list)
    for row in rows:
        if "effects" in row:
            groups[row["lead"]].append(row["effects"])
    output = []
    for lead, parts in sorted(groups.items()):
        energy = sum(p["energy"] for p in parts)
        item = {"lead": lead, "batches": len(parts), "energy": energy}
        for key in ("v4", "weekday_only", "half_temperature", "reduce_industrial"):
            item[key] = dict(zip(
                ("user_daily", "portfolio_daily", "user_hourly", "portfolio_hourly"),
                (100 * sum(v) / energy if energy else None for v in zip(*(p[key] for p in parts), strict=True)),
                strict=True,
            ))
        for group in ("recovered", "still_low"):
            count, error, under = (sum(p.get(group + suffix, 0) for p in parts)
                                   for suffix in ("_count", "_absolute", "_under"))
            item[group] = {"count": count, "absolute_delta_mwh": error,
                           "under_delta_mwh": under, "double_under_delta": error + under}
        output.append(item)
    return output


def _redistribute(base, history, width):
    """Preserve each block total, including when the historical block is empty."""
    import numpy as np

    original = base.reshape(-1, width)
    profile = history.sum(0).reshape(-1, width)
    energy = profile.sum(1, keepdims=True)
    return np.divide(profile * original.sum(1, keepdims=True), energy,
                     out=original.copy(), where=energy > 0).ravel()


def focus_plan(conn, batch, lead):
    """Only the replay caller uses this plan. No delivery labels are available here."""
    import numpy as np

    end = date.fromisoformat(batch["load_through"])
    curves = batch["curves"][layered.METHOD]
    if not {SITE_A, SITE_G} <= curves.keys():
        return {"missing": "缺少重点户预测"}
    h, b = (np.array(curves[u], float) for u in (SITE_A, SITE_G))
    try:
        history = run.batch_history(conn, batch, SITE_A, end - 41 * DAY)
        db = np.zeros(24)
        if lead > run.MAX_LEAD and b.sum() > 0:
            data = run.batch_history(conn, batch, SITE_G)
            if run.reduced(data):
                target = run.run_curve(data, run.SITE_G_THRESHOLD).sum()
                if target or not data[-run.RECENT:].any():
                    db = b * (target / b.sum() - 1)
    except run.HistoryUnavailable as exc:
        return {"missing": str(exc)}
    shifts = {f"days_{n}": _redistribute(h, history[-n:], 24) - h for n in SHARE_WINDOWS}
    shifts["within_6h"] = _redistribute(h, history, 6) - h
    return {"site_a": shifts, "site_g": db}


def focus_scores(plan, curves, actual, hours):
    """Use a paired cohort for both users and add signed hourly deltas before scoring."""
    import numpy as np

    if "missing" in plan:
        return plan
    if not {SITE_A, SITE_G} <= actual.keys():
        return {"missing": "缺少重点户实绩"}
    shifts, db = plan["site_a"], plan["site_g"]
    combined = dict(shifts, extend=db, joint=shifts["within_6h"] + db, joint_42=shifts["days_42"] + db)
    result = {}
    for key, user, deltas in (("site_a", SITE_A, shifts), ("site_g", SITE_G, {"extend": db}),
                              ("portfolio", None, combined)):
        if user:
            target = np.asarray(actual[user], float)
            err = np.asarray(curves[user], float) - target
        else:
            target = np.array([h["actual_mwh"] for h in hours], float)
            err = np.array([h["predicted_mwh"] for h in hours], float) - target
        result[key] = dict(energy=float(abs(target).sum()),
                           errors={k: (err + v).tolist() for k, v in dict(v4=0., **deltas).items()})
    return result


def focus_summary(rows):
    import numpy as np

    groups = defaultdict(list)
    for row in rows:
        for key, part in row.get("focus", {}).items():
            if key != "missing":
                groups[row["lead"], key].append(part)
    output = []
    for (lead, group), parts in sorted(groups.items()):
        energy = sum(p["energy"] for p in parts)
        for method in parts[0]["errors"]:
            errors = np.array([p["errors"][method] for p in parts])
            loss = float(abs(errors).sum())
            output.append(dict(lead=lead, group=group, method=method, days=len(parts), absolute=loss,
                               wape=100 * loss / energy if energy else None, bias_mwh=float(errors.sum())))
    return output


def block_plan(window, profiles, curves):
    """Select the same complete panel for all windows before reading delivery labels."""
    import numpy as np

    dates = [window.end - i * DAY for i in range(max(SHARE_WINDOWS))]
    weekend = window.day.weekday() >= 5
    comparable = [(d.weekday() >= 5) == weekend for d in dates[:28]]
    named = {SITE_A: "site_a", SITE_B: "site_b"}
    plan = {}
    for u, curve in curves.items():
        industry = profiles.get(u, {}).get("industry")
        group = named.get(u, "hospital" if industry == "卫生" else None)
        if u not in window.valid or (not group and industry not in COMMERCIAL):
            continue
        raw = similar_profile.raw_history(window.history, window.valid, u, window.end)
        if not all(d in raw for d in dates):
            continue
        history = np.array([raw[d] for d in dates], float)
        if not np.isfinite(history).all() or history.min() < 0:
            continue
        if not group:
            if history.sum() < LARGE_DAILY_MWH * len(dates):
                continue
            group = "hospitality" if industry == "住宿和餐饮业" else "commercial"
        base = np.asarray(curve, float)
        shifts = {n: _redistribute(base, history[:n], 6) - base for n in SHARE_WINDOWS}
        shifts["weekday_28"] = _redistribute(base, history[:28][comparable], 6) - base
        plan[u] = group, shifts
    return plan


def block_scores(plan, curves, actual, hours):
    return trial_scores(plan, curves, actual, hours, {"site_a": 42, "commercial": "weekday_28"})


def trial_scores(plan, curves, actual, hours, rules, *, individual=False):
    """Change only the indicated group. The combined trial uses all groups together."""
    import numpy as np

    users = sorted(plan.keys() & actual.keys())
    if not users:
        return {}
    residual = np.array([float(h["predicted_mwh"]) - float(h["actual_mwh"]) for h in hours])
    groups = defaultdict(list)
    errors = {}
    for u in users:
        groups[plan[u][0]].append(u)
        if individual:
            groups[u].append(u)
        errors[u] = np.asarray(curves[u], float) - np.asarray(actual[u], float)
    groups["all"] = users
    scores = {}
    for group, members in groups.items():
        energy = sum(abs(np.asarray(actual[u], float)).sum() for u in members)

        def score(shifts):
            losses = {u: float(abs(errors[u] + shifts.get(u, 0.)).sum()) for u in members}
            return dict(losses=losses, portfolio=float(abs(residual + sum(shifts.values())).sum()))

        methods = {"v4": score({})}
        for key in plan[members[0]][1]:
            methods[str(key)] = score({u: plan[u][1][key] for u in members})
        if group == "all" and rules:
            # Exploratory combination. The other groups retain V4.
            methods["targeted"] = score({
                u: plan[u][1][rules[plan[u][0]]] for u in members if plan[u][0] in rules
            })
        scores[group] = dict(energy=float(energy), methods=methods)
    return scores


def block_summary(rows, field="blocks"):
    """Pool losses before computing WAPE and count each user once per lead."""
    output = []
    groups = defaultdict(list)
    for row in rows:
        for group, score in row.get(field, {}).items():
            groups[row["lead"], group].append((score, float(row["scores"][layered.METHOD]["energy"])))
    for (lead, group), parts in sorted(groups.items()):
        energy = sum(p["energy"] for p, _ in parts)
        portfolio = sum(e for _, e in parts)
        for key in parts[0][0]["methods"]:
            saved = defaultdict(float)
            loss = combined = 0.
            for p, _ in parts:
                method = p["methods"][key]
                combined += method["portfolio"]
                for u, value in method["losses"].items():
                    loss += value
                    saved[u] += p["methods"]["v4"]["losses"][u] - value
            output.append(dict(lead=lead, group=group, method=key, days=len(parts),
                               users=len(saved), improved=sum(v > 1e-8 for v in saved.values()),
                               worsened=sum(v < -1e-8 for v in saved.values()),
                               user_wape=100 * loss / energy if energy else None,
                               portfolio_wape=100 * combined / portfolio if portfolio else None))
    return output


def cold_plan(window, batch):
    """Transfer V4 reference weight only for as-of temperature routes outside SiteB."""
    import numpy as np

    from . import hainan_hourly as hourly
    from . import similar_convergence as pool

    groups = {}
    decisions = batch["layered"]["decisions"]
    for user, decision in decisions.items():
        if user == SITE_B or decision["mode"] != "temperature":
            continue
        industry = decision.get("industry")
        if industry in COMMERCIAL:
            groups[user] = "commercial"
        elif industry == "卫生":
            groups[user] = "hospital"

    cities = {window.cities[u] for u in groups}
    dates = [window.end - i * DAY for i in range(layered.PARAMETERS["daily_days"])]
    plans = batch["reference_weights"]
    required = set(dates) | {
        date.fromisoformat(d) for u in groups for segment in plans.get(u, ()) for d in segment
    }
    if max(required) > window.end or not window.end < window.cutoff.date() < window.day:
        raise ValueError("低温试验参考日或资料截止时间越界")
    observed = hourly._hourly_archive(window, cities, required, forecast=False)
    forecasts = hourly._hourly_archive(window, cities, {window.day}, forecast=True)
    plan, evidence = {}, {}
    for u, group in groups.items():
        city = window.cities[u]
        pred = np.asarray(batch["curves"][layered.METHOD][u], float)
        detail = evidence[u] = dict(group=group, city=city, weight=0.)
        plan[u] = group, {"dynamic": np.zeros(24)}
        if u not in plans:
            detail["skip"] = "未采用分时参考日池"
            continue
        history = observed[city]
        refs = {d: history.get(date.fromisoformat(d)) for segment in plans[u] for d in segment}
        forecast = forecasts[city].get(window.day)
        if forecast is None or any(v is None for v in refs.values()) or not all(d in history for d in dates):
            detail["skip"] = "原批次逐时气温不完整"
            continue
        reference = np.array(pool.blend(refs, np.zeros(24), plans[u]), float)
        cold, weight = hourly.cold_weight(np.stack([history[d] for d in dates]), forecast, reference)
        original = np.asarray(batch["curves"]["workbench"][u], float).sum()
        change = weight * (decisions[u]["fitted"] - original)
        if pred.sum() <= 0 or pred.sum() + change < 0 or not np.isfinite(change):
            raise ValueError("低温调权后的日电量无效")
        plan[u] = group, {"dynamic": pred * (change / pred.sum())}
        detail.update(cold=cold, weight=weight, change=float(change),
                      temp=float(forecast[hourly.ACTIVE].mean()),
                      reference=float(reference[hourly.ACTIVE].mean()))
    return plan, evidence
