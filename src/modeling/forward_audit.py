"""Reconstruct an evidence index from frozen artifacts, without importing training code."""

from ..versions import fingerprint, load_frozen
from .forward_archive import Scope
from .forward_reports import reports


def _key(record):
    origin = record["origin"]
    return record["kind"], origin["day"], origin["cutoff"], record["frozen_at"]


def _inputs(root, path, batch):
    learned = path.with_name("ml.json.gz")
    source = batch["source"]
    result = {
        "path": path.relative_to(root).as_posix(),
        "origin": batch["origin"],
        "settlement": {k: source.get(k) for k in ("snapshot_id", "revision", "semantics_id", "available_at",
                                                   "availability_basis", "meter_scope")},
        "weather_versions": sorted({row["source_version"] for rows in batch.get("forecasts", {}).values()
                                    for row in rows if row.get("source_version")}),
        "reference_dates": batch.get("reference_dates", []),
        "methods": batch.get("methods", {}),
    }
    if learned.exists():
        ml = load_frozen(learned)
        if ml["baseline"] != fingerprint(batch) or ml["origin"] != batch["origin"]:
            raise ValueError("定版模型留样与原预测不匹配")
        result["model"] = {k: ml.get(k) for k in ("version", "weights_version", "checksum", "frozen_at")}
    return result


def _batches(root, scope):
    for folder in scope.folders(root, "batches"):
        for path in sorted(folder.glob("*/*/forecast.json.gz")):
            batch = load_frozen(path)
            if (batch["market"], batch["portfolio"]) != (scope.market, scope.portfolio):
                raise ValueError("前瞻留样归属不符")
            yield _key(batch), _inputs(root, path, batch)
    # Earlier paired trials predate the partitioned daily archive.
    prior = root.parent / "similar-convergence"
    originals = {fingerprint(load_frozen(p)) for p in (prior / "forward").glob(f"{scope.market}-*.json.gz")}
    for path in (prior / "packs").glob("*.json.gz"):
        pair = load_frozen(path)
        if (pair["market"], pair["portfolio"]) == (scope.market, scope.portfolio) and pair["baseline_id"] in originals:
            yield _key(dict(pair, kind="prior")), {"origin": pair["origin"], "baseline_id": pair["baseline_id"]}


def audit(root, markets):
    """Published rows must resolve to actual batches, model weights and retained score revisions."""
    index = []
    for market in markets:
        valid, errors = reports(root, market)
        if errors:
            raise ValueError(f"{market} 前瞻汇总不可读") from errors[0]
        for report in valid:
            scope = Scope(market, report["portfolio"])
            batches = dict(_batches(root, scope))
            for row in report["rows"]:
                key = row["kind"], row["day"], row["cutoff"], row["frozen_at"]
                inputs = batches.get(key)
                if not inputs or (row.get("ml_frozen_at") and
                                  inputs.get("model", {}).get("frozen_at") != row["ml_frozen_at"]):
                    raise ValueError(f"{market} {row['day']} 前瞻留样缺失或冻结时间不符")
                if row.get("revisions"):
                    batch_id = row["batch_id"]
                    scores = scope.scores(root, batch_id)
                    if len(scores) < row["revisions"]:
                        raise ValueError(f"{market} {row['day']} 前瞻评分修订缺失")
                    for path in scores:
                        scope.read_score(path, batch_id)
                index.append(dict(market=market, portfolio=scope.portfolio, kind=row["kind"],
                                  frozen_at=row["frozen_at"], **inputs))
    return sorted(index, key=lambda r: (r["market"], r["portfolio"], r["frozen_at"], r["kind"]))
