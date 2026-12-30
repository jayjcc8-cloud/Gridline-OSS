"""Protect leaders and allocate frozen Guangdong totals across eligible cells."""


def adjust(base, trial, protected, *, balance):
    import numpy as np

    free = (~protected[:, None]) & (base >= 0)
    positive = np.where(free, np.maximum(trial, 0), 0)
    if balance:
        total = positive.sum(0)
        mass = np.where(free, base, 0).sum(0)
        positive *= np.divide(
            mass, total, out=np.zeros_like(mass, dtype=float), where=total > 0
        )
        free = free & (total > 0)
    return np.where(free, positive, base)


def locked_cells(users, record, protected, anchor, pooled, v3):
    eligible_users = ~protected
    for i, user in enumerate(users):
        weights = record["details"][user].get("weights")
        if weights is None:
            eligible_users[i] = False
        elif not weights or any(not w or max(w) > record["end"] for w in weights):
            raise ValueError("多日份额缺参考日或晚于截止日")
    return (~eligible_users[:, None]) | (anchor < 0) | (pooled < 0) | (v3 < 0)


def balance(anchor, trial, locked):
    import numpy as np

    # Zero both sides of locked cells before normalizing the remaining mass.
    fixed = locked | (anchor < 0) | (trial < 0)
    free_base = np.where(fixed, 0, anchor)
    free_trial = np.where(fixed, 0, trial)
    result = adjust(free_base, free_trial, fixed.all(1), balance=True)
    return np.where(fixed, anchor, result)


def half_allocation(users, record, protected, anchor, pooled, v3):
    locked = locked_cells(users, record, protected, anchor, pooled, v3)
    return locked, anchor + 0.5 * (balance(anchor, pooled, locked) - anchor)
