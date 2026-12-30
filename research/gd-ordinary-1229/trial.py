"""Issue candidates from dated input alone. Only scoring functions accept labels."""

from collections import defaultdict

import basis
import frames
import normal
import numpy as np
import signals
from basis import OUT, PRIOR, WORK, read
from data import digest, pack, save
from metrics import block_weights

KEYS = ("dec", "sim4", "sim5")


def issue(bank, name, methods, policy):
    records = {}
    for key in KEYS:
        ledger = signals.Ledger()
        rows = []
        for fr, m, p, _ in basis.load_forecasts(key, bank):
            sign = fr.signature()
            shifts, extra, used = policy(fr, m, p, ledger)
            assert len(shifts) == len(methods) and fr.signature() == sign
            assert all(d <= str(fr.end) for d in used)
            levels = signals.apply_level(fr, m, p, shifts)
            card = dict(**extra, levels=levels, shifts=shifts)
            pack(WORK / name / key / f"{fr.day}.npz", **card)
            rows.append(
                {
                    "day": str(fr.day),
                    "source": sign,
                    "baseline": digest(m=m, p=p),
                    "predictions": digest(**card),
                    "used": used,
                }
            )
        records[key] = rows
        print("issued", name, key, len(rows), flush=True)
    save(WORK / name / "issued.json", {"methods": methods, "records": records})


def join(bank, key, raw, name, methods):
    issued = read(WORK / name / "issued.json")
    assert list(methods) == issued["methods"]
    for (fr, m, p, g, y), rec in zip(
        basis.settle(key, bank, raw), issued["records"][key], strict=True
    ):
        assert (
            str(fr.day) == rec["day"]
            and rec["source"] == fr.signature()
            and digest(m=m, p=p) == rec["baseline"]
        )
        z = frames.load_npz(WORK / name / key / f"{fr.day}.npz")
        assert digest(**z) == rec["predictions"]
        np.testing.assert_array_equal(
            z["levels"], signals.apply_level(fr, m, p, z["shifts"])
        )
        if not signals.is_last(fr.day):
            yield fr, m, p, g, y, z


def score_row(fr, m, p, g, y, z):
    a = y[g].sum(0)
    curves = p[g & ~m].sum(0) + p[g & m].sum(0) * z["levels"][:, None]
    np.testing.assert_allclose(curves[0], p[g].sum(0), rtol=0, atol=1e-8)
    assert (a > 0).all() and (curves > 0).all()
    if fr.day.month == 12 or fr.day.day in (8, 22):
        all_p = p[None, :, :] * np.where(
            m[None, :, None], z["levels"][:, None, None], 1.0
        )
        np.testing.assert_array_equal(
            all_p[:, ~m], np.broadcast_to(fr.base[~m], all_p[:, ~m].shape)
        )
        np.testing.assert_allclose(all_p[:, g].sum(1), curves, rtol=0, atol=1e-8)
        shape = all_p[:, m].sum(1)
        np.testing.assert_allclose(
            shape / shape.sum(1)[:, None],
            np.broadcast_to(shape[0] / shape[0].sum(), shape.shape),
            rtol=0,
            atol=1e-10,
        )
        assert np.max(abs(shape.sum(1) / fr.base[m].sum() - 1)) <= 0.06 + 1e-10
    return {
        "day": str(fr.day),
        "n": int(g.sum()),
        "actual": a,
        "p": curves,
        "through": str(fr.end),
        "gap": (fr.day - fr.end).days,
    }


def score(rows, methods):
    summary = normal.metrics(rows, methods)
    a = np.stack([i["actual"] for i in rows])
    p = np.stack([i["p"] for i in rows])
    d = (a[:, None, :] - p).sum(2)
    h = abs(a[:, None, :] - p).sum(2)
    w = block_weights([i["day"] for i in rows])
    for j, k in enumerate(methods):
        s = summary["models"][k]
        den = a.sum(1)
        s["daily_pp"] = float(np.sum(abs(d[:, 0]) - abs(d[:, j])) * 100 / den.sum())
        s["daily_ci_pp"] = np.quantile(
            100 * (w @ (abs(d[:, 0]) - abs(d[:, j]))) / (w @ den), [0.025, 0.975]
        ).tolist()
        s["short_days"] = int((d[:, j] > 1e-8).sum())
        s["total_change"] = float((d[:, 0] - d[:, j]).sum())
        s["days_changed"] = int((abs(d[:, 0] - d[:, j]) > 1e-8).sum())
        s["tail_daily"] = float(
            np.sort(abs(d[:, j]) * 100 / den)[-int(np.ceil(len(rows) / 10)) :].mean()
        )
        s["best"] = rows[np.argmax(h[:, 0] - h[:, j])]["day"]
        s["worst"] = rows[np.argmin(h[:, 0] - h[:, j])]["day"]
    return summary


def split_score(rows, methods):
    groups = defaultdict(list)
    for r in rows:
        groups[r["day"][:7]].append(r)
    out = {}
    for key, z in groups.items():
        a = np.stack([r["actual"] for r in z])
        p = np.stack([r["p"] for r in z])
        e = a[:, None, :] - p
        h = abs(e).sum((0, 2)) * 100 / a.sum()
        d = abs(e.sum(2)).sum(0) * 100 / a.sum()
        net = e.sum((0, 2))
        out[key] = {
            "n": len(z),
            "hourly": h.tolist(),
            "daily": d.tolist(),
            "short_mwh": net.tolist(),
        }
    return out


def evaluate(bank, raw, fixed, name, methods, *, reference_scores=None):
    if reference_scores is None:
        raise ValueError("历史核验需要独立提供各期评分基准")
    samples = {}
    month = {}
    assert methods[0] == "joint"
    for key in KEYS:
        rows = []
        others = []
        for fr, m, p, g, y, z in join(bank, key, raw, name, methods):
            rows.append(score_row(fr, m, p, g, y, z))
            if key == "dec":
                keep = np.isin(fr.ids, sorted(fixed))
                assert keep.sum() == 448 and not (keep & ~g).any()
                others.append(score_row(fr, m, p, keep, y, z))
        if key == "dec":
            samples.update(
                dec18=rows[5:], dec23=rows, dec15=rows[5:-3], fixed18=others[5:]
            )
        else:
            assert len(rows) == 179
            samples[key] = rows
            month[key] = split_score(rows, methods)
    assert [r["day"] for r in samples["sim4"]] == [r["day"] for r in samples["sim5"]]
    scores = {k: score(v, methods) for k, v in samples.items()}
    for sub, s in read(PRIOR)["scores"].items():
        assert (
            s["coverage"] == scores[sub]["coverage"]
            and abs(s["den"] - scores[sub]["den"]) < 1e-7
        )
        for k in ("hourly", "daily", "net", "tail", "normalized"):
            assert (
                abs(scores[sub]["models"]["joint"][k] - s["models"]["both"][k]) < 1e-7
            )
    for key, ref in zip(
        KEYS[1:], reference_scores, strict=True
    ):
        assert abs(scores[key]["models"]["joint"]["hourly"] - ref) < 1e-9
    seals = read(WORK / name / "issued.json")["records"]
    compact = {
        k: digest(issued=np.array([r["predictions"] for r in v]))
        for k, v in seals.items()
    }
    totals = {"methods": methods, "issued": compact, "scores": scores, "months": month}
    save(OUT / f"{name}.json", totals)
    print_results(totals)
    return samples


def print_results(totals, keys=("dec18", "sim4", "sim5")):
    print("method | hourly daily net tail | ...")
    for k in totals["methods"]:
        res = [totals["scores"][u]["models"][k] for u in keys]
        print(
            f"{k:15}",
            " | ".join(
                f"{r['hourly']:.4f} {r['daily']:.4f} {r['net']:+6.0f} {r['tail']:.3f}"
                for r in res
            ),
            flush=True,
        )


def run():
    with basis.workspace():
        bank = frames.load_bank()
        name, methods = "changes", signals.FIRST_ROUND
        issue(bank, name, methods, signals.propose)
        raw, fixed = basis.labels()
        evaluate(bank, raw, fixed, name, methods)


if __name__ == "__main__":
    run()
