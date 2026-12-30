"""Deliberately post-outcome comparisons. Never imported into any issue-time decision."""

from dataclasses import replace

import archive
import basis
import collective
import collective_review as cr
import frames
import layers
import numpy as np
import population as pp
import signals
import trial
from data import ASOF, DAY, FIRST, check, production, reader, save
from inputs_local import OLD, read

SCENARIOS = (
    "joint",
    "primary",
    "observed_weather",
    "observed_temperature",
    "observed_other",
    "known_net_share",
)
WEATHER = SCENARIOS[1:-1]


def readings():
    day = ASOF.date() + DAY
    with reader() as c:
        check(c)
        info, data = production(c, day, ASOF)
        assert info == next(
            r for r in read(OLD / "inputs.json") if r["day"] == str(day)
        )
    return {day - (56 - i) * DAY: z for i, z in enumerate(data["met"])}


def weather_estimates(fr, fit, obs, c):
    assert obs.shape == fr.fc.shape and np.isfinite(obs).all()
    t = fr.fc.copy()
    t[:, :, 0] = obs[:, :, 0]
    other = obs.copy()
    other[:, :, 0] = fr.fc[:, :, 0]
    weather = []
    for x in (fr.fc, obs, t, other):
        z = pp.Population(replace(fr, fc=x))
        np.testing.assert_array_equal(z.a, c["anchor"])
        np.testing.assert_array_equal(z.use, c["eligible"])
        wx = fit.predict(z)[pp.FAMILY.index("weather"), 0]
        weather.append(wx)
    assert abs(weather[0] - c["modeled"][1, 0]) < 1e-10
    return weather


def evaluate(rows):
    a = np.stack([r["actual"] for r in rows])
    x = np.stack([r["p"] for r in rows])
    h = abs(x - a[:, None, :]).sum(2)
    d = abs((x - a[:, None, :]).sum(2))
    return {
        k: {
            "n": len(rows),
            "hourly": float(100 * h[:, j].sum() / a.sum()),
            "daily": float(100 * d[:, j].sum() / a.sum()),
            "vs_primary_pp": float(100 * (h[:, 1] - h[:, j]).sum() / a.sum()),
            "win": int((h[:, 1] - h[:, j] > 1e-8).sum()),
            "loss": int((h[:, 1] - h[:, j] < -1e-8).sum()),
        }
        for j, k in enumerate(SCENARIOS)
    }


def summarize(rows):
    d = [r["day"] for r in rows]
    v = np.stack([r["shares"] for r in rows])
    truth = v[:, 0]
    return {
        name: cr.hits(d, truth, v[:, i + 1], ref=v[:, 1])
        for i, name in enumerate(WEATHER)
    }


def run():
    with archive.workspace():
        collective.receipts.cache_clear()
        bank = frames.load_bank()
        fits = pp.prepare(bank)
        assert {f"{s}-{lag}": f.record for (s, lag), f in fits.items()} == read(
            archive.WORK / "collective" / "fit.json"
        )
        december = readings()
        raw, _ = basis.labels()
        results = {}
        for key in trial.KEYS:
            rows, stats = [], []
            for fr, m, p, g, y, z in trial.join(
                bank, key, raw, "layers", layers.METHODS
            ):
                if key == "dec" and fr.day.day < 8:
                    continue
                c = collective.issued("collective", fr, m, p)
                e = collective.issued("expiry", fr, m, p)
                step, clean, *_ = layers.parts(fr, m, p, c, e, refresh=False)
                use = m & c["eligible"] & (abs(step + clean) < 1e-8)
                parts = dict(zip(layers.PARTS, z["parts"], strict=True))
                assert int(parts["residual"]) == use.sum()
                shifts = np.full(len(SCENARIOS), step.sum() + clean.sum())
                shifts[0] = 0.0
                if use.sum() >= pp.MIN_COHORT:
                    i = (fr.day - FIRST).days
                    if key == "dec":
                        obs = np.stack([december[fr.day - DAY], december[fr.day]])
                    else:
                        obs = bank["weather"][i - 1 : i + 1]
                    model = fits[frames.freeze_for(fr.day), (fr.day - fr.end).days]
                    wx = weather_estimates(fr, model, obs, c)
                    actual = y.sum(1)
                    available = use & g
                    assert available.sum() >= pp.MIN_COHORT
                    known = pp.vector(actual, c["anchor"], available)[0]
                    overall = pp.vector(actual, c["anchor"], g & c["eligible"])[0]
                    shares = [*wx, known]
                    shifts[1:] += (
                        0.25
                        * parts["rate"]
                        * parts["rest_size"]
                        * (np.array(shares) - parts["embedded"])
                    )
                    stats.append(
                        {
                            "day": str(fr.day),
                            "shares": [float(x) for x in (overall, *wx)],
                            "real_subset": float(known),
                            "weather_forecast": fr.fc[-1].mean(0).tolist(),
                            "weather_measured": obs[-1].mean(0).tolist(),
                        }
                    )
                levels = signals.apply_level(fr, m, p, shifts)
                assert (
                    abs(levels[1] - z["levels"][layers.METHODS.index("primary")])
                    < 1e-10
                )
                row = trial.score_row(fr, m, p, g, y, {"levels": levels})
                rows.append(row)
            result = {"scores": evaluate(rows), "direction": summarize(stats)}
            if key == "dec":
                result["illustrations"] = [
                    r
                    for r in stats
                    if r["day"]
                    in (
                        "2026-12-14",
                        "2026-12-17",
                        "2026-12-18",
                        "2026-12-20",
                        "2026-12-25",
                    )
                ]
            else:
                result["june"] = {
                    "scores": evaluate([r for r in rows if r["day"][5:7] == "06"]),
                    "direction": summarize([r for r in stats if r["day"][5:7] == "06"]),
                }
            original = read(archive.OUT / "layers.json")["scores"][
                "dec18" if key == "dec" else key
            ]
            for k in SCENARIOS[:2]:
                assert (
                    abs(result["scores"][k]["hourly"] - original["models"][k]["hourly"])
                    < 1e-9
                )
            print(
                key,
                [round(r["hourly"], 4) for r in result["scores"].values()],
                [(r["hit"], round(r["mae"], 4)) for r in result["direction"].values()],
            )
            results[key] = result
        save(archive.OUT / "post_outcome.json", results)


if __name__ == "__main__":
    run()
