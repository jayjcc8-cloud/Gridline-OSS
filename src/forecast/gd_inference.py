"""Isolated, single-use inference process for the sealed Guangdong hour-blend fit."""

import hashlib
import json
from datetime import date, datetime
from pathlib import Path
import sys
from types import SimpleNamespace

MODEL = "forecast-schedule/gd-hour-blend-v1"
EXTENSIONS = "load-ml-sequence/deps"
CPU = "load-ml/cpu/lib/python3.12/site-packages"
RELEASE = None  # No private revision is authorized by this distribution.
FOLDERS = ("gd-forward-1230", "gd-reference-1229", "gd-ordinary-1229", "gd-feedback-1229/metering",
           "gd-feedback-1229", "gd-portfolio-1229", "gd-models-1229")


def verified_release(folder):
    """Check the sealed files without importing model code or unpickling weights."""
    if RELEASE is None:
        raise ValueError("未提供授权的定版推理包，不能执行此模型")
    manifest = folder / "release.json"
    if manifest.resolve() != manifest or not manifest.is_file():
        raise ValueError("广东温区混合模型清单缺失或路径无效")
    raw = manifest.read_bytes()
    if not __debug__ or hashlib.sha256(raw).hexdigest() != RELEASE:
        raise ValueError("广东温区混合模型清单未通过校验")
    expected = json.loads(raw)
    for name, digest in expected.items():
        path = folder / name
        if (not path.is_relative_to(folder) or path.resolve() != path or not path.is_file()
                or hashlib.sha256(path.read_bytes()).hexdigest() != digest):
            raise ValueError(f"广东模型文件未通过校验 {name}")
    if any(p.relative_to(folder).as_posix() not in expected for p in folder.rglob("*.py")):
        raise ValueError("模型目录存在未登记模块")
    return {**expected, "release.json": RELEASE}


def load_model():
    root = Path(__file__).resolve().parents[2]
    local = root / ".local"
    folder = local / MODEL
    verified_release(folder)
    sys.path[:0] = [str(folder / d) for d in FOLDERS] + [
        str(root), str(local / EXTENSIONS), str(local / CPU)]
    import portfolio_trial
    return portfolio_trial


def infer(request):
    t = load_model()
    np = t.np
    day, end = (date.fromisoformat(request[k]) for k in ("day", "end"))
    cutoff = datetime.fromisoformat(request["cutoff"])
    cities = set(request["cities"])
    if not set(t.TRIO) <= cities:
        return {"fallback": "三市气象映射不足"}
    weather = {key: {city: {date.fromisoformat(d): v for d, v in dates.items()}
                     for city, dates in request[key].items()} for key in ("observed", "issued")}
    w = SimpleNamespace(day=day, end=end, cutoff=cutoff, cities={c: c for c in cities}, **weather)
    met, fc, sources = t.data.day_weather(w)
    if not np.isfinite(met).all() or not np.isfinite(fc).all():
        return {"fallback": "三市逐时气象不完整"}
    rows = request["rows"]
    ids = np.array([r["user_code"] for r in rows])
    base = np.array([r["values"] for r in rows], float)
    locks = np.array([r["locked"] for r in rows])
    x = np.full((57 - (day-end).days, len(ids), 24), np.nan)
    for i, r in enumerate(rows):
        for stamp, amounts in r["loads"].items():
            d = date.fromisoformat(stamp)
            assert day - 56*t.DAY <= d <= end
            x[(d-day).days+56, i] = amounts
    fr = t.frames.Frame(day, cutoff, end, ids, x, met, fc, base, locks)
    eligible = int(t.pp.Population(fr).use.sum())
    if eligible < t.pp.MIN_COHORT:
        return {"fallback": "可调户不足", "eligible": eligible}
    adj, pairs = t._adjust(fr, cities)
    if adj is None:
        return {"fallback": "温度校正样本不足", "weather_pairs": len(pairs)}
    # A single frame per process. Estimate the ordinary target first, retaining
    # all prior month-end exclusions. The parent accounts for loss exactly once.
    if t.signals.is_last(day):
        last = t.signals.is_last
        t.signals.is_last = lambda d: d != day and last(d)
    card, factors = t._infer(fr, rows, adj)
    mask = card["m"]
    assert not (locks & mask).any() and max(pairs) <= str(end)
    assert np.all(card["p"][mask] >= 0) and np.isfinite(card["p"]).all()
    np.testing.assert_array_equal(card["p"][mask], base[mask] * card["r"])
    np.testing.assert_array_equal(card["p"][~mask], base[~mask])
    return dict(training=t.TRAINED, train_through=str(t.STOP), eligible=eligible,
                inputs=fr.signature(), weather=t.fingerprint(sources), weather_pairs=len(pairs),
                last_pair=max(pairs), pair_sources=t.fingerprint(pairs),
                weather_at=max(datetime.fromisoformat(s["available_at"]) for _, s in sources).isoformat(),
                adjusted=ids[mask].tolist(), ratio=card["r"].tolist(), factor=factors["hour_blend"])


if __name__ == "__main__":
    raw = sys.stdin.buffer.read()
    json.dump(dict(release=RELEASE, request=hashlib.sha256(raw).hexdigest(), **infer(json.loads(raw))),
              sys.stdout, allow_nan=False)
