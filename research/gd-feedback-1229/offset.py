"""A pre-delivery estimate of ordinary demand offsetting recurring end-of-month increases."""

from __future__ import annotations

from datetime import date, datetime

import numpy as np
from boundary import end_day, visible
from calendar_fit import METHOD, OBSERVE, read_prediction, validate_calendar
from data import ASOF, FIRST, LOCAL, digest, hashfile
from issue_follow import NAMES, load, verify_follow
from issue_round import seal
from levels import percentile
from predict_total import MAX_LEVEL
from review_pairs import load_card, special, validate
from source_round import HOME, OUT, SECTIONS, batches, forecast, freeze, read, workspace

FILE = OUT / "groups.json"
PROTOCOL = "withheld-digest-15"


def compare_to_week(hist, index):
    days = index - 7 * np.arange(1, 5)
    assert min(days) >= 0 and max(days) < len(hist)
    values = hist[days].sum(2).T
    return np.isfinite(values).sum(1) >= 3, percentile(values, 50)


def predict(fr, z, v, bank):
    assert end_day(fr.day)
    hist = visible(fr, bank)
    current = (fr.day - FIRST).days
    ok, ref = compare_to_week(hist, current)
    m = z["mask"]
    picked = v["increment"] > 0
    assert not (picked & ~m).any()
    w = v["weights"][NAMES.index("joint")]
    old = forecast(fr, m, w).sum(1)
    other = (~picked) & ok
    adjustable = other & m
    demand = float(ref[adjustable].sum())
    prior = float(old[adjustable].sum())
    assert demand > 0
    checks = []
    for t in v["reference_dates"]:
        d = date.fromisoformat(str(t))
        assert d <= fr.end and end_day(d)
        j = (d - FIRST).days
        valid, b = compare_to_week(hist, j)
        y = hist[j].sum(1)
        use = adjustable & valid & np.isfinite(y)
        if use.sum() < 0.5 * adjustable.sum() or b[use].sum() <= 0:
            continue
        checks.append(
            {
                "day": str(d),
                "n": int(use.sum()),
                "rate": float((y[use].sum() - b[use].sum()) / b[use].sum()),
            }
        )
    shift = (
        float(np.median([r["rate"] for r in checks]))
        if len(checks) >= 3
        else prior / demand - 1
    )
    exposure = fr.base[m].sum()
    base = float(w @ fr.base[m].sum(0))
    inc = float(v["increment"].sum())

    def scenario(r):
        offset = demand * (1 + r) - prior
        total = base + inc + offset
        capped = float(
            np.clip(total, exposure * (1 - MAX_LEVEL), exposure * (1 + MAX_LEVEL))
        )
        return {
            "rate": float(r),
            "offset": float(offset),
            "proposal": float(inc + offset),
            "adjusted": float(capped - base),
            "total": float(old.sum() + capped - base),
        }

    solution = scenario(shift)
    card = {
        "day": str(fr.day),
        "selected": int(picked.sum()),
        "up": inc,
        "baseline": float(old.sum()),
        "other_all": int(other.sum()),
        "other_reference": float(ref[other].sum()),
        "other_forecast": float(old[other].sum()),
        "other_active": int(adjustable.sum()),
        "adjustable_reference": demand,
        "adjustable_forecast": prior,
        "already": float(prior / demand - 1),
        "history": checks,
        "solution": solution,
        "neutral": float((prior - inc) / demand - 1),
        "cap_rate": float(
            (prior - inc + exposure * (1 + MAX_LEVEL) - base) / demand - 1
        ),
        "sensitivity": [
            scenario(rate) for rate in (0.0, -0.05, -0.10, -0.125, -0.15, -0.20)
        ],
    }
    updated = w * ((base + solution["adjusted"]) / base)
    assert abs(forecast(fr, m, updated).sum() - solution["total"]) < 1e-7
    assert abs((updated @ fr.base[m].sum(0)) / exposure - 1) <= MAX_LEVEL + 1e-10
    card["weight"] = updated.tolist()
    card["signature"] = digest(ids=fr.ids, loads=forecast(fr, m, updated))
    return card


def inputs():
    code = {k: hashfile(HOME / k) for k in ("groups.md", "offset.py")}
    assert code["groups.md"] == PROTOCOL
    return code


def verify():
    d = read(FILE)
    assert d["code"] == inputs() and d["prior"] == hashfile(OBSERVE)
    assert len(d["observations"]) == 2 and len(d["tests"]) == 12
    return d


def run(original=None):
    with workspace():
        first = validate()
        second = verify_follow()
        third = validate_calendar()
        bank = freeze.bank_data()
        doc = {
            "code": inputs(),
            "prior": hashfile(OBSERVE),
            "tests": [],
            "observations": [],
        }
        for key in SECTIONS[1:]:
            for (fr, _, _, _), x, y in zip(
                batches(key, bank),
                first["records"][key],
                second["batches"][key],
                strict=True,
            ):
                if not end_day(fr.day):
                    continue
                z = load_card(key, fr, x)
                v = load(key, fr, z, y)
                doc["tests"].append(dict(key=key, **predict(fr, z, v, bank)))
        masks = None
        for key, fr, z in special(first, True):
            v = load(
                key,
                fr,
                z,
                next(t for t in second["special"] if t["day"] == str(fr.day)),
            )
            w = read_prediction(
                key,
                fr,
                z,
                v,
                next(t for t in third["extra"] if t["day"] == str(fr.day)),
            )
            dec = end_day(fr.day)
            ratio = w[METHOD.index("edge" if dec else "omit")]
            card = {
                "day": str(fr.day),
                "inputs": fr.signature(),
                "hybrid": "edge" if dec else "omit",
                "hybrid_signature": digest(
                    ids=fr.ids, loads=forecast(fr, z["mask"], ratio)
                ),
            }
            if dec:
                card["offset"] = predict(fr, z, v, bank)
                masks = (fr.ids, v["increment"] > 0)
            doc["observations"].append(card)
        distinct, flags = masks
        assert flags.sum() == 106
        for key, fr, z in special(first, True):
            assert set(fr.ids) == set(distinct)
            hit = np.isin(fr.ids, distinct[flags])
            r = next(r for r in doc["observations"] if r["day"] == str(fr.day))
            r["month_end_indices"] = np.flatnonzero(hit).tolist()
            r["names_hash"] = digest(ids=np.sort(fr.ids[hit]))
        assert len(doc["tests"]) == 12 and doc["code"] == inputs()
        now = datetime.now(LOCAL)
        ts = (
            datetime.fromisoformat(original["generated"])
            if original is not None
            else datetime.fromisoformat(read(FILE)["generated"])
            if FILE.exists()
            else now
        )
        assert (
            datetime.fromisoformat(read(OBSERVE)["generated"]) <= ts <= now
            and ts.date() == ASOF.date()
        )
        doc["generated"] = ts.isoformat()
        if original is not None:
            assert original == doc
        seal(FILE, doc)
        assert verify() == doc
        print("group proposals sealed", hashfile(FILE), ts.isoformat())


if __name__ == "__main__":
    run()
