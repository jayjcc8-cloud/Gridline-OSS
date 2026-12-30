"""Portfolio overrun alerts and bounded adjustments for Guangdong."""

from . import load_ml_fusion as fusion
from .load_ml_inputs import segments

RISK = "组合风险"
CALENDAR_WIDTH = 9
ALERT_CUTOFF = 0.10


def design(info, anchor, reference, seq, protected, temperature):
    import numpy as np

    calendar = np.column_stack(
        [
            np.eye(4),
            np.tile(
                [info["kind"] == k for k in ("一", "六", "日")]
                + [info["period"] == p for p in ("月初", "月末")],
                (4, 1),
            ),
        ]
    )
    volume = segments(anchor)
    total = volume.sum(0)
    if np.any(total <= 0):
        raise ValueError("组合预测段电量须为正")
    recent = segments(seq[:, :3].mean(1))
    same = segments(seq[:, 7])
    diff = volume - segments(reference)
    features = [
        temperature,
        np.maximum(temperature - 30, 0),
        np.full(4, info["source"] == "三源"),
        total,
        volume[protected].sum(0) / total,
        diff.sum(0) / total,
        abs(diff).sum(0) / total,
        segments(seq[:, :7]).std(1).sum(0) / total,
    ]
    for baseline in (recent, same):
        change = volume - baseline
        head, tail = change[protected].sum(0), change[~protected].sum(0)
        features.extend(
            [head / total, tail / total, abs(change).sum(0) / total, head * tail > 0]
        )
    return np.column_stack([calendar, *features])


def labels(prediction, actual):
    import numpy as np

    errors = segments(abs((prediction - actual).sum(0)))
    energy = segments(abs(actual.sum(0)))
    forecast = segments(prediction.sum(0))
    if np.any(energy <= 0) or np.any(forecast <= 0):
        raise ValueError("段电量分母无效")
    gap = segments((actual - prediction).sum(0)) / forecast
    return errors > 0.10 * energy, gap


def standardize(x, current):
    import numpy as np

    mean, scale = x.mean(0), x.std(0)
    # Unseen calendar categories must not create an extrapolation at first appearance.
    valid = scale > 1e-7

    def transform(a):
        return np.divide(
            a - mean, scale, out=np.zeros_like(a, dtype=float), where=valid
        ).clip(-4, 4)

    return transform(x), transform(current)


def estimate(history, end, current):
    import numpy as np
    from sklearn.linear_model import LogisticRegression, Ridge

    past = [row for row in history if row[0] <= end]
    n = len(past)
    audit = {
        "训练日": n,
        "末标签": past[-1][0] if n else "",
        "历史超线段": sum(int(r[2].sum()) for r in past),
    }
    if n < 14:
        return audit, {}, np.zeros(4)
    x, over, gap = [np.concatenate([r[j] for r in past]) for j in (1, 2, 3)]
    z, today = standardize(x, current)
    if over.all() or not over.any():
        probability = np.full(4, (over.sum() + 0.5) / (len(over) + 1))
    else:
        model = LogisticRegression(C=0.05, max_iter=500).fit(z, over)
        probability = model.predict_proba(today)[:, 1]
    direction = Ridge(alpha=100).fit(z, gap).predict(today)
    return audit, {RISK: probability}, direction


def adjustment(anchor, protected, risks, gap):
    import numpy as np

    allowed = risks.get(RISK, np.zeros(4)) >= ALERT_CUTOFF
    rates = np.where(allowed & (abs(gap) >= 0.01), np.clip(gap / 2, -0.01, 0.01), 0)
    trial = anchor * (1 + np.repeat(rates, 6))
    return fusion.adjust(anchor, trial, protected, balance=False), rates
