"""Read-only V4 replay of persistent within-day share errors, in MWh."""

from datetime import date, datetime
from functools import lru_cache

from ..local_db import local_connection
from ..markets import LOCAL, NoReceipt, read_snapshot
from ..portfolio.rosters import NoRosterBaseline
from . import hainan_forward as forward
from .similar_decision import NoReference
from .hainan_watch import SITE_A
from .load_patterns import DAY
from .similar_factors import SEGMENTS
from .similar_pairs import received_labels

WINDOW = 7
MIN_DAYS = 3
MIN_BIAS = 0.01
MAX_MOVE = 0.02


def shares(values):
    """An incomplete, negative or zero day cannot establish a share."""
    import numpy as np

    x = np.asarray(values, float)
    if x.shape != (24,) or not np.isfinite(x).all() or x.min() < 0 or not x.sum():
        return None
    return np.add.reduceat(x, [a for a, _ in SEGMENTS]) / x.sum()


def adjust(values, history, *, strategy="persistent"):
    """Match over- and under-allocated bands. History is newest first, in calendar days."""
    import numpy as np

    current = shares(values)
    if current is None:
        return None
    errors, observed = [], []
    for predicted, actual in history:
        p, y = shares(predicted), shares(actual)
        if p is None or y is None:
            break
        errors.append(p - y)
        observed.append(y)
        if len(errors) == WINDOW:
            break
    n = len(errors)
    if n < MIN_DAYS:
        return None
    errors = np.array(errors)
    bias = np.median(errors, axis=0)
    consistent = (errors * bias > 0).sum(axis=0) * 3 > 2 * n
    bias = np.where(consistent & (abs(bias) >= MIN_BIAS), bias, 0.)
    if strategy == "morning":
        # Specific diagnostic: 10–15 to 06–10 only, requiring both signals.
        bias = np.array([0., min(0., bias[1]), max(0., bias[2]), 0., 0.])
    elif strategy == "bounded":
        # Do not push today past the typical realized band share.
        gap = current - np.median(observed, axis=0)
        bias = np.sign(bias) * np.maximum(0., np.minimum(abs(bias), np.sign(bias) * gap))
    elif strategy != "persistent":
        raise ValueError("未知分时调整策略")
    give = np.clip(bias, 0., current)
    take = np.where(current > 0, np.maximum(-bias, 0.), 0.)
    moved = min(MAX_MOVE, 0.5 * give.sum(), 0.5 * take.sum())
    if moved <= 1e-12:
        return None
    change = moved * (take / take.sum() - give / give.sum())
    out = np.array(values, float)
    total = out.sum()
    for i, (a, b) in enumerate(SEGMENTS):
        if change[i]:
            out[a:b] *= 1 + change[i] / current[i]
    if out.min() < 0 or not np.isclose(out.sum(), total, rtol=0, atol=1e-9):
        raise ValueError("分时调整后电量为负或日总量不守恒")
    return out


def candidates(base, pairs):
    """Compare cohort-wide and isolated transfers using exactly the same history."""
    def history(user):
        return ((p.get(user), y.get(user)) for p, y in pairs)

    methods = {"v4": base}
    for key in ("persistent", "bounded"):
        curves = base.copy()
        if len(pairs) >= MIN_DAYS:
            for user, values in base.items():
                candidate = adjust(values, history(user), strategy=key)
                if candidate is not None:
                    curves[user] = candidate
        methods[key] = curves
    methods["ev_only"] = base.copy()
    methods["morning"] = base.copy()
    methods["others"] = methods["persistent"].copy()
    if SITE_A in base:
        methods["ev_only"][SITE_A] = methods["persistent"][SITE_A]
        methods["others"][SITE_A] = base[SITE_A]
        morning = adjust(base[SITE_A], history(SITE_A), strategy="morning")
        if morning is not None:
            methods["morning"][SITE_A] = morning
    return methods


def _forecast(conn, day, lead):
    cutoff = forward.replay_cutoff(day, lead)
    batch = forward.build(conn, day, cutoff)
    return batch["origin"], batch["load_through"], batch["curves"][forward.V4], batch["source"]["meter_scope"]


def replay(conn, start, end, score_at, leads=forward.LEADS):
    """Reuse only D+1 errors across leads, counting each delivery once per training window."""
    def forecast(day, lead):
        try:
            return _forecast(conn, day, lead)
        except (NoReference, NoReceipt, NoRosterBaseline) as exc:
            return str(exc)

    @lru_cache(maxsize=21)
    def daily(day):
        return forecast(day, 1)

    @lru_cache(maxsize=64)
    def pair(day, cutoff, scope, revision):
        past = daily(day)
        if isinstance(past, str):
            return None
        origin, _, pred, meter = past
        if meter != scope or datetime.fromisoformat(origin["cutoff"]) >= cutoff:
            raise ValueError("历史预测口径或截止时间不一致")
        source, actual, _ = received_labels(conn, "hainan", day, cutoff, scope, sorted(pred))
        if source["revision"] != revision:
            raise ValueError("历史误差与预测使用的到件修订不一致")
        return pred, actual

    for i in range((end - start).days + 1):
        day = start + i * DAY
        for lead in leads:
            batch = daily(day) if lead == 1 else forecast(day, lead)
            if isinstance(batch, str):
                yield dict(day=day, lead=lead, missing=batch)
                continue
            origin, through, base, scope = batch
            cutoff = datetime.fromisoformat(origin["cutoff"])
            last = date.fromisoformat(through)
            if not last < cutoff.date() < day < score_at.astimezone(LOCAL).date():
                raise ValueError("回测须使用截止前可见结算，交付日须已结束")
            pairs = []
            for j in range(WINDOW):
                previous = pair(last - j * DAY, cutoff, scope, origin["input_revision"])
                if previous is None:
                    break
                pairs.append(previous)
            methods = candidates(base, pairs)
            # Read the target only after every candidate has been computed.
            _, actual, issues = received_labels(conn, "hainan", day, score_at, scope, sorted(base))
            yield dict(day=day, lead=lead, cutoff=cutoff, through=last, pairs=len(pairs),
                       curves=methods, actual=actual, issues=issues)


def scores(row):
    """Return paired per-user and aggregate hour losses, including unchanged users."""
    import numpy as np

    users = sorted(row["actual"])
    if not users:
        return
    y = np.array([row["actual"][u] for u in users], float)
    baseline = np.array([row["curves"]["v4"][u] for u in users], float)
    ev = users.index(SITE_A) if SITE_A in users else None
    for key, curves in row["curves"].items():
        x = np.array([curves[u] for u in users], float)
        errors = x - y
        portfolio = errors.sum(0)
        loss = abs(errors).sum(1)
        changed = abs(x - baseline).sum(1) > 1e-9
        yield dict(day=row["day"], lead=row["lead"], method=key, energy=float(abs(y).sum()),
                   changed={u for u, active in zip(users, changed) if active},
                   gross=float(loss.sum()), absolute=float(abs(portfolio).sum()),
                   worst=float(abs(portfolio).max()), losses=dict(zip(users, loss)),
                   ev=float(loss[ev]) if ev is not None else None,
                   ev_energy=float(abs(y[ev]).sum()) if ev is not None else 0.)


def main():
    from collections import Counter, defaultdict

    start, end, now, leads = forward.study_arguments(__doc__)
    groups = defaultdict(list)
    missing = Counter()
    with read_snapshot(local_connection(), "hainan") as conn:
        for row in replay(conn, start, end, now, leads):
            if "missing" in row or not row["actual"]:
                missing[row.get("missing", "未到件")] += 1
                continue
            for result in scores(row):
                groups[row["lead"], result["method"]].append(result)
    print("提前天数 方法 有效天数 调整户次 样本户AWAPE 逐户WAPE 组合WAPE 最大时段绝差MWh")
    for (lead, method), rows in groups.items():
        def rate(key, denominator="energy"):
            total = sum(r[denominator] for r in rows)
            return f"{sum(r[key] or 0. for r in rows) / total:.4%}" if total else "—"

        print(lead, method, len(rows), sum(len(r["changed"]) for r in rows),
              rate("ev", "ev_energy"), rate("gross"), rate("absolute"),
              round(max(r["worst"] for r in rows), 4))
    if missing:
        print("未评分", dict(missing))


if __name__ == "__main__":
    main()
