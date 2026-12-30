"""Freeze portfolio date choices before accessing the historical comparison labels."""

import argparse
import json
from datetime import date, datetime
from pathlib import Path

from ..hainan_readiness import require_synced
from ..local_db import local_connection
from ..markets import LOCAL, read_snapshot
from ..versions import frozen_json
from . import persistence_forward, similar_days
from . import reference_benchmark as bench
from .load_patterns import DAY


def freeze(path, market, portfolio, day, cutoff, *, prospective):
    if not isinstance(prospective, bool):
        raise ValueError("选日留样的前瞻标识须为布尔值")
    if path.exists():
        old = persistence_forward.load(path)
        generated = datetime.fromisoformat(old["generated_at"])
        if (old["version"] not in similar_days.BASE_VERSIONS or old["market"] != market or old["portfolio"] != portfolio
                or old["prospective"] is not prospective or old["origin"]["day"] != str(day)
                or datetime.fromisoformat(old["origin"]["cutoff"]) != cutoff
                or not cutoff <= generated <= datetime.now(LOCAL)
                or prospective and generated.astimezone(LOCAL).date() >= day):
            raise ValueError("不同选日留样不能覆盖")
        return old
    dsn = local_connection()
    if market == "hainan" and day >= datetime.now(LOCAL).date():
        require_synced(dsn, cutoff=cutoff, through=day)
    with read_snapshot(dsn, market) as conn:
        item = similar_days.build(conn, market, portfolio, day, cutoff)
    now = datetime.now(LOCAL)
    if prospective and day <= now.date():
        raise ValueError("已开始交付，不能补建前瞻留样")
    item.update(prospective=prospective, generated_at=now.isoformat())
    persistence_forward.save(path, item)
    return persistence_forward.load(path)


def prospective_baseline(pack, now, *excluded_trials):
    """Only derive a trial from an original, pre-delivery automatic selection."""
    origin = pack["origin"]
    day = date.fromisoformat(origin["day"])
    generated = datetime.fromisoformat(pack["generated_at"])
    if (pack["version"] != similar_days.VERSION or pack["prospective"] is not True
            or any(key in pack for key in excluded_trials)
            or not datetime.fromisoformat(origin["cutoff"]) <= generated <= now
            or generated.astimezone(LOCAL).date() >= day):
        raise ValueError(f"请提供交付日前冻结的{similar_days.DISPLAY_NAME}档案")
    return day, generated


def freeze_trial(path, expected, earliest, day, now, *, capture):
    """Allow creation only before delivery. Verify even previously saved derived curves."""
    if capture and not path.exists():
        if now.date() >= day:
            raise ValueError("交付后不能补建派生试验")
        if now < earliest:
            raise ValueError("派生试验不能早于原件生成")
        persistence_forward.save(path, dict(expected, frozen_at=now.isoformat()))
    item = persistence_forward.load(path)
    frozen = datetime.fromisoformat(item["frozen_at"])
    if (not earliest <= frozen <= now or frozen.astimezone(LOCAL).date() >= day
            or not matches_saved(item, dict(expected, frozen_at=item["frozen_at"]))):
        raise ValueError("派生试验与原始输入、逐户曲线或冻结时点不符")
    return item


def _same_json(saved, rebuilt):
    # Python equality conflates true, 1 and 1.0. Keep the archived JSON types and list order.
    def encode(value):
        return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))

    try:
        return encode(saved) == encode(rebuilt)
    except (TypeError, ValueError):
        return False


def matches_saved(saved, expected):
    """Compare exactly as persisted, including date and Decimal conversions on the builder side."""
    return _same_json(saved, json.loads(frozen_json(expected)))


def _matches_archive(fresh, original, day):
    rebuilt = json.loads(frozen_json(fresh))
    if _same_json(original, rebuilt):
        return True
    if original.get("version") not in (
        "portfolio_similar_days_v1", "portfolio_similar_days_v2", "portfolio_similar_days_v3",
    ):
        return False

    # The old reader emitted one whole date at a time across all cities.
    # Try its other global order only on the private JSON copy.
    target = str(day)
    ordered = [str(day-DAY), target]
    reversed_any = False
    for rows in rebuilt.get("forecasts", {}).values():
        dates = [row["date"] for row in rows]
        if dates == [target]:
            continue
        if dates != ordered:
            return False
        rows.reverse()
        reversed_any = True
    return reversed_any and _same_json(original, rebuilt)


def reproduce(conn, pack, **options):
    """Reproduce every archived field before using derived features from another run."""
    origin = pack["origin"]
    if "version" in pack:
        options["_version"] = pack["version"]
    day = date.fromisoformat(origin["day"])
    fresh = similar_days.build(conn, pack["market"], pack["portfolio"], day,
                               datetime.fromisoformat(origin["cutoff"]), **options)
    derived = ("load_comparisons", "personalized", "marginal", "stability", "robust", "weekly_bands",
               "peer_trial", "runner_trial", "temperature_trial", "repeat_trial", "profile_trial", "factor_trial", "pool_trial")
    added = {k: fresh.pop(k) for k in derived if k in fresh and k not in pack}
    original = {k: v for k, v in pack.items() if k not in ("prospective", "generated_at")}
    if not isinstance(pack.get("prospective", False), bool) or not _matches_archive(fresh, original, day):
        raise ValueError("旧留样的输入、候选排行或预测未能原样复现，不能补算")
    return {**pack, **added}


def with_comparisons(conn, pack):
    return pack if "load_comparisons" in pack else reproduce(conn, pack)


def replay(path, portfolio, output):
    # Ranking sees only the source clock and full delivery roster, never the fixed scoring cohort.
    request = json.loads((path/"request.json").read_text(encoding="utf-8"))
    market = request["market"]
    root = output/path.name
    days = {}
    versions = set()
    for origin in request["origins"]:
        day, cutoff = date.fromisoformat(origin["day"]), datetime.fromisoformat(origin["cutoff"])
        pack = freeze(root/f"{day}.json.gz", market, portfolio, day, cutoff, prospective=False)
        if pack["origin"] != origin:
            raise ValueError(f"{day} 名单、结算或气温档案版本不符")
        versions.add(pack["version"])
        if len(versions) != 1:
            raise ValueError("不能混合不同版本的选日档案，请使用独立回放目录")
        days[str(day)] = pack["results"]
        print(market, day, days[str(day)]["similar"]["reference_dates"], flush=True)
    version, = versions
    for method in similar_days.METHODS:
        rows = [{**r, "hours": days[r["day"]][method]["predictions"].get(r["user_code"])} for r in request["rows"]]
        submission = {**request, "model": version+"_"+method, "rows": rows}
        report = bench.score(path, submission)
        (root/f"{method}.json").write_text(frozen_json(report), encoding="utf-8")
        if method == "similar":
            # Only frozen predictions and references. No actuals, manual picks or evaluation results.
            for row in rows:
                result = days[row["day"]][method]
                row["shared_dates"] = result["reference_dates"]
                row["fallback_dates"] = result["sample_fallbacks"].get(row["user_code"], [])
            dest = root/"baseline.json.gz"
            if not dest.exists():
                persistence_forward.save(dest, submission)
            elif persistence_forward.load(dest) != submission:
                raise ValueError("原选日基准与当前留样不符")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("portfolio")
    parser.add_argument("--output", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--benchmarks", type=Path, nargs="+")
    mode.add_argument("--days", type=date.fromisoformat, nargs="+")
    parser.add_argument("--market")
    parser.add_argument("--cutoff", type=datetime.fromisoformat)
    args = parser.parse_args()
    if args.benchmarks:
        for path in args.benchmarks:
            replay(path, args.portfolio, args.output)
    else:
        if not args.market or not args.cutoff:
            parser.error("前瞻需要市场和资料截止时间")
        for day in args.days:
            pack = freeze(args.output/f"{args.market}-{day}.json.gz", args.market, args.portfolio, day,
                          args.cutoff, prospective=True)
            with read_snapshot(local_connection(), args.market) as conn:
                result = similar_days.recommendation(with_comparisons(conn, pack))
            decision = result["decision"]
            print(args.market, day, result["reference_dates"], result["covered"], "/", result["members"],
                  decision["status"], decision["rationale"], *[r["message"] for r in decision["reasons"]], flush=True)
