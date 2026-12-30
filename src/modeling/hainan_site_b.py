"""Read-only SiteB experiment. Compare account cooling loads with frozen V4."""

from datetime import date, datetime

from ..local_db import local_connection
from ..markets import LOCAL, NoReceipt, read_snapshot
from ..portfolio.rosters import NoRosterBaseline
from . import hainan_forward as forward
from . import hainan_hourly as hourly
from . import hainan_layered as layered
from . import similar_convergence as pool
from .hainan_hourly import ACTIVE, cold_weight
from .hainan_watch import SITE_B
from .load_patterns import DAY
from .similar_decision import NoReference
from .similar_pairs import received_labels

DAYS = layered.PARAMETERS["daily_days"]


def separate(history, temperature, forecast, gap, *, quantile=0.1):
    """Fit nonnegative cooling slopes after removing weekday-hour means."""
    import numpy as np

    if (history.ndim != 3 or history.shape[0] != DAYS or history.shape[2] != 24
            or temperature.shape != (DAYS, 24) or forecast.shape != (24,)
            or gap < 1 or history.min() < 0
            or not all(np.isfinite(x).all() for x in (history, temperature, forecast))):
        raise ValueError("样本户B拆分需要连续完整的户号电量与逐小时气温")
    # A statistical cool-hour baseline, not a measured equipment minimum.
    floor = np.quantile(temperature, quantile, axis=0)
    exposure = np.maximum(temperature - floor, 0.)
    target = np.maximum(forecast - floor, 0.)

    def fit(amounts, temp):
        return hourly._hourly_fit(amounts, exposure, temp, gap)

    base = np.stack([fit(values, np.zeros(24)) for values in history.transpose(1, 0, 2)])
    full = np.stack([fit(values, target) for values in history.transpose(1, 0, 2)])
    pooled = fit(history.sum(1), target)
    return base, full - base, pooled


def reference_temperature(scores, totals, original, observed):
    """Use the original hour-boundary blending and verify the load reconstruction."""
    import numpy as np

    by_date = {date.fromisoformat(d): row["total"] for d, row in scores.items()}
    dates = by_date.keys() & totals.keys()
    plans = [pool.weights({d: by_date[d][i] for d in dates}, dates) for i in range(len(pool.SEGMENTS))]
    if not all(plans) or not np.allclose(
        np.array(pool.blend(totals, original, plans), float), original, rtol=0, atol=1e-8
    ):
        raise ValueError("样本户B参考日电量无法按原权重复现")
    return np.array(pool.blend(observed, np.zeros(24), plans), float)


def predict(conn, batch):
    """Construct candidates before reading any delivery-day label."""
    import numpy as np

    user = SITE_B
    origin = batch["origin"]
    day = date.fromisoformat(origin["day"])
    cutoff = datetime.fromisoformat(origin["cutoff"])
    end = date.fromisoformat(batch["load_through"])
    gap = (day - end).days
    if not end < cutoff.astimezone(LOCAL).date() < day:
        raise ValueError("结算日期或预测截止时间越界")
    dates = [end - i * DAY for i in reversed(range(DAYS))]
    scores = batch["plan"]["scores"]
    required = set(dates) | {date.fromisoformat(d) for d in scores}
    if max(required) > end:
        raise ValueError("参考日超过可见结算日期")
    meters, totals = hourly.history_rows(conn, user, origin["input_revision"], end, min(required))
    accounts = sorted(meters.get(end, {}))
    h = hourly.account_window(meters, totals, end, DAYS, accounts)
    info = batch["evidence"].get(user)
    if not info or not info.get("forecast") or not info.get("city"):
        raise NoReference("weather", "样本户B缺少可复核的市县预报批次")
    weights = {info["city"]: 1.}
    observed = hourly.temperatures(required, cutoff, weights, forecast=False)
    forecast = hourly.temperatures({day}, cutoff, weights, forecast=True)[day]
    if not np.allclose(forecast.reshape(4, 6).mean(1), info["forecast"]["blocks"], rtol=0, atol=1e-8):
        raise ValueError("气温预报与原批次不符")
    t = np.stack([observed[d] for d in dates])
    v4 = np.asarray(batch["curves"][forward.V4][user], float)
    original = np.asarray(batch["curves"]["workbench"][user], float)
    reference = reference_temperature(scores, totals, original, observed)
    cold, weight = cold_weight(t, forecast, reference)
    base, cooling, pooled = separate(h, t, forecast, gap)
    lower, increment, _ = separate(h, t, forecast, gap, quantile=0.)
    # V4 only forecasts the customer. Allocate its curve by same-weekday historical shares.
    peers = h[(gap - 1) % 7::7].sum(0)
    if (peers.sum(0) <= 0).any() or v4.sum() <= 0:
        raise ValueError("缺少可用于拆分样本户B预测的同星期电量")
    shares = peers / peers.sum(0)
    shape = v4 / v4.sum()
    decision = batch["layered"]["decisions"][user]
    if decision["mode"] != "temperature":
        weight = 0.
    fitted = decision.get("fitted", original.sum())
    fixed = v4 * shares
    split = base + cooling
    remaining = fixed - weight * original.sum() * shape * shares
    curves = {
        "v4": fixed,
        "dynamic": remaining + weight * fitted * shape * shares,
        "split": split,
        "minimum": lower + increment,
        "combined": remaining + weight * split,
        "pooled": pooled * shares,
        "level": split.sum() * shape * shares,
    }
    if any(not np.isfinite(v).all() or v.min() < -1e-9 for v in curves.values()):
        raise ValueError("样本户B候选电量无效")
    return dict(day=day, cutoff=cutoff, through=end, accounts=accounts, cold=cold, weight=weight,
                temperature=forecast, reference=reference, base=base, cooling=cooling, curves=curves)


def score(conn, batch, plan, score_at):
    """Substitute SiteB alone, then measure absolute errors after netting each hour."""
    import numpy as np

    day = plan["day"]
    v4 = batch["curves"][forward.V4]
    source, labels, _ = received_labels(
        conn, "hainan", day, score_at, batch["source"]["meter_scope"], sorted(v4)
    )
    if SITE_B not in labels:
        raise ValueError("样本户B交付日实绩缺失")
    meters, totals = hourly.history_rows(conn, SITE_B, source["revision"], day, day)
    actual = hourly.account_window(meters, totals, day, 1, plan["accounts"])[0]
    y = actual.sum(0)
    if not np.allclose(y, np.asarray(labels[SITE_B], float), rtol=0, atol=1e-8):
        raise ValueError("样本户B户号和评分实绩不一致")
    users = sorted(labels)
    observed = np.array([labels[u] for u in users], float)
    errors = np.array([v4[u] for u in users], float) - observed
    other = errors.sum(0) - errors[users.index(SITE_B)]
    losses = {}
    for method, accounts in plan["curves"].items():
        error = accounts.sum(0) - y
        net = other + error
        losses[method] = dict(account=abs(accounts - actual).sum(1), user=abs(error).sum(),
                              daily=abs(error.sum()), bias=error.sum(), portfolio=abs(net).sum(),
                              worst=abs(net).max(), active=abs(error[ACTIVE]).sum())
    return dict(**plan, lead=(day - plan["cutoff"].date()).days, actual=actual, losses=losses,
                covered=len(labels), energy=abs(observed).sum())


def replay(conn, start, end, score_at, leads=forward.LEADS):
    rows, missing = [], []
    for i in range((end - start).days + 1):
        day = start + i * DAY
        for lead in leads:
            cutoff = forward.replay_cutoff(day, lead)
            try:
                batch = forward.build(conn, day, cutoff)
                plan = predict(conn, batch)
            except (NoReceipt, NoRosterBaseline, NoReference) as exc:
                missing.append((day, lead, str(exc)))
                continue
            rows.append(score(conn, batch, plan, score_at))
    return rows, missing


def summary(rows):
    """Pool energy and losses across forecasts. Do not average daily percentages."""
    if not rows:
        return {}
    accounts = rows[0]["accounts"]
    if any(r["accounts"] != accounts for r in rows):
        raise ValueError("样本户B户号发生变化，须分开汇总")
    energy = sum(r["actual"].sum(1) for r in rows)
    portfolio = sum(r["energy"] for r in rows)

    def rate(loss, total):
        return 100 * loss / total if total else None

    result = {}
    for method in rows[0]["losses"]:
        items = [r["losses"][method] for r in rows]
        by_account = sum(x["account"] for x in items)
        result[method] = dict(
            account=[rate(e, y) for e, y in zip(by_account, energy, strict=True)],
            user=rate(sum(x["user"] for x in items), energy.sum()),
            daily=rate(sum(x["daily"] for x in items), energy.sum()),
            portfolio=rate(sum(x["portfolio"] for x in items), portfolio),
            worst=max(x["worst"] for x in items),
        )
    return result


def main():
    from collections import Counter

    start, end, now, leads = forward.study_arguments(__doc__)
    with read_snapshot(local_connection(), "hainan") as conn:
        rows, missing = replay(conn, start, end, now, leads)
    if missing:
        print("未参与对比", dict(Counter(reason for _, _, reason in missing)))
    if not rows:
        return
    groups = {f"D+{l}": [r for r in rows if r["lead"] == l] for l in leads}
    groups.update(全部=rows, 低温=[r for r in rows if r["cold"]], 其他=[r for r in rows if not r["cold"]])
    print("分组 样本 调权 方法", *(u[-4:] for u in rows[0]["accounts"]), "样本户B分时 样本户B日量 海南分时 组合最大单小时绝差MWh")
    for label, group in groups.items():
        for method, data in summary(group).items():
            metrics = [*data["account"], data["user"], data["daily"], data["portfolio"]]
            print(label, len(group), sum(r["weight"] > 0 for r in group), method,
                  *(f"{x:.4f}%" if x is not None else "—" for x in metrics), f'{data["worst"]:.3f}')


if __name__ == "__main__":
    main()
