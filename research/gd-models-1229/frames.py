"""Build forecasts without passing settlement labels, later IDs or a scoring mask to an estimator."""

from __future__ import annotations

import gzip
import json
from dataclasses import dataclass
from datetime import date, datetime, time

import numpy as np
from data import (
    CACHE,
    DAY,
    FIRST,
    LOCAL,
    ROOT,
    STOP,
    TRAIN_CUT,
    M,
    dates,
    digest,
    known_day_type,
)

FOLDS = (
    (date(2026, 5, 6), date(2026, 7, 31), date(2026, 4, 30)),
    (date(2026, 8, 1), date(2026, 9, 30), date(2026, 7, 26)),
    (date(2026, 10, 1), date(2026, 11, 19), date(2026, 9, 25)),
    (date(2026, 12, 3), date(2026, 12, 31), STOP),
)


def freeze_for(d):
    return next(t for a, b, t in FOLDS if a <= d <= b)


def load_npz(path):
    with np.load(path, allow_pickle=False) as z:
        return {k: z[k] for k in z}


@dataclass(frozen=True)
class Frame:
    day: date
    t: datetime
    end: date
    ids: np.ndarray
    x: np.ndarray  # historical observations from D-56 through load end only
    met: np.ndarray  # corresponding past weather
    fc: np.ndarray  # D-1 and D forecast covariates
    base: np.ndarray | None
    lock: np.ndarray

    def __post_init__(self):
        assert self.t.tzinfo and self.end < self.t.date() < self.day
        assert self.day - self.end in (5 * DAY, 6 * DAY, 7 * DAY)
        assert self.x.shape == (57 - (self.day - self.end).days, len(self.ids), 24)
        assert self.met.shape == (len(self.x), 24, 4) and self.fc.shape == (2, 24, 4)
        assert np.isfinite(self.met).all() and np.isfinite(self.fc).all(), self.day
        assert np.isfinite(self.x).all(-1).sum() == np.isfinite(self.x).any(-1).sum()
        assert len(self.ids) == len(set(self.ids)) and self.lock.shape == (len(self.ids),)
        if self.base is not None:
            assert self.base.shape == (len(self.ids), 24) and np.isfinite(self.base).all()
            assert not self.base[self.lock].any()

    def signature(self):
        return digest(
            ids=self.ids,
            x=self.x,
            met=self.met,
            fc=self.fc,
            base=self.base,
            lock=self.lock,
            d=str(self.day),
            t=str(self.t),
            end=str(self.end),
        )


def local_input(info):
    p = load_npz(CACHE / "inputs" / f"{info['day']}.npz")
    assert digest(**p) == info["stream"]
    assert p.pop("common").all()
    return Frame(
        date.fromisoformat(info["day"]),
        datetime.fromisoformat(info["cutoff"]),
        date.fromisoformat(info["end"]),
        **p,
    )


def bounds():
    return json.loads((CACHE / "inputs.json").read_text())


def load_bank():
    bank = load_npz(CACHE / "bank.npz")
    meta = json.loads((CACHE / "bank.json").read_text())
    assert digest(**bank) == meta["stream"] and meta["revision"] == 11
    assert str(TRAIN_CUT) == meta["cutoff"] and meta["last"] == str(STOP)
    return bank


def issue(d, h):
    return datetime.combine(d - DAY, time(h), LOCAL)


def training(bank, stop):
    """Weather response fit. Never use the historical hindcasts as a December input."""
    assert stop <= STOP
    n = (stop - FIRST).days + 1
    hist = bank["loads"][:n]
    w = bank["weather"][:n]
    rng = np.random.default_rng(20261229)
    for i in range(56, n):
        d = FIRST + i * DAY
        lag = int(rng.choice([5, 5, 6, 6, 7]))
        t = issue(d, 11)
        if known_day_type(d, t) not in ("一", "工", "六", "日"):
            continue
        x = hist[i - 56 : i - lag + 1]
        mask = np.isfinite(x[-28:, :, 0]).any(0)
        frame = Frame(
            d,
            t,
            d - lag * DAY,
            bank["ids"][mask],
            x[:, mask],
            w[i - 56 : i - lag + 1],
            w[i - 1 : i + 1],
            None,
            np.zeros(mask.sum(), bool),
        )
        yield frame, hist[i, mask]


def sim_specs(lag):
    source = ROOT / ".local/similar-history/guangdong-long.jsonl"
    v = [r for r in map(json.loads, source.open()) if r["status"] == "ok" and r["lag"] == lag]
    archived = ROOT / f".local/similar-lag-bias/regional{lag}.jsonl"
    temps = {r["day"]: r for r in map(json.loads, archived.open()) if r["market"] == M}
    assert len(v) == len(temps) == 185 and set(temps) == {r["day"] for r in v}
    assert [r["day"] for r in v] == sorted(temps)
    # Only fields fixed by the forecast or by history are forwarded.
    return [
        {
            "day": r["day"],
            "lag": lag,
            "end": r["end"],
            "kind": r["kind"],
            "members": r["members"],
            "refs": r["dates"]["similar"],
            "required": max(map(len, r["dates"].values())),
            "signal": temps[r["day"]]["temperature"]["slow_weather"],
        }
        for r in v
    ]


def simulate(bank, spec):
    d = date.fromisoformat(spec["day"])
    end = date.fromisoformat(spec["end"])
    t = issue(d, 21)
    k = spec["lag"]
    day_idx = (d - FIRST).days
    ix = slice(day_idx - 56, (end - FIRST).days + 1)
    source = ROOT / ".local/load-ml/reference_pool_v1" / f"guangdong{k}" / f"{d}.json.gz"
    with gzip.open(source, "rt") as stream:
        r = json.load(stream)["record"]
    assert (r["version"], r["method"], r["source"], r["market"], r["unit"], r["revision"]) == (
        "reference_pool_v1",
        "pool",
        "regional",
        M,
        "MWh",
        21,
    )
    assert d - end == (k + 1) * DAY and r["through"] == r["end"] == spec["end"] and r["lag"] == k
    assert r["day"] == str(d) and t == datetime.fromisoformat(r["cutoff"])
    assert known_day_type(d, t) == r["kind"] == spec["kind"] and r["v3_refs"] == spec["refs"]
    positions = {u: i for i, u in enumerate(bank["ids"])}
    users = sorted(r["predictions"])
    x = bank["loads"][ix]
    present = np.isfinite(x[-28:, :, 0]).any(0)
    assert int(present.sum()) == spec["members"] == r["members"]
    assert set(users) <= set(bank["ids"][present])
    past = x[:, [positions[u] for u in users]]
    fc = bank["hindcast"][day_idx - 1 : day_idx + 1]
    signal = spec["signal"]
    np.testing.assert_allclose(
        fc[-1, :, 0].reshape(4, 6).mean(1), np.array(signal["forecast"]) - signal["adj"], rtol=0, atol=1e-10
    )
    base = np.array([r["predictions"][u] for u in users], float)
    # Historical research pool predates the formal monthly and zero rules.
    frame = Frame(d, t, end, np.array(users), past, bank["weather"][ix], fc, base, np.zeros(len(users), bool))
    same = [known_day_type(x, t) == spec["kind"] for x in dates(d - 56 * DAY, end)]
    common = np.isfinite(past[same, :, 0]).sum(0) >= spec["required"]
    return frame, common


if __name__ == "__main__":
    bank = load_bank()
    print("strict", len([local_input(x) for x in bounds()]))
    for k in (4, 5):
        jobs = sim_specs(k)
        n = 0
        for s in jobs:
            a, m = simulate(bank, s)
            n += int(m.sum())
        print("sim", k, len(jobs), n)
    for _, _, stop in FOLDS:
        print("train", stop, sum(1 for _ in training(bank, stop)))
