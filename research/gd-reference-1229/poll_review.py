"""Evaluate count forecasts, timing and cancellation on the same pre-issued candidates."""

from collections import defaultdict

import archive
import basis
import collective
import collective_review as cr
import frames
import labs
import numpy as np
import polling
import trial
from data import DAY, save
from expiry import METHODS as e_methods
from inputs_local import read


def combine(rows):
    a = np.asarray(rows, float)
    head, other, own, applied, overall, seen, raw = a.T
    assert np.allclose(head + other, overall)
    assert np.isfinite(a).all()
    direct = abs(head) - abs(head - own)
    delta = abs(overall) - abs(overall - applied)
    active = abs(applied) > 1e-8
    common = active & (head * applied > 0)
    flip = common & (overall * head < 0)
    return {
        "dates": len(a),
        "days": int(active.sum()),
        "hits": int(common.sum()),
        "hurt_by_rest": int(flip.sum()),
        "rest_opposes": int((active & (applied * other < 0)).sum()),
        "right_book": int((active & (overall * applied > 0)).sum()),
        "saved_selected": float(direct.sum()),
        "saved_book": float(delta.sum()),
        "saved_when_opposed": float(delta[flip].sum()),
        "saved_when_hit": float(delta[common].sum()),
        "saved_when_not_hit": float(delta[~common].sum()),
        "saved_on_firms": float(raw.sum()),
        "scored": int(seen.sum()),
        "corr_selected": cr.corr(head, own),
        "corr_others": cr.corr(other, applied),
        "corr_book": cr.corr(overall, applied),
    }


def signal_score(dates, series):
    ds = [r["day"] for r in dates]
    truth = np.array([r["actual"][0] for r in dates])
    rest = np.array([r["residual"] for r in dates])
    book = np.array([r["book"] for r in dates])
    ref = np.stack([r["estimates"] for r in dates])
    wx = ref[:, 2, 0] - ref[:, 0, 0]
    out = {}
    for i, k in enumerate(polling.TAGS):
        a = np.stack(series)[:, i, :]
        u = cr.hits(ds, truth, a[:, 0], ref=ref[:, 0, 0])
        e = cr.hits(ds, rest, a[:, 1], ref=wx)
        e["book_same"] = int((cr.classes(a[:, 1]) * book > 0).sum())
        e["book_corr"] = cr.corr(a[:, 1], book)
        e["vol_corr"] = cr.corr(a[:, 2], book)
        out[k] = {"move": u, "residual": e}
        print(
            k,
            "move",
            u["hit"],
            u["guesses"],
            round(u["mae"], 3),
            "residual",
            [e[n] for n in ("hit", "guesses", "false", "reverse", "miss", "book_same")],
            [round(e[n], 3) for n in ("mae", "corr", "book_corr", "vol_corr")],
        )
    return out


class Timing:
    """First opportunities in a rolling study, ignoring starts censored on the left."""

    def __init__(self):
        self.first = None
        self.last = {}
        self.dates = defaultdict(list)
        self.all = defaultdict(list)

    def add(self, fr, tag, delta, length, y, g):
        if self.first is None:
            self.first = fr.day
        orig = fr.base.sum(1)
        for i in np.flatnonzero(abs(delta) > 1e-8):
            idx = (tag, str(fr.ids[i]), int(np.sign(delta[i])))
            day = fr.day
            past = self.last.get(idx)
            self.last[idx] = day
            if fr.day.month == 12 and fr.day.day < 8:
                continue
            start = fr.end - (int(length[i]) - 1) * DAY
            assert start <= fr.end < fr.t.date() < day
            record = [
                (fr.t.date() - start).days,
                (day - start).days,
                int(length[i]),
                int(g[i]),
                0.0,
                0.0,
            ]
            if g[i]:
                err = float(y[i] - orig[i])
                record[4] = abs(err) - abs(err - delta[i])
                record[5] = err * delta[i] > 0
            self.all[tag].append(record)
            if day - self.first >= 7 * DAY and (past is None or day - past > 7 * DAY):
                self.dates[tag].append(record)

    def report(self):
        def stats(r):
            if not r:
                return {"n": 0}
            q = np.array(r)
            a = q[:, 3] > 0
            return {
                "n": len(q),
                "scored": int(a.sum()),
                "correct_direction": int(q[:, 5].sum()),
                "better": int((q[:, 4] > 1e-8).sum()),
                "worse": int((q[:, 4] < -1e-8).sum()),
                "saved": float(q[:, 4].sum()),
                "median_to_issue": float(np.median(q[:, 0])),
                "min_to_issue": int(q[:, 0].min()),
                "median_to_delivery": float(np.median(q[:, 1])),
                "delay_to_issue_q": np.quantile(q[:, 0], [0.1, 0.5, 0.9]).tolist(),
            }

        return {
            tag: {"first": stats(self.dates[tag]), "all": stats(rows)}
            for tag, rows in self.all.items()
        }


def review(bank, raw, key):
    lines = defaultdict(list)
    cases = []
    votes = []
    timing = Timing()
    used = 0
    for fr, m, p, g, y, z in trial.join(bank, key, raw, "polling", polling.METHODS):
        signals = collective.issued("collective", fr, m, p)
        e = collective.issued("expiry", fr, m, p)
        u = polling.expire_policy(e)
        obs = y.sum(1)
        for tag, j in (("two", 0), ("three", 1), ("five", 3)):
            timing.add(fr, tag, e["moves"][j], e["streak"][j], obs, g)
        timing.add(fr, "seven", u["seven"] * 2, e["streak"][1], obs, g)
        if key == "dec" and fr.day.day < 8:
            continue
        used += 1
        row = cr.day_record(fr, p, g, y, signals)
        if row:
            cases.append(row)
            votes.append(z["forecasts"])
        delta = obs - p.sum(1)
        for tag in ("three", "seven", "expired", "seven_expired", "isolated", "clean"):
            moves = u[tag]
            mask = g & (abs(moves) > 1e-8)
            head = delta[mask]
            direct = moves[mask]
            method = {"three": "three", "isolated": "point"}.get(tag, tag)
            lvl = (
                e["levels"][e_methods.index(method)]
                if method in ("three", "point")
                else z["levels"][polling.METHODS.index(tag)]
            )
            booked = (lvl - 1) * p[m & g].sum()
            lines[tag].append(
                [
                    head.sum(),
                    delta[g & ~mask].sum(),
                    direct.sum(),
                    booked,
                    delta[g].sum(),
                    mask.sum(),
                    (abs(head) - abs(head - direct)).sum(),
                ]
            )
    print(key)
    directions = signal_score(cases, votes)
    cancellation = {k: combine(v) for k, v in lines.items()}
    timing_info = timing.report()
    for k in ("two", "three", "five", "seven"):
        t = timing_info[k]["all"]
        r = read(archive.OUT / "retired.json")[key]["stats"][k]
        assert t["scored"] == r["scored"] and abs(t["saved"] - r["saved_mwh"]) < 1e-7
    for k in ("three", "seven", "isolated"):
        r = read(archive.OUT / "retired.json")[key]["stats"][
            "point" if k == "isolated" else k
        ]
        assert abs(cancellation[k]["saved_on_firms"] - r["direct_half_saved"]) < 1e-7
    assert len(cases) == (18 if key == "dec" else 175) and used == (
        18 if key == "dec" else 179
    )
    out = {"signals": directions, "cancellation": cancellation, "timing": timing_info}
    if key == "dec":
        out["estimates"] = {
            d["day"]: v.tolist() for d, v in zip(cases, votes, strict=True)
        }
    return out


def run(score=True):
    with archive.workspace():
        collective.receipts.cache_clear()
        bank = frames.load_bank()
        raw, fixed = basis.labels()
        if score:
            labs.assess(bank, raw, fixed, "polling", polling.METHODS)
        info = {k: review(bank, raw, k) for k in trial.KEYS}
        save(archive.OUT / "cross_checks.json", info)


if __name__ == "__main__":
    run()
