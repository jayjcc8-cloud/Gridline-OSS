"""Freeze or verify one prospective reference pool against a frozen V3 baseline."""

import argparse
from datetime import datetime
from pathlib import Path

from ..hainan_readiness import require_synced
from ..local_db import local_connection
from ..markets import LOCAL, read_snapshot
from ..versions import fingerprint, frozen_json
from . import persistence_forward, similar_convergence, similar_pairs, similar_replay
from .thermal_inputs import source_at


def check(conn, pack, output, *, capture=False):
    market, origin = pack["market"], pack["origin"]
    now = datetime.now(LOCAL)
    day, generated = similar_replay.prospective_baseline(pack, now, "factor_trial", "pool_trial")
    method = similar_convergence.PRIMARY
    identity = {
        "baseline_id": fingerprint(pack),
        "version": similar_convergence.VERSION,
        "method": method,
        "market": market,
        "portfolio": pack["portfolio"],
        "origin": origin,
    }
    path = output / "packs" / (fingerprint(identity) + ".json.gz")
    if capture and market == "hainan" and day > now.date() and not path.exists():
        require_synced(local_connection(), cutoff=datetime.fromisoformat(origin["cutoff"]), through=day)
    source = source_at(conn, market, day, origin)
    trial = similar_replay.reproduce(conn, pack, _pool_methods=(method,))["pool_trial"]
    base = pack["results"]["similar"]
    users = base["predictions"].keys()
    if (
        trial["status"] != "trial"
        or trial["version"] != identity["version"]
        or set(trial["predictions"]) != {method}
        or trial["predictions"][method].keys() != users
        or not users
        or users & base["missing"].keys()
        or len(users) + len(base["missing"]) != pack["members"]
    ):
        raise ValueError("多日加权不可用或与原预测名单不符")
    item = similar_replay.freeze_trial(
        path, {**trial, **identity}, generated, day, datetime.now(LOCAL), capture=capture
    )
    report = {
        **identity,
        "day": str(day),
        "pair": fingerprint(item),
        "frozen_at": item["frozen_at"],
        "users": len(users),
        "excluded": len(base["missing"]),
        "status": "pending",
    }
    curves = {"v3": base["predictions"], method: item["predictions"][method]}
    report = similar_pairs.score_frozen(
        conn, market, day, datetime.now(LOCAL), source["meter_scope"], curves, report, methods=("v3", method)
    )
    similar_pairs.save_score(report, output / "settled")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", type=Path, nargs="+")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--capture", action="store_true", help="仅在交付前首次冻结派生试验，已有原件只核对")
    args = parser.parse_args()
    for path in args.paths:
        pack = persistence_forward.load(path)
        with read_snapshot(local_connection(), pack["market"]) as conn:
            result = check(conn, pack, args.output, capture=args.capture)
        print(frozen_json({k: v for k, v in result.items() if k not in ("models", "issues")}), flush=True)
