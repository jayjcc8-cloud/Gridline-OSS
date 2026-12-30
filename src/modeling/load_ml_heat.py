"""Fit temperature responses on the same dated inputs used for inference."""

from datetime import date, timedelta

from . import load_ml_conditional as prior
from . import load_ml_fusion as fusion
from .load_ml_inputs import available, segments

FULL = "完整温敏"
LAG = "前两日高温"


def design(day, forecasts):
    import numpy as np

    days = [day - timedelta(days=j) for j in range(3)]
    if any(t not in forecasts for t in days):
        return None
    values = np.stack([forecasts[t] for t in days])
    if values.shape != (3, 4) or not np.isfinite(values).all():
        raise ValueError("气温预报不完整")
    cooling = np.maximum(values - 24, 0)
    return np.column_stack(
        (
            cooling[0],
            np.maximum(values[0] - 30, 0),
            cooling.mean(0),
            np.full(4, values[0, 2] - values[0, 0]),
            np.full(4, max(0, min(values[1, 2], values[2, 2]) - 30)),
        )
    )


def sustained(seq):
    import numpy as np

    days = seq[:, :7]
    avg = days.mean(2)
    night = np.concatenate((days[:, :, :6], days[:, :, 18:]), axis=2).mean(2)
    return ((avg > 0) & (night >= 0.7 * avg)).sum(1) >= 5


def distribute(anchor, delta, allowed):
    import numpy as np

    mass = np.where(allowed & (anchor > 0), anchor, 0)
    total = mass.sum(0)
    rate = np.divide(delta.sum(0), total, out=np.zeros(24), where=total > 0)
    result = anchor + mass * np.clip(rate, -0.03, 0.03)
    if not np.allclose((result - anchor).sum(0), delta.sum(0), rtol=0, atol=1e-8):
        raise ValueError("分配后组合调量不一致")
    return result


def allocate(anchor, full, lagged, protected, stable):
    """Apply full daytime changes and half the lagged correction to sustained night loads."""
    import numpy as np

    h = np.arange(24)
    daytime = (h >= 6) & (h < 18)
    day = (full - anchor) * daytime
    delayed = day + 0.5 * (lagged - anchor) * (~daytime) * stable[:, None]
    allowed = ~protected[:, None] & (daytime | stable[:, None])
    result = distribute(anchor, delayed, allowed)
    if not np.array_equal(result[protected], anchor[protected]):
        raise ValueError("保护大户发生变化")
    return result


def visible(history, end):
    return available(history, end, 56)


def fit(x, y, kinds, current, kind):
    import numpy as np

    # Each user/block has an independent observation mask and coefficients.
    ok = np.isfinite(y)
    n = ok.sum(0)
    dx = np.zeros((*y.shape, x.shape[-1]))
    dy = np.zeros_like(y)
    target = np.zeros((*y.shape[1:], x.shape[-1]))
    support = np.zeros_like(n)
    for k in sorted(set(kinds)):
        idx = np.asarray(kinds) == k
        mask = ok[idx]
        count = mask.sum(0)
        mean_x = np.einsum("tub,tbp->ubp", mask, x[idx]) / count.clip(1)[..., None]
        mean_y = np.where(mask, y[idx], 0).sum(0) / count.clip(1)
        dx[idx] = np.where(mask[..., None], x[idx, None, :, :] - mean_x, 0)
        dy[idx] = np.where(mask, y[idx] - mean_y, 0)
        if k == kind:
            target = current - mean_x
            support = count
    scale = np.sqrt((dx**2).sum(0) / n.clip(1)[..., None])
    scale[scale < 1e-6] = np.inf
    dx /= scale
    target /= scale
    gram = np.einsum("tubp,tubq->ubpq", dx, dx)
    rhs = np.einsum("tubp,tub->ubp", dx, dy)
    ready = (n >= 28) & (support >= 2)
    rates = {}
    for p, name in ((4, FULL), (5, LAG)):
        beta = np.linalg.solve(gram[..., :p, :p] + 28 * np.eye(p), rhs[..., :p, None])[
            ..., 0
        ]
        move = (beta * target[..., :p]).sum(-1)
        rates[name] = np.where(ready, np.clip(move, -0.03, 0.03), 0)
    return rates, ready


def correct(info, users, data, current, history, anchor, protected):
    import numpy as np

    past = visible(history, info["end"])
    if not (current is not None and len(past) >= 28 and data["temp"].max() > 24 and info["period"] != "月末"):
        return anchor, np.zeros((len(anchor), 4), bool)

    empty = np.full(4, np.nan)
    y = np.array([[r[3].get(u, empty) for u in users] for r in past])
    rates, ready = fit(np.stack([r[1] for r in past]), y, [r[2] for r in past], current, info["kind"])

    def trial(name):
        values = anchor * (1 + np.repeat(rates[name], 6, axis=1))
        return fusion.adjust(anchor, values, protected, balance=False)

    prediction = allocate(anchor, trial(FULL), trial(LAG), protected, sustained(data["seq"]))
    return prediction, ready


def frames(lag, *, input_root, history):
    import numpy as np

    forecasts = {}
    for info, base, protected, anchor, data in prior.frames(lag, input_root=input_root):
        d = date.fromisoformat(info["day"])
        forecasts[d] = data["temp"]
        current = design(d, forecasts)
        users = data["users"].tolist()
        original, _ = correct(info, users, data, current, history, anchor, protected)
        yield info, protected, base, original, data
        mask, actual = data["mask"], data["y"]
        if current is not None and info["period"] != "月末":
            volume = segments(anchor)
            delta = segments(actual - anchor)
            ratio = np.divide(
                delta, volume, out=np.full_like(volume, np.nan), where=volume > 1e-6
            )
            history.append(
                (
                    info["day"],
                    current,
                    info["kind"],
                    {
                        u: ratio[i]
                        for i, u in enumerate(users)
                        if mask[i] and not protected[i]
                    },
                )
            )
