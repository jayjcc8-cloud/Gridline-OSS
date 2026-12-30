"""Calendar-only alternatives, same four original fits with one change apiece."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime
from unittest.mock import patch

import numpy as np
import response
from boundary import end_day
from data import ASOF, DAY, FIRST, LOCAL, digest, hashfile, pack
from frames import freeze_for, load_npz
from issue_follow import FOLLOW, FUTURE, load, verify_follow
from issue_round import seal
from predict_total import MAX_LEVEL, METHODS, History, Window, predict
from review_pairs import load_card, special, validate
from separate import NAMES
from source_round import (
    HOME,
    OUT,
    SECTIONS,
    WORK,
    batches,
    forecast,
    freeze,
    read,
    workspace,
)

METHOD = (
    "joint",
    "edge",
    "calendar_cap",
    "calendar",
    "calendar_level",
    "calendar_shape",
    "omit",
)
BOOK = OUT / "calendar.json"
OBSERVE = OUT / "calendar_future.json"
PROTOCOL = "withheld-digest-08"
usual_calendar = response.calendar
usual_pairs = response.training_pairs
usual_panel = Window.panel


def dated(days, asof):
    t, w, x = usual_calendar(days, asof)
    end = np.array([end_day(d) for d in days], dtype=float)
    assert np.array_equal(
        x[:, -3], np.array([end_day(d + DAY) or end_day(d) for d in days], dtype=float)
    )
    x[:, -3] -= end
    return t, w, np.column_stack([x, end])


def filtered(y, stop):
    for a, b, dy, n in usual_pairs(y, stop):
        if not (end_day(FIRST + a * DAY) or end_day(FIRST + b * DAY)):
            yield a, b, dy, n


def omit(self, mask):
    use, y, gap, raw = usual_panel(self, mask)
    dates = np.array([not end_day(self.fr.day - int(age) * DAY) for age in self.age])
    return use & dates, y, gap, raw


@contextmanager
def design(name):
    if name == "calendar":
        with patch.object(response, "calendar", dated):
            yield
    else:
        assert name == "omit"
        with (
            patch.object(response, "training_pairs", filtered),
            patch.object(Window, "panel", omit),
        ):
            yield


def inputs():
    files = ("calendar_test.md", "calendar_fit.py")
    doc = {k: hashfile(HOME / k) for k in files}
    assert doc["calendar_test.md"] == PROTOCOL
    return doc


def estimate(fr, z, v, fits):
    m = z["mask"]
    before = fr.signature()
    old, edge = (v["weights"][NAMES.index(k)] for k in ("joint", "edge"))
    raw = fr.base[m].sum(0)
    level = raw @ old / raw.sum()
    simple = old * ((1 + MAX_LEVEL) / level) if end_day(fr.day) else old
    # Report deviations without forcing calendar-only agreement on the next unseen batch.
    w = {"joint": old, "edge": edge, "calendar_cap": simple}
    for key in ("calendar", "omit"):
        with design(key):
            mask, ratios, _ = predict(fr, fits[key][freeze_for(fr.day)], History())
            assert np.array_equal(m, mask)
            w[key] = ratios[METHODS.index("joint")]
    target = raw @ w["calendar"] / raw.sum()
    w["calendar_level"] = old * (target / level)
    w["calendar_shape"] = w["calendar"] * (level / target)
    q = np.stack([w[k] for k in METHOD])
    assert fr.signature() == before
    assert np.isfinite(q).all() and q.min() > 0
    assert (abs(q @ raw / raw.sum() - 1) <= MAX_LEVEL + 1e-9).all()
    return q


def validate_calendar():
    c = read(BOOK)
    f = read(OBSERVE)
    assert (
        c["code"] == inputs()
        and c["models"] == list(METHOD)
        and c["prior"] == hashfile(FOLLOW)
    )
    assert f["prior"] == hashfile(FUTURE) and f["ledger"] == hashfile(BOOK)
    assert sum(len(x) for x in c["batches"].values()) == 393 and len(c["extra"]) == 15
    return c


def read_prediction(key, fr, z, v, row):
    w = load_npz(WORK / "calendar" / key / f"{fr.day}.npz")["ratios"]
    assert fr.signature() == row["input"] and row["value"] == digest(
        mask=z["mask"], ratios=w
    )
    assert np.array_equal(w[0], v["weights"][NAMES.index("joint")])
    assert np.array_equal(w[1], v["weights"][NAMES.index("edge")])
    return w


def run(original=None):
    with workspace():
        ledger = validate()
        follow = verify_follow()
        src = inputs()
        bank = freeze.bank_data()
        models = {}
        training = {}
        for name in ("calendar", "omit"):
            with design(name):
                models[name] = freeze.train(bank)
                training[name] = [v.record for v in models[name].values()]
                print(name, [v["pairs"] for v in training[name]], flush=True)
        doc = {
            "prior": hashfile(FOLLOW),
            "code": src,
            "models": list(METHOD),
            "training": training,
            "batches": {},
            "extra": [],
        }

        def commit(key, fr, z, meta):
            v = load(key, fr, z, meta)
            ratios = estimate(fr, z, v, models)
            pack(WORK / "calendar" / key / f"{fr.day}.npz", ratios=ratios)
            return {
                "input": fr.signature(),
                "day": str(fr.day),
                "value": digest(mask=z["mask"], ratios=ratios),
            }, ratios

        for key in SECTIONS:
            records = doc["batches"][key] = []
            for (fr, _, _, _), mid, last in zip(
                batches(key, bank),
                ledger["records"][key],
                follow["batches"][key],
                strict=True,
            ):
                z = load_card(key, fr, mid)
                info, _ = commit(key, fr, z, last)
                records.append(info)
            print(key, len(records), flush=True)
        meta = {(r["key"], r["day"]): r for r in follow["special"]}
        previous = read(FUTURE)
        observations = []
        for future in (False, True):
            for key, fr, z in special(ledger, future):
                info, ratios = commit(key, fr, z, meta[key, str(fr.day)])
                doc["extra"].append(dict(key=key, **info))
                if not future:
                    continue
                ref = previous["records"][len(observations)]
                assert ref["inputs"] == fr.signature()
                row = {
                    k: ref[k]
                    for k in (
                        "day",
                        "cutoff",
                        "through",
                        "lead",
                        "mask",
                        "inputs",
                        "revision",
                    )
                }
                row["signature"] = info["value"]
                prod = row["models"] = {}
                for k, ratio in zip(METHOD, ratios, strict=True):
                    p = forecast(fr, z["mask"], ratio)
                    prod[k] = {
                        "adjustment": ratio.tolist(),
                        "signature": digest(ids=fr.ids, loads=p),
                        "total": float(p.sum()),
                        "hours": p.sum(0).tolist(),
                    }
                    if k in ref["models"]:
                        assert prod[k] == ref["models"][k]
                observations.append(row)
        assert src == inputs() and len(observations) == 2
        seal(BOOK, doc)
        now = datetime.now(LOCAL)
        stamp = (
            datetime.fromisoformat(original["generated"])
            if original is not None
            else datetime.fromisoformat(read(OBSERVE)["generated"])
            if OBSERVE.exists()
            else now
        )
        assert (
            datetime.fromisoformat(previous["generated"]) <= stamp <= now
            and stamp.date() == ASOF.date()
            and all(stamp.date() < date.fromisoformat(v["day"]) for v in observations)
        )
        receipt = {
            "prior": hashfile(FUTURE),
            "ledger": hashfile(BOOK),
            "generated": stamp.isoformat(),
            "records": observations,
        }
        if original is not None:
            assert receipt == original
        seal(OBSERVE, receipt)
        assert validate_calendar() == doc
        print("calendar sealed", hashfile(BOOK), hashfile(OBSERVE), stamp.isoformat())


if __name__ == "__main__":
    run()
