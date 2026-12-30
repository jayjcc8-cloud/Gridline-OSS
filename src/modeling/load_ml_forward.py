"""Frozen Guangdong 16 → 27 → 22 validation. Never train on prospective labels."""

import hashlib
from collections import deque
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from ..markets.day_types import known_day_type
from . import load_ml_conditional as conditional
from . import load_ml_heat as heat
from . import load_ml_inputs as inputs
from . import load_ml_overrun as risk
from . import load_ml_sequence as sequence
from . import load_ml_zero as zero
from . import similar_balance, similar_days, similar_fusion
from .load_ml_fusion import half_allocation

VERSION = "gd_16_27_22_regional_v1"
PREDICTION_VERSION = "gd_16_27_22_regional_v2"
LAST = "2026-11-19"


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _train(lag, temp, path):
    import numpy as np

    rows = deque(maxlen=42)
    thermal, errors = [], []
    frames = heat.frames(lag, input_root=temp, history=thermal)
    for info, protected, anchor, original, data in frames:
        day = info["day"]
        if day > LAST or (errors and errors[-1][0] >= day):
            raise ValueError("定版训练日期越界或重复")
        mask, y = data["mask"], data["y"]
        x, c = sequence.features(data, anchor)
        keep = mask & ~protected
        rows.append(
            {
                "day": day,
                "x": x[keep],
                "c": c[keep],
                "y": np.clip(((y - anchor) / data["scale"][:, None])[keep], -6, 6).astype("f"),
            }
        )
        features = risk.design(info, original, data["base"], data["seq"], protected, data["temp"])
        errors.append((day, features, *risk.labels(original[mask], y[mask])))
    if len(errors) != 185 or errors[-1][0] != LAST or errors[0][0] != "2026-05-06":
        raise ValueError("广东开发期与定版窗口不符")
    net = sequence.fit(sequence.eligible(rows, LAST))
    past = heat.visible(thermal, LAST)
    users = sorted(set().union(*(r[3].keys() for r in past)))
    empty = np.full(4, np.nan)
    np.savez_compressed(
        path,
        version=VERSION,
        lag=lag,
        **{k: v.numpy() for k, v in net.state_dict().items()},
        days=[r[0] for r in errors],
        features=[r[1] for r in errors],
        over=[r[2] for r in errors],
        gaps=[r[3] for r in errors],
        dates=[r[0] for r in past],
        weather=[r[1] for r in past],
        kinds=[r[2] for r in past],
        users=users,
        ratios=[[r[3].get(u, empty) for u in users] for r in past],
    )


def prepare(folder):
    """One-off calibration from the sealed revision. Keep only weights and small training statistics."""
    import torch

    torch.set_num_threads(1)
    manifest = Path(".local/algorithm-freeze-20261216/checks/inputs.sha256")
    verified = 0
    for line in manifest.read_text(encoding="utf-8").splitlines():
        expected, name = line.split("  ", 1)
        if name.startswith(
            (
                ".local/load-ml-fusion/predictions/",
                ".local/load-ml-rank-fusion/predictions/",
                ".local/load-ml-sequence/predictions/",
            )
        ) or name in (
            ".local/similar-history/guangdong-long.jsonl",
            ".local/similar-lag-bias/regional4.jsonl",
            ".local/similar-lag-bias/regional5.jsonl",
        ):
            if digest(Path(name)) != expected:
                raise ValueError(f"定版输入已变动 {name}")
            verified += 1
    if verified != 1113:
        raise ValueError("定版训练输入不完整")
    with TemporaryDirectory(dir=folder) as tmp:
        temp = Path(tmp)
        inputs.prepare("guangdong", output=temp)
        for lag in (4, 5):
            path = temp / f"{VERSION}-{lag}.npz"
            _train(lag, temp, path)
            checksum = digest(path)
            dest = folder / path.name
            if not dest.exists():
                dest.hardlink_to(path)
            if digest(dest) != checksum:
                raise ValueError("与已冻结模型不符，请另起版本")
            print(path.name, checksum, flush=True)
    return {str(i): digest(folder / f"{VERSION}-{i}.npz") for i in (4, 5)}


def _regional(pack, leaders):
    trial = pack["profile_trial"]
    o = pack["origin"]
    rows = [r for city in pack["forecasts"].values() for r in city if r["date"] == o["day"]]
    if len(rows) != len(pack["audit"]["weights"]) or not rows:
        raise ValueError("缺少组合城市的预报批次")
    if any(
        not datetime.fromisoformat(r["issued_at"])
        <= datetime.fromisoformat(r["available_at"])
        <= datetime.fromisoformat(o["cutoff"])
        for r in rows
    ):
        raise ValueError("气象到件时间越界")
    primary = {
        "mode": "regional",
        "market": pack["market"],
        "portfolio": pack["portfolio"],
        "revision": o["input_revision"],
        "day": o["day"],
        "cut": o["cutoff"],
        "end": o["last"],
        "through": pack["load_through"],
        "kind": o["target_kind"],
        "issued": max(r["issued_at"] for r in rows),
        "available": max(r["available_at"] for r in rows),
        "refs": list(map(str, pack["results"]["similar"]["reference_dates"])),
        "leaders": leaders,
        "rates": [b["rates"]["kind_protected"] for b in trial["common_bias"]["blocks"]] or ["0"] * 4,
        "curves": {
            k: trial["variants"][v]["predictions"] for k, v in (("K", "keep_alert"), ("F", "leader_share"))
        },
    }
    # The local feed has a single city-weighted run. Never pass it twice as an independent source.
    return similar_fusion.fuse({"regional": primary}, protect_leaders=True)


def _infer(model, info, users, data, protected, anchor, pooled, record, temperatures, *, zero_bands=None):
    import numpy as np
    import torch

    day, end = date.fromisoformat(info["day"]), info["end"]
    if (
        str(model["version"]) != VERSION
        or int(model["lag"]) != info["lag"]
        or max(model["days"]) != LAST
        or max(model["dates"]) > LAST
        or LAST > end
    ):
        raise ValueError("训练窗口、版本或可见实绩不符")
    x, c = sequence.features(data, anchor)
    net = sequence.network(c.shape[1])
    net.load_state_dict({k: torch.from_numpy(model[k]) for k in net.state_dict()})
    with torch.no_grad():
        move = net.eval()(torch.from_numpy(x), torch.from_numpy(c)).numpy() * data["scale"][:, None]
    pick = conditional.choice(info["source"], True, day)
    corrected = sequence.correction(anchor, move, protected, pick)
    archived_users = model["users"].tolist()
    history = [
        (d, w, k, dict(zip(archived_users, y, strict=True)))
        for d, w, k, y in zip(model["dates"], model["weather"], model["kinds"], model["ratios"], strict=True)
    ]
    current = heat.design(day, temperatures)
    original, ready = heat.correct(info, users, data, current, history, corrected, protected)
    # Round 27 uses the half blend on the missing-source branch, without a shared tree.
    locked, allocated = half_allocation(users, record, protected, original, pooled, data["base"])
    if not np.allclose(allocated.sum(0), original.sum(0), atol=1e-8, rtol=0):
        raise ValueError("分配前后逐时总量不符")
    errors = list(zip(model["days"].tolist(), model["features"], model["over"], model["gaps"], strict=True))
    features = risk.design(info, original, data["base"], data["seq"], protected, data["temp"])
    audit, risks, gap = risk.estimate(errors, end, features)
    before, rates = risk.adjustment(allocated, protected, risks, gap)
    counts = zero.calibrate(model["days"].tolist(), info["lag"], date.fromisoformat(end)) if zero_bands else {}
    final, zero_model = zero.allocate(before, users, protected, locked, zero_bands or {}, counts)
    curves = {}
    for name, values in (("round16", original), ("round27", allocated), ("before_zero", before), ("ml", final)):
        if (
            values.shape != (len(users), 24)
            or not np.isfinite(values).all()
            or not np.array_equal(values[protected], anchor[protected])
        ):
            raise ValueError("机器学习输出异常或修改了保护户")
        curves[name] = dict(zip(users, values.tolist(), strict=True))
    return {
        "curves": curves,
        "training": audit,
        "zero_model": zero_model,
        "choice": pick,
        "temperature": data["temp"].tolist(),
        "heat_users": int((ready.any(1) & ~protected).sum()),
        "continuous": current is not None,
        "risk": risks[risk.RISK].tolist(),
        "gap": gap.tolist(),
        "rates": rates.tolist(),
    }


def predict(folder, checksums, pack, history, valid, temperatures, *, zeroed):
    import numpy as np
    import torch

    torch.set_num_threads(1)
    o = pack["origin"]
    day, end = date.fromisoformat(o["day"]), date.fromisoformat(pack["load_through"])
    cutoff = datetime.fromisoformat(o["cutoff"])
    if pack["market"] != "guangdong" or o["input_revision"] < inputs.REVISIONS["guangdong"] or str(end) < LAST:
        raise ValueError("广东训练集尚不可用")
    lag = 4 if (day - end).days <= 5 else 5
    path = folder / f"{VERSION}-{lag}.npz"
    if digest(path) != checksums[str(lag)]:
        raise ValueError("机器学习权重与定版指纹不符")
    trial = pack["profile_trial"]
    if trial["status"] != "trial" or pack["pool_trial"]["status"] != "trial":
        raise ValueError("缺少同源画像或分时预测")
    users = sorted(pack["results"]["similar"]["predictions"])
    masses = similar_days.recent_masses(history, valid, date.fromisoformat(o["last"]))
    leaders = sorted(set().union(*similar_balance.leaders(trial["variants"]["keep_alert"]["predictions"], masses)))
    fused = _regional(pack, leaders)
    protected = np.array([u in leaders for u in users])
    pool = {d for d in set().union(*valid.values()) if known_day_type(d, cutoff) == o["target_kind"]}
    hist = {u: {d: {"x": np.asarray(history[u][d]["amounts"], float)} for d in valid[u]} for u in users}
    seq, scale, profile = inputs.profiles(users, hist, valid, pool, end, o["target_kind"])
    temp = np.array([b["target_c"] for b in trial["downside"]["blocks"]])
    temperatures = {**temperatures, day: temp}
    info = {
        "source": "回退",
        "lag": lag,
        "day": str(day),
        "end": str(end),
        "kind": o["target_kind"],
        "period": conditional.calendar_group(day),
    }

    def matrix(curves):
        return np.array([curves[u] for u in users], float)

    data = {
        "base": matrix(pack["results"]["similar"]["predictions"]),
        "seq": seq,
        "scale": scale,
        "profile": profile,
        "temp": temp,
    }
    pooled = matrix(pack["pool_trial"]["predictions"]["pool"])
    details = {
        u: {"weights": v["pool"]} if all(v["pool"]) else {} for u, v in pack["pool_trial"]["details"].items()
    }
    with np.load(path, allow_pickle=False) as model:
        result = _infer(
            model,
            info,
            users,
            data,
            protected,
            matrix(fused["predictions"]),
            pooled,
            {"end": str(end), "details": details},
            temperatures,
            zero_bands=zero.groups(history, valid, end, zeroed),
        )
    return dict(
        **result,
        **info,
        version=PREDICTION_VERSION,
        weights_version=VERSION,
        checksum=checksums[str(lag)],
        protected=leaders,
        fusion=fused["status"],
        rejected=fused["rejected"],
        training_revision=inputs.REVISIONS["guangdong"],
    )
