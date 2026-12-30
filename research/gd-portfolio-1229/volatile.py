"""Second-pass experiment. Predict the aggregate daily volume contributed by 20 ex ante accounts."""

from __future__ import annotations

import frames
import numpy as np
from data import FIRST, digest, hashfile, save
from evaluation import sealed
from features import Features
from freeze import KEYS, bank_data, entries
from inputs_local import HOME, RESULT, WORK, outputs, read
from predict_total import MAX_LEVEL
from response import weather
from sklearn.ensemble import HistGradientBoostingRegressor

SELECTIONS = ("variability", "volume")
TRIALS = ("blend", "gradient", "analog")
PROTOCOL = "withheld-digest-01"


def column_mean(z, mask):
    return np.sum(np.where(mask, z, 0), axis=1) / np.maximum(mask.sum(1), 1)


class Daily:
    def __init__(self, fr):
        self.fr = fr
        f = self.f = Features(fr)
        u = np.flatnonzero(f.active)
        self.u = u
        self.scale = f.scale[u] * 24
        self.meter = f.obs[u]
        self.same = f.same[u]
        self.norm = f.daily[u]
        self.same_week = f.week[u]
        self.anchor = f.anchor[u].sum(1) / self.scale
        self.similar = self.match()

    def match(self):
        # Compare only the trailing segment that would have been known for each historical day.
        y, obs = self.norm, self.meter
        gap = self.f.gap
        scores = []
        answers = []
        for pos in np.flatnonzero(self.same.any(0)):
            j = pos + gap
            if j + 7 > y.shape[1]:
                continue
            good = obs[:, :7] & obs[:, j : j + 7]
            valid = self.same[:, pos] & (good.sum(1) >= 5)
            dif = abs(y[:, :7] - y[:, j : j + 7]).clip(0, 2)
            state = (y[:, :7] > 0.30) != (y[:, j : j + 7] > 0.30)
            dist = column_mean(dif + 0.40 * state, good)
            w = np.exp(-dist / 0.35) * np.exp(-pos / 28) * (1 + self.same_week[:, pos].astype(float))
            scores.append(valid * w)
            answers.append(y[:, pos])
        if not scores:
            return self.anchor.copy()
        w = np.stack(scores)
        p = np.stack(answers)
        return (np.sum(w * p, 0) + 0.15 * self.anchor) / (np.sum(w, 0) + 0.15)

    def features(self):
        h = self.f
        u = self.u
        y = self.norm
        obs = self.meter
        vec = [
            self.anchor,
            self.similar,
            np.log(self.scale + 1e-4),
            self.meter.sum(1) / 55,
            column_mean(y, self.same_week),
            self.same_week.sum(1),
            self.same.sum(1),
        ]
        for n in (1, 3, 7, 14, 28):
            mask = obs[:, :n]
            v = y[:, :n]
            avg = column_mean(v, mask)
            vec.extend(
                [
                    avg,
                    np.sqrt(column_mean((v - avg[:, None]) ** 2, mask)),
                    column_mean(v < 0.20, mask),
                    mask.sum(1) / n,
                ]
            )
        for k in (7, 14, 21, 28):
            idx = k - h.gap
            vec.append(np.where(obs[:, idx], y[:, idx], self.anchor))
        current = h.x[u, :7].sum(1).reshape(len(u), 4, 6).sum(2)
        typical = h.x[u, :28].sum(1).reshape(len(u), 4, 6).sum(2)
        vec.extend((current / (self.scale[:, None] * 7)).T)
        vec.extend((typical / (self.scale[:, None] * 28)).T)
        wk = (h.kind[1:] < 2)[None]
        vec.extend([column_mean(y, obs & wk), column_mean(y, obs & ~wk)])
        fc = weather(self.fr.fc)
        wx = weather(self.fr.met[::-1])
        before = h.s4[u] @ wx
        # No customer identity or calendar month indicator.
        c = np.r_[h.cal[0], h.gap - 6, fc[-1, [0, 1, 2, 8, 9]], fc[-2, [0, 1, 2]]]
        design = np.column_stack([*vec, fc[-1] - before, np.broadcast_to(c, (len(u), len(c)))])
        assert np.isfinite(design).all()
        return design


def training(bank, stop):
    n = (stop - FIRST).days + 1
    small = {"ids": bank["ids"], "loads": bank["loads"][:n], "weather": bank["weather"][:n]}
    x = []
    t = []
    w = []
    dates = []
    for fr, y in frames.training(small, stop):
        z = Daily(fr)
        idx = z.u
        ok = np.isfinite(y[idx]).all(1)
        response = y[idx][ok].sum(1) / z.scale[ok]
        x.append(z.features()[ok])
        t.append(response.clip(0, 3))
        w.append(np.sqrt(z.scale[ok]).clip(0.3, 6))
        dates.append(fr.day)
    x, t, w = map(np.concatenate, (x, t, w))
    assert max(dates) <= stop and np.isfinite(t).all()
    model = HistGradientBoostingRegressor(
        loss="squared_error",
        learning_rate=0.065,
        max_iter=100,
        max_leaf_nodes=12,
        min_samples_leaf=130,
        l2_regularization=5.0,
        early_stopping=False,
        random_state=1229,
    )
    model.fit(x, t, sample_weight=w)
    doc = {
        "stop": str(stop),
        "last": str(max(dates)),
        "days": len(dates),
        "rows": len(x),
        "digest": digest(x=x, t=t, w=w),
        "outputs": digest(s=model.predict(x[:100])),
    }
    return model, doc


def ranks(fr, z):
    row = z.u
    volume = fr.base[row].sum(1)
    x = fr.x[-28:, row, :].sum(2)
    med = np.nanmedian(x, axis=0)
    mad = np.nanmedian(abs(x - med), axis=0)
    assert np.isfinite(mad).all()
    for v in (mad, volume):
        top = np.argsort(-np.where(volume > 1e-8, v, -np.inf), kind="stable")[:20]
        assert len(top) == 20 and (volume[top] > 0).all()
        yield top


def contribution(fr, model, masked):
    z = Daily(fr)
    assert np.array_equal(z.f.active, masked)
    a = z.similar.clip(0, 3) * z.scale
    b = model.predict(z.features()).clip(0, 3) * z.scale
    daily = fr.base[z.u].sum(1)
    coeff = []
    people = []
    for idx in ranks(fr, z):
        people.append(z.u[idx])
        goal = np.array([((a[idx] + b[idx]) * 0.5).sum(), b[idx].sum(), a[idx].sum()])
        change = 0.5 * (goal - daily[idx].sum()) / daily.sum()
        coeff.append(1.0 + change.clip(-MAX_LEVEL, MAX_LEVEL))
    coeff = np.array(coeff)
    assert np.isfinite(coeff).all()
    return coeff, np.array(people)


def run():
    outputs()
    assert hashfile(HOME / "second-pass.md") == PROTOCOL
    prior = sealed()
    bank = bank_data()
    docs = []
    fits = {}
    for _, _, stop in frames.FOLDS:
        fits[stop], doc = training(bank, stop)
        docs.append(doc)
        print(stop, doc["rows"], flush=True)
    results = {}
    for key in KEYS:
        rows = []
        for (fr, _), log in zip(entries(key, bank), prior["records"][key], strict=True):
            assert fr.signature() == log["inputs"]
            path = WORK / key / f"{fr.day}.npz"
            mask = frames.load_npz(path)["mask"]
            assert digest(m=mask) == log["mask"]
            coeff, idx = contribution(fr, fits[frames.freeze_for(fr.day)], mask)
            rows.append({"day": str(fr.day), "factors": coeff.tolist(), "selected": digest(ids=fr.ids[idx])})
        results[key] = rows
        print(key, len(rows), flush=True)
    record = {
        "protocol": PROTOCOL,
        "code": hashfile(HOME / "volatile.py"),
        "prior": hashfile(RESULT / "frozen.json"),
        "models": docs,
        "rows": results,
    }
    path = RESULT / "volatility.json"
    if path.exists():
        assert read(path) == record
    else:
        save(path, record)
    print(hashfile(path))


if __name__ == "__main__":
    run()
