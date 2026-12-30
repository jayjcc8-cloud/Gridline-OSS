"""Freeze a read-only reference-day experiment and score externally supplied hourly curves."""

import argparse
import gzip
import json
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import TemporaryDirectory

from ..amounts import exact_difference, exact_sum
from ..local_db import ROOT, local_connection
from ..markets import read_snapshot
from ..versions import fingerprint, frozen_json, load_frozen
from . import direct_load, preprocessing, selection_replay
from .load_patterns import KINDS, group

DEFAULT_ROOT = ROOT / ".local" / "reference-benchmarks"


def _index(data):
    return [(r["day"], r["cutoff"], u) for r in data["rows"] if r["day"] in data["daily"] for u in data["common"]]


def submission(data, stamp, model, predictions=None):
    rows = []
    for day, cutoff, user in _index(data):
        row = {"day": day, "cutoff": cutoff, "user_code": user}
        if predictions is not None:
            row["hours"] = predictions.get(day, {}).get(user)
        rows.append(row)
    origins = [{k: r[k] for k in ("day", "cutoff", "target_kind", "last", "input_revision",
                                  "snapshot_id", "roster_version", "profile_release") if k in r}
               for r in data["rows"] if r["day"] in data["daily"]]
    return {"benchmark_id": stamp, "model": model, "market": data["market"], "unit": "MWh",
            "origins": origins, "rows": rows}


def _write_submissions(path, data, stamp, examples):
    files = {"request.json": submission(data, stamp, "")}
    if examples:
        files["example.json"] = submission(data, stamp, direct_load.VERSION, examples)
    for name, content in files.items():
        file = path / name
        if file.exists():
            if json.loads(file.read_text(encoding="utf-8")) != content:
                raise ValueError(f"{name} 已有不同内容，请保留原件并指定其他输出位置")
        else:
            with file.open("x", encoding="utf-8") as stream:
                stream.write(frozen_json(content))


def save(data, output, examples=None):
    if not data["common"]:
        raise ValueError("没有共同用户，无法冻结评测")
    # Keep the model under test completely outside the content hash and the eligibility decisions.
    data = json.loads(frozen_json(data))
    stamp = fingerprint(data)
    path = output / (data["market"] + "-" + data["mode"] + "-" + stamp)
    output.mkdir(parents=True, exist_ok=True)
    if path.exists():
        load(path)
        _write_submissions(path, data, stamp, examples)
        return path
    with TemporaryDirectory(dir=output) as temp:
        work = Path(temp)
        with gzip.open(work / "reference.json.gz", "wt", encoding="utf-8") as stream:
            stream.write(frozen_json(data))
        _write_submissions(work, data, stamp, examples)
        work.rename(path)
    return path


def load(path):
    with gzip.open(path / "reference.json.gz", "rt", encoding="utf-8") as stream:
        data = json.load(stream)
    stamp = fingerprint(data)
    if path.name != data["market"] + "-" + data["mode"] + "-" + stamp:
        raise ValueError("基准指纹不符，请使用原始冻结目录")
    return data, stamp


def _validated(data, stamp, challenge):
    if not isinstance(challenge, dict) or not isinstance(challenge.get("rows"), list) or not challenge["rows"]:
        raise ValueError("请使用基准生成的提交模板")
    if (challenge.get("benchmark_id") != stamp or not isinstance(challenge.get("model"), str)
            or not challenge["model"].strip()):
        raise ValueError("基准版本不符或缺少模型版本")
    if (challenge.get("market") != data["market"] or challenge.get("unit") != "MWh"
            or challenge.get("origins") != submission(data, stamp, "")["origins"]):
        raise ValueError("市场、单位或逐日输入版本不匹配")
    expected = set(_index(data))
    curves = {}
    for row in challenge.get("rows", []):
        if not isinstance(row, dict) or any(not isinstance(row.get(k), str) for k in ("day", "cutoff", "user_code")):
            raise ValueError("每行须包含交付日、资料截止时刻及用户编号")
        key = row.get("day"), row.get("cutoff"), row.get("user_code")
        if key in curves or key not in expected:
            raise ValueError("日期、截止时刻或用户不匹配，或重复提交同一户日")
        hours = row.get("hours")
        if not isinstance(hours, list) or len(hours) != 24:
            raise ValueError("每个户日须有 24 个小时值")
        try:
            values = [Decimal(str(x)) for x in hours]
        except InvalidOperation as exc:
            raise ValueError("电量含缺失或非法值") from exc
        if not all(x.is_finite() for x in values):
            raise ValueError("电量须为有限数")
        curves[key] = list(map(str, values))
    if curves.keys() != expected:
        raise ValueError(f"缺少 {len(expected - curves.keys())} 个固定户日，不得缩小评分范围")
    return curves


def score(path, challenge, *, baseline=None):
    data, stamp = load(path)
    curves = _validated(data, stamp, challenge)
    for (day, _, user), values in curves.items():
        data["daily"][day][user]["challenger"] = values
    methods = ["shift", "challenger", "profile", "weather"]
    if baseline is not None:
        for (day, _, user), values in _validated(data, stamp, baseline).items():
            data["daily"][day][user]["baseline"] = values
        methods = ["baseline", "challenger", "shift", "profile", "weather"]
    if data["mode"] == "manual":
        methods.append("manual")
    result = selection_replay.report(data, methods)
    by_kind = defaultdict(list)
    for row in result["rows"]:
        if row.get("hours"):
            by_kind[group(row["target_kind"])].append(row)
    kinds = {k: {"days": len(by_kind[k]), "scores": selection_replay.summaries(by_kind[k], methods) if by_kind[k] else []}
             for k in KINDS}
    deltas, users = [], []

    def loss(user, method):
        return Decimal(exact_sum(exact_difference(Decimal(x), Decimal(y)).copy_abs()
                                 for pairs in data["daily"].values()
                                 for x, y in zip(pairs[user][method], pairs[user]["actual"], strict=True)))

    for user in data["common"]:
        reference, predicted = loss(user, methods[0]), loss(user, "challenger")
        delta = exact_difference(predicted, reference)
        deltas.append(delta)
        users.append({"user_code": user, "reference_absolute_mwh": str(reference),
                      "challenger_absolute_mwh": str(predicted), "change_mwh": str(delta)})
    return {**result, "benchmark_id": stamp, "model": challenge["model"], "market": data["market"],
            "mode": data["mode"], "reference": methods[0], "by_kind": kinds, "by_user": users,
            **({"baseline_model": baseline["model"], "baseline_id": fingerprint(baseline)} if baseline is not None else {}),
            "users": {"wins": sum(v < 0 for v in deltas), "ties": deltas.count(0), "losses": sum(v > 0 for v in deltas)}}


def _ridge_scores(directory, path, data, stamp, curves):
    for (variant, stage), by_day in curves.items():
        model = direct_load.VERSION
        if stage == "calendar":
            model += "_calendar"
        if variant == "prepared":
            model += "_" + preprocessing.VERSION
        prediction = submission(data, stamp, model, by_day)
        name = f"{variant}_{stage}"
        example = directory / "example.json"
        if name == "raw_direct" and example.is_file() and json.loads(example.read_text(encoding="utf-8")) != prediction:
            raise ValueError("原始逐时岭回归未复现，请核查输入和预报档案")
        result = score(directory, prediction)
        (path / f"{name}.json").write_text(frozen_json(prediction), encoding="utf-8")
        (path / f"{name}_score.json").write_text(frozen_json(result), encoding="utf-8")


def preprocess(directory, output, *, features=False, ridge=False):
    """Reconstruct the original V1 trial, check the full digest, then score its paired variant."""
    data, stamp = load(directory)
    common = set(data["common"])
    output.mkdir(parents=True, exist_ok=True)
    suffix = "-" + direct_load.VERSION if ridge else ""
    destination = output / (directory.name + "-" + preprocessing.VERSION + suffix)
    if destination.exists():
        raise ValueError("已存在该评测，请另选输出目录")
    counts, states = Counter(), Counter()
    curves = defaultdict(lambda: defaultdict(dict))
    with TemporaryDirectory(dir=output) as temp:
        path = Path(temp)
        with gzip.open(path / "inputs.jsonl.gz", "wt", encoding="utf-8", compresslevel=3) as stream:
            def record(row, code, prepared):
                if code not in common:
                    return
                if ridge:
                    for variant, model in prepared["ridge"].items():
                        if "stages" not in model:
                            raise ValueError(f"固定户无法完成岭回归，{model['reason']}")
                        for stage in direct_load.STAGES:
                            curves[variant, stage][row["day"]][code] = model["stages"][stage]
                audit = prepared["audit"]
                counts.update(audit["counts"])
                states[audit["state"]] += 1
                stream.write(frozen_json({"benchmark_id": stamp, "market": data["market"], "unit": "MWh",
                                    "day": row["day"], "cutoff": row["cutoff"], "user_code": code,
                                    "target_kind": row["target_kind"], "last": row["last"],
                                    "input_revision": row["input_revision"], **prepared}) + "\n")

            market = data["market"]
            with read_snapshot(local_connection(), market) as conn:
                replay, predictions = selection_replay.collect(
                    conn, market, data["portfolio"], date.fromisoformat(data["rows"][0]["day"]),
                    len(data["rows"]), data["revision"], mode=data["mode"], freeze=True,
                    processed=True, write_evidence=record, features=features, example=ridge)
        if fingerprint(json.loads(frozen_json(replay))) != stamp:
            raise ValueError("回放与冻结版本不一致，请核对历史档案后重新建立对照")
        if ridge:
            _ridge_scores(directory, path, data, stamp, curves)
        prediction = submission(data, stamp, preprocessing.VERSION, predictions)
        result = score(directory, prediction)
        result["preparation"] = {"counts": dict(counts), "states": dict(states), "features": features}
        (path / "prediction.json").write_text(frozen_json(prediction), encoding="utf-8")
        (path / "score.json").write_text(frozen_json(result), encoding="utf-8")
        path.rename(destination)
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    freeze = commands.add_parser("freeze")
    freeze.add_argument("--market", choices=["guangdong", "hainan"], required=True)
    freeze.add_argument("--portfolio", required=True)
    freeze.add_argument("--end", type=date.fromisoformat, required=True)
    freeze.add_argument("--revision", type=int, required=True)
    freeze.add_argument("--days", type=int, default=7)
    freeze.add_argument("--mode", choices=["manual", "rolling"], required=True)
    freeze.add_argument("--output", type=Path, default=DEFAULT_ROOT)
    freeze.add_argument("--example", action="store_true")
    evaluate = commands.add_parser("score")
    evaluate.add_argument("directory", type=Path)
    evaluate.add_argument("prediction", type=Path)
    evaluate.add_argument("--baseline", type=Path, help="已冻结的自动选日基准 baseline.json.gz")
    prepare = commands.add_parser("preprocess")
    prepare.add_argument("directory", type=Path)
    prepare.add_argument("--output", type=Path, default=DEFAULT_ROOT / "processed")
    prepare.add_argument("--features", action="store_true")
    prepare.add_argument("--ridge", action="store_true", help="在相同户日比较预处理和气温对逐时岭回归的影响")
    args = parser.parse_args()
    if args.command == "freeze":
        with read_snapshot(local_connection(), args.market) as conn:
            data, examples = selection_replay.collect(conn, args.market, args.portfolio, args.end, args.days,
                                                       args.revision, mode=args.mode, freeze=True, example=args.example)
        print(save(data, args.output, examples))
    elif args.command == "preprocess":
        print(preprocess(args.directory, args.output, features=args.features, ridge=args.ridge))
    else:
        baseline = load_frozen(args.baseline) if args.baseline else None
        print(frozen_json(score(args.directory, json.loads(args.prediction.read_text(encoding="utf-8")), baseline=baseline)))


if __name__ == "__main__":
    main()
