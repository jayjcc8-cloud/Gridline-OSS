"""All predictors see only a Frame. No scoring mask, observed target or target-day cohort."""

from __future__ import annotations

import numpy as np
from data import DAY, dates, known_day_type
from frames import Frame

LOOK = 35
EPS = 1e-9


def weather(a):
    """Scale covariates by fixed physical units, without test-sample standardization."""
    t, h, s, r = a.transpose(2, 0, 1)
    avg = t.mean(1)
    return np.column_stack(
        (
            (avg - 22) / 6,
            np.maximum(avg - 24, 0) / 5,
            np.maximum(17 - avg, 0) / 5,
            (t[:, 12:18].mean(1) - avg) / 4,
            (t[:, :6].mean(1) - avg) / 4,
            (t.max(1) - t.min(1) - 7) / 5,
            (h.mean(1) - 75) / 20,
            (s[:, 7:12].mean(1) - 300) / 300,
            (s[:, 12:18].mean(1) - 300) / 300,
            r.mean(1) * 2,
            (s.mean(1) - 155) / 100,
        )
    )


def weights(mask, raw=1.0):
    v = mask * raw
    return v / np.maximum(v.sum(1, keepdims=True), EPS)


def mix(w, arr):
    return np.einsum("nu,nuh->nh", w, arr, optimize=False)


def take(k, mask):
    return mask & (mask.cumsum(1) <= k)


def blocks(x):
    return x.reshape(*x.shape[:-1], 4, 6).mean(-1)


def repeat(x, n):
    return np.broadcast_to(x, (n, len(x)))


def tile(x, n):
    return np.broadcast_to(x, (n, *x.shape))


class Features:
    def __init__(self, fr: Frame):
        self.fr = fr
        today = fr.day
        past = dates(today - 56 * DAY, fr.end)[::-1]
        timeline = [today, *past]
        typ = [known_day_type(x, fr.t) for x in timeline]
        assert typ[0] in ("一", "工", "六", "日") and all(typ)
        self.kind = np.array(
            [("一", "工", "六", "日").index(v) if v in ("一", "工", "六", "日") else 4 for v in typ]
        )
        self.wd = np.array([x.weekday() for x in timeline])
        self.age = np.array([(today - x).days for x in past], float)
        self.gap = int(self.age[0])
        self.cal = np.column_stack(
            (
                np.eye(5)[self.kind],
                np.eye(7)[self.wd],
                [x.day <= 2 for x in timeline],
                [(x + 2 * DAY).month != x.month for x in timeline],
                [
                    any(known_day_type(x - j * DAY, fr.t).startswith("法") for j in (1, 2, 3))
                    for x in timeline
                ],
                [
                    any((known_day_type(x + j * DAY, fr.t) or "").startswith("法") for j in (1, 2, 3))
                    for x in timeline
                ],
            )
        )
        # lagged weather always refers to a forecast for the unknown day before delivery
        met = weather(fr.met)
        fc = weather(fr.fc)
        self.w = np.vstack([fc[-1], met[::-1]])
        self.wp = np.vstack([fc[-2], met[-2::-1], met[0]])
        self.n = len(fr.ids)
        raw = fr.x[::-1].transpose(1, 0, 2)
        self.obs = np.isfinite(raw[:, :, 0])
        self.x = np.where(self.obs[:, :, None], raw, 0)
        self.reg = self.obs & (self.kind[1:] != 4)
        self.same = self.obs & (self.kind[1:] == self.kind[0])
        self.week = self.same & (self.wd[1:] == self.wd[0])
        self.recent = self.reg & (np.arange(len(past)) < 28)
        mass = np.abs(self.x).mean(2)
        self.scale = np.maximum(np.sum(weights(self.recent) * mass, 1), 0.0001)
        self.norm = self.x / self.scale[:, None, None]
        self.daily = self.norm.mean(2)
        self.moving = (~fr.lock) & (self.recent.sum(1) >= 10) & self.same.any(1) & (self.scale > 0.00011)
        # Preserve signed protected predictions in the reference instead of clamping the labels.
        if fr.base is not None:
            self.moving &= fr.base.min(1) >= 0
        self.s4 = weights(take(4, self.same))
        self.ww = weights(take(4, self.week))
        self.anchor = mix(self.s4, self.x)
        self.ref = self.anchor / self.scale[:, None]
        self.active = self.moving & (self.anchor.mean(1) > 1e-6)
        self.avg = weights(self.recent)
        self.ew = weights(self.reg, 2 ** (-np.arange(len(past)) / 16))
        self.row = weights(take(1, self.reg))
        self.flag = weights(take(1, self.same))
        self.hot = self.w[0] - self.s4 @ self.w[1:]
        self.trend = self._trend()

    def _trend(self):
        """Same-weekday changes from common users. No placeholder for missing meter days."""
        a = self.reg[:, :-7] & self.reg[:, 7:] & (self.kind[1:-7] == self.kind[8:])
        first = weights(take(7, a))
        delta = self.norm[:, :-7] - self.norm[:, 7:]
        return mix(first, delta.clip(-3, 3))

    def tree(self):
        y = self.daily
        n = self.n
        rows = [
            np.log(self.scale),
            self.obs.sum(1) / 50,
            self.reg.sum(1) / 50,
            self.same.sum(1) / 16,
            (self.age[self.obs.argmax(1)] - self.gap) / 7,
            self.age[self.same.argmax(1)] / 14,
            blocks(self.ref),
            blocks(self.trend),
            self.norm[:, :7].mean(-1),
            self.obs[:, :7],
            (self.norm[:, :7] == 0).all(-1) & self.obs[:, :7],
        ]
        for w in (
            self.avg,
            self.ew,
            self.s4,
            self.ww,
            self.flag,
            self.row,
            weights(take(3, self.reg)),
            weights(take(7, self.reg)),
            weights(take(10, self.same)),
        ):
            y0 = (w * y).sum(1)
            rows.extend(
                [
                    y0,
                    np.sqrt(((y - y0[:, None]) ** 2 * w).sum(1)),
                    (w * (abs(self.x).sum(-1) == 0)).sum(1),
                    blocks(mix(w, self.norm)),
                ]
            )
        for k in range(4):
            w = weights(self.obs & (self.kind[1:] == k))
            rows.extend([(w * y).sum(1), w.sum(1)])
        weekday = self.reg & (self.kind[1:] <= 1)
        v = weights(weekday)
        for j in (0, 1, 2, 6, 10):
            m = self.w[1:, j]
            dm = m - v @ m[:, None]
            beta = ((v * dm * y).sum(1)) / (0.12 + (v * dm * dm).sum(1))
            rows.extend([beta, beta * self.hot[:, j]])
        common = np.r_[self.cal[0], self.w[0], self.wp[0, :3], self.gap]
        rows.extend([repeat(common, n), self.hot])
        return np.column_stack(rows).clip(-12, 12).astype("f")

    def panel(self, mask):
        """Matched-panel contrasts computed for the roster, never the scored subset at inference."""
        assert mask.any()
        mass = self.scale[mask]
        share = mass / mass.sum()
        w = share @ self.s4[mask]
        cal = self.cal[0] - w @ self.cal[1:]
        # Same customers vote on both sides of every change.
        diff = share @ self.trend[mask]
        recent = mix(self.flag[mask], self.norm[mask])
        spread = share @ (recent - self.ref[mask])
        x = np.r_[
            self.cal[0, :4],
            cal[5:],
            blocks(diff),
            blocks(spread),
            self.gap - 6,
            (share @ self.daily[mask, :7].mean(1) - 1) if self.obs[mask, :7].all() else 0.0,
        ]
        delta = self.w[0] - w @ self.w[1:]
        prev = self.wp[0] - w @ self.wp[1:]
        met = np.r_[delta[:10], prev[:3], prev[10], delta[[1, 10]] * (self.kind[0] >= 2)]
        return x, met

    def tokens(self, mask):
        """Query the latest 35 calendar days with a missing-observation mask."""
        n = int(mask.sum())
        s = slice(0, LOOK)
        avail = self.obs[mask, s]
        assert avail.any(1).all()
        context = np.column_stack(
            (
                self.cal[1:][:LOOK],
                self.w[1:][:LOOK] - self.w[0],
                self.wp[1:][:LOOK, :3] - self.wp[0, :3],
                self.age[s] / 28,
                self.kind[1:][:LOOK] == self.kind[0],
                self.wd[1:][:LOOK] == self.wd[0],
            )
        )
        obs = self.norm[mask, s]
        content = np.concatenate(
            (
                obs,
                tile(context, n),
                self.daily[mask, s, None],
                np.abs(obs).max(2, keepdims=True),
                self.s4[mask, s, None],
            ),
            axis=2,
        )
        query = np.column_stack(
            (
                repeat(np.r_[self.cal[0], self.w[0], self.wp[0, :3], self.gap / 6], n),
                np.log(self.scale[mask]) / 4,
                self.ref[mask],
                blocks(self.trend[mask]),
            )
        )
        return content.clip(-6, 6).astype("f"), query.clip(-6, 6).astype("f"), avail

    def local(self):
        """Individually fitted weighted ridge with one robust reweighting step."""
        # Penalties shrink effects, not the intercept. Clock reaches only the load end.
        age = np.r_[max(self.gap - 3, 0), -np.arange(len(self.age))]
        X = np.column_stack(
            (np.ones(len(self.w)), self.cal[:, [0, 2, 3, 7, 8, 9]], self.w[:, [1, 2, 10, 9]], age / 28)
        )
        penalty = np.diag([0.01, 0.9, 0.65, 0.65, 3, 3, 3, 1.5, 1.5, 2.5, 6, 4])
        past = X[1:]
        w = self.reg * 2 ** (-np.arange(len(self.age)) / 18)

        def fit(w):
            wt = past.T[None, :, :] * w[:, None, :]
            return np.linalg.solve(wt @ past + penalty, wt @ self.norm)

        b = fit(w)
        noise = np.abs(self.norm - past @ b).mean(2)
        b = fit(w * np.minimum(1, 0.45 / np.maximum(noise, EPS)))
        p = X[0] @ b
        return self.scale[:, None] * np.maximum(0, p)


if __name__ == "__main__":
    from frames import bounds, load_bank, local_input, training

    for fr in [local_input(r) for r in bounds()[::7]] + [
        next(training(load_bank(), __import__("data").STOP))[0]
    ]:
        f = Features(fr)
        print(
            fr.day,
            int(f.moving.sum()),
            int(f.active.sum()),
            [v.shape for v in [f.tree(), f.local(), *f.tokens(f.moving), *f.panel(f.active)]],
        )
