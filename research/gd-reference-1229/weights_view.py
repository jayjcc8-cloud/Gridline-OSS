"""Read the frozen reference records and resolve the five segments to hourly weights."""

import gzip
import json
from dataclasses import dataclass

import numpy as np
from archive import WORK
from data import DAY, ROOT, known_day_type
from signals import is_last

from src.modeling.similar_convergence import SEGMENTS, hour_plans


def bridge():
    keys = tuple(range(1, 1 + len(SEGMENTS)))
    out = np.zeros((len(SEGMENTS), 24))
    for j, (a, b) in enumerate(SEGMENTS):
        for h in range(a, b):
            nodes = hour_plans(keys, j, h)
            for i in nodes:
                out[i - 1, h] = 1 / len(nodes)
    np.testing.assert_array_equal(out.sum(0), 1)
    return out


BRIDGE = bridge()


@dataclass
class View:
    weights: np.ndarray
    volume: np.ndarray
    dates: list
    kind: np.ndarray
    regular: np.ndarray
    target: str
    use: np.ndarray
    original: np.ndarray
    mode: np.ndarray

    def recalc(self, expired, backup):
        # Only the affected customer and segment are reweighted.
        keep = self.weights * (~expired)[:, :, None]
        den = keep.sum(1)
        old = (self.weights * self.volume).sum(1)
        left = (keep * self.volume).sum(1)
        revised = np.divide(left, den, out=backup.copy(), where=den > 1e-10)
        lost = (self.weights * expired[:, :, None]).sum(1)
        effect = np.where(lost > 1e-10, revised - old, 0.0)
        return effect.sum(1), (lost * BRIDGE.sum(1)).sum(1) / 24

    @property
    def values(self):
        return self.volume.sum(2)


def evidence(fr, m, alt=False):
    if fr.day.month == 12:
        if isinstance(alt, str):
            assert alt.startswith("orig") and alt[4:].isdigit()
            name = alt
        else:
            name = "alternate" if alt else str(fr.day)
        path = WORK / "refs" / (name + ".json.gz")
        with gzip.open(path, "rt") as stream:
            rows = json.load(stream)
    else:
        lag = (fr.day - fr.end).days - 1
        path = (
            ROOT / f".local/load-ml/reference_pool_v1/guangdong{lag}/{fr.day}.json.gz"
        )
        with gzip.open(path, "rt") as stream:
            record = json.load(stream)["record"]
        assert record["day"] == str(fr.day) and record["end"] == str(fr.end)
        assert (
            record["cutoff"] == fr.t.isoformat() and record["through"] == record["end"]
        )
        assert record["lag"] == lag and record["method"] == "pool"
        rows = record["details"]
    assert set(fr.ids) <= rows.keys()
    days = [fr.end - j * DAY for j in range(len(fr.x))]
    index = {str(day): i for i, day in enumerate(days)}
    kind = np.array([known_day_type(d, fr.t) for d in days])
    reg = np.array(
        [
            v in ("工", "一", "六", "日") and not is_last(d)
            for d, v in zip(days, kind, strict=True)
        ]
    )
    w = np.zeros((len(fr.ids), len(days), len(SEGMENTS)))
    mode = []
    for i, code in enumerate(fr.ids):
        row = rows[code]
        mode.append(row.get("fallback", "weighted"))
        if not m[i]:
            continue
        if "weights" in row:
            assert len(row["weights"]) == len(SEGMENTS)
            for j, part in enumerate(row["weights"]):
                for d, value in part.items():
                    w[i, index[d], j] = value
        else:
            dates = row["dates"]
            assert dates and len(set(dates)) == len(dates), (fr.day, row)
            for d in dates:
                w[i, index[d], :] = 1 / len(dates)
    assert not (w < 0).any()
    np.testing.assert_allclose(w[m].sum(1), 1, rtol=0, atol=1e-9)
    history = fr.x[::-1].transpose(1, 0, 2)
    valid = np.isfinite(history[:, :, 0])
    assert np.all(valid | ~np.any(w > 0, axis=-1))
    readings = np.where(valid[:, :, None], history, 0.0)
    hourly = ((w @ BRIDGE) * readings).sum(1)
    np.testing.assert_allclose(hourly[m], fr.base[m], atol=1e-7, rtol=0)
    vol = readings @ BRIDGE.T
    np.testing.assert_allclose(
        (w * vol).sum((1, 2))[m], fr.base[m].sum(1), atol=1e-7, rtol=0
    )
    return View(
        w,
        vol,
        days,
        kind,
        reg,
        known_day_type(fr.day, fr.t),
        valid,
        fr.base.sum(1),
        np.array(mode),
    )
