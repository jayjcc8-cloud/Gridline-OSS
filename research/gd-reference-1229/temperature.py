"""Weather bias from previous forecasts and observations inside the current issue window only."""

import archive
import collective
import frames
import layers
import numpy as np
import population as pp
import signals
import trial
from data import DAY, digest, pack, save
from inputs_local import read
from predict_total import History

VARIANTS = ("hour", "daily", "shared", "target", "full", "all_weather")
METHODS = ("joint", "primary", *VARIANTS)


def adjust(fr, history):
    errors = []
    for d, _, _, _ in history.previous:
        assert d < fr.day
    for d, pair in history.issued:
        if d > fr.end or fr.end - d > 20 * DAY:
            continue
        j = (d - fr.day).days + 56
        assert 0 < j < len(fr.met)
        assert fr.day - 56 * DAY + j * DAY == d
        errors.append(fr.met[j - 1 : j + 1] - pair)
    _, _, calibrated, used = history.terms(fr)
    assert len(used["weather"]) == len(errors)
    avg = np.mean(errors, axis=0)[:, :, 0] if len(errors) >= 4 else np.zeros((2, 24))
    ans = dict.fromkeys(VARIANTS)
    for tag, off in (
        ("hour", 0.5 * avg),
        ("daily", 0.5 * avg.mean(1, keepdims=True)),
        ("shared", 0.5 * avg[-1:]),
        ("target", np.array([[0.0], [0.5]]) * avg),
        ("full", avg),
    ):
        sample = fr.fc.copy()
        sample[:, :, 0] += np.clip(off, -2.0, 2.0)
        ans[tag] = sample
    np.testing.assert_allclose(
        ans["shared"][:, :, 0], calibrated[:, :, 0], atol=1e-12, rtol=0
    )
    ans["all_weather"] = calibrated
    return ans, used["weather"]


def wx_linear(z, est, tnew, told, weekend):
    # Exactly the weather+calendar part of Population. No retraining on the evaluation dates.
    x = z["design"].copy()
    shift = (pp.climate(tnew[1:], tnew[:1]) - pp.climate(told[1:], told[:1]))[0]
    x[: len(shift)] += shift
    if weekend:
        x[-19:-15] += shift[[1, 2, 7, 8]]
    b, coef = est.linear["weather"]
    row = ((x - est.mean) / est.std).clip(-4, 4)
    return float(np.clip(b[0] + row[: len(coef)] @ coef[:, 0], -1.0, 1.0))


def calculate(fr, m, p, h, models, alt=False, *, weather_inputs=None):
    base = collective.issued("layers", fr, m, p, alt)
    z = collective.issued("collective", fr, m, p, alt)
    inputs, used = adjust(fr, h) if weather_inputs is None else weather_inputs
    s = dict(zip(layers.PARTS, base["parts"], strict=True))
    wx = s["modeled"]
    denom = 0.25 * s["rate"] * s["rest_size"]
    prior = base["shifts"][layers.METHODS.index("primary")]
    t = frames.freeze_for(fr.day)
    model = models[t, (fr.day - fr.end).days]
    assert model.last <= model.stop == t <= fr.end
    announced = []
    if z["eligible"].sum() >= pp.MIN_COHORT:
        from response import kind

        weekend = kind(fr.day, fr.t) >= 2
        for fc in [fr.fc, *inputs.values()]:
            announced.append(wx_linear(z, model, fc, fr.fc, weekend))
        assert abs(announced[0] - wx) < 1e-9
        if fr.day.month == 12 or fr.day.day in (1, 8, 20):
            from dataclasses import replace

            for i, k in enumerate(inputs, 1):
                matched = pp.Population(replace(fr, fc=inputs[k]))
                ref = model.predict(matched)[pp.FAMILY.index("weather"), 0]
                assert abs(ref - announced[i]) < 1e-9
    else:
        announced = np.zeros(1 + len(inputs))
        assert denom == 0.0
    ann = np.array(announced)
    return (
        np.r_[0.0, prior + denom * (ann - wx)],
        {
            "weather": ann,
            "temperature": np.stack(
                [v[:, :, 0] - fr.fc[:, :, 0] for v in inputs.values()]
            ),
        },
        used,
    )


def issue(bank):
    collective.receipts.cache_clear()
    models = pp.prepare(bank)
    assert {f"{s}-{lag}": f.record for (s, lag), f in models.items()} == read(
        archive.WORK / "collective" / "fit.json"
    )
    slots = {k: History() for k in trial.KEYS}
    from collections import deque

    for h in slots.values():
        h.issued = deque(maxlen=30)

    def propose(fr, m, p, ledger):
        key = collective.series(fr)
        h = slots[key]
        if key == "dec" and fr.day.day == 23:
            alt, ma, pa = archive.variant(fr)
            shifts, extra, ds = calculate(alt, ma, pa, h, models, True)
            assert all(d <= str(alt.end) for d in ds)
            card = dict(
                **extra, shifts=shifts, levels=signals.apply_level(alt, ma, pa, shifts)
            )
            pack(archive.WORK / "temperature/alt.npz", **card)
            save(
                archive.WORK / "temperature/alt.json",
                {
                    "inputs": alt.signature(),
                    "baseline": digest(m=ma, p=pa),
                    "forecast": digest(**card),
                },
            )
        ans = calculate(fr, m, p, h, models)
        h.advance(fr)
        h.issued.append((fr.day, fr.fc))
        return ans

    trial.issue(bank, "temperature", METHODS, propose)


if __name__ == "__main__":
    with archive.workspace():
        issue(frames.load_bank())
