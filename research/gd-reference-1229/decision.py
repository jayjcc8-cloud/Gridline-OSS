"""Decide if a warning should gate the continuous adjustment using the same frozen levels."""

import archive
import basis
import collective
import collective_review as cr
import frames
import layers
import numpy as np
import population as pp
import temperature
import trial
from data import digest, save
from inputs_local import read

METHODS = ("joint", "references", "new_only", "calls_only", "continuous")
GROUPS = ("new", "same", "opposite", "silent", "unavailable")


def classify(a, b, valid):
    if not valid:
        return "unavailable"
    old, flag = cr.classes([b, (a + b) / 2])
    if not flag:
        return "silent"
    if not old:
        return "new"
    return "same" if old == flag else "opposite"


def choose(fr, m, p, issued):
    ref = collective.issued("layers", fr, m, p)
    features = collective.issued("collective", fr, m, p)
    b = features["embedded"][0, 0]
    wx = issued["weather"][temperature.VARIANTS.index("hour") + 1]
    case = classify(wx, b, features["eligible"].sum() >= pp.MIN_COHORT)
    v = ref["levels"][layers.METHODS.index("clean_prior")]
    adjusted = issued["levels"][temperature.METHODS.index("hour")]
    if case == "unavailable":
        assert abs(adjusted - v) < 1e-10
    new = case == "new"
    flagged = case in GROUPS[:3]
    levels = np.array(
        [1, v, adjusted if new else v, adjusted if flagged else v, adjusted]
    )
    return case, levels


def evaluate(bank, key, raw):
    rows = []
    assignments = []
    for fr, m, p, g, y, issued in trial.join(
        bank, key, raw, "temperature", temperature.METHODS
    ):
        if key == "dec" and fr.day.day < 8:
            continue
        case, levels = choose(fr, m, p, issued)
        assignments.append(case)
        rows.append(trial.score_row(fr, m, p, g, y, {"levels": levels}))
    score = trial.score(rows, METHODS)
    group = np.array(assignments)
    q = np.stack([r["actual"] for r in rows])
    predictions = np.stack([r["p"] for r in rows])
    hourly = (abs(predictions - q[:, None, :])).sum(2)
    signed = (q[:, None, :] - predictions).sum(2)
    daily = abs(signed)
    shift = signed[:, 1] - signed[:, -1]
    h = hourly[:, 1] - hourly[:, -1]
    d = daily[:, 1] - daily[:, -1]
    subs = {}
    for tag in GROUPS:
        keep = group == tag
        subs[tag] = {
            "n": int(keep.sum()),
            "hourly_saved": float(h[keep].sum()),
            "daily_saved": float(d[keep].sum()),
            "same_direction": int(((signed[:, 1] * shift > 1e-8) & keep).sum()),
            "better": int(((h > 1e-8) & keep).sum()),
            "worse": int(((h < -1e-8) & keep).sum()),
            "net_shift": float(shift[keep].sum()),
        }
    results = score["models"]
    sample = "dec18" if key == "dec" else key
    for model, source, which in (
        ("references", "layers", "clean_prior"),
        ("continuous", "temperature", "hour"),
    ):
        old = read(archive.OUT / f"{source}.json")["scores"][sample]["models"][which]
        assert results[model] == old
    for tag, members in (
        ("new_only", GROUPS[:1]),
        ("calls_only", GROUPS[:3]),
        ("continuous", GROUPS),
    ):
        saved = sum(subs[t]["hourly_saved"] for t in members)
        assert (
            abs(results[tag]["gain_mwh"] - results["references"]["gain_mwh"] - saved)
            < 1e-7
        )
    warning = read(archive.OUT / "early_check.json")[key]["tests"]["hour"]
    for tag, details in warning["calls"].items():
        assert details["calls"] == subs[tag]["n"]
    out = {
        "score": score,
        "parts": subs,
        "assignment": digest(g=group, dates=np.array([r["day"] for r in rows])),
    }
    if key == "dec":
        out["dates"] = [
            {
                "day": r["day"],
                "type": t,
                "gain": float(gain),
                "increment": float(delta),
                "hourly_abs": e.tolist(),
                "gap": miss.tolist(),
            }
            for r, t, gain, delta, e, miss in zip(
                rows, group, h, shift, hourly, signed, strict=True
            )
        ]
    print(
        key,
        [round(s["hourly"], 4) for s in results.values()],
        [round(d["hourly_saved"], 2) for d in subs.values()],
    )
    return out


def run():
    with archive.workspace():
        bank = frames.load_bank()
        raw, _ = basis.labels()
        report = {k: evaluate(bank, k, raw) for k in trial.KEYS}
        save(archive.OUT / "decision.json", report)


if __name__ == "__main__":
    run()
