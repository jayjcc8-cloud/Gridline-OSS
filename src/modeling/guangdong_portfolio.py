"""Immutable ordinary-day Guangdong portfolio trials, independent of the trading and allocation books."""

from datetime import date, datetime
from decimal import Decimal
from math import isfinite

from ..amounts import exact_sum
from ..forecast import schedule
from ..markets import LOCAL
from ..markets.day_types import known_day_type
from ..versions import fingerprint
from .forward_archive import Scope, check_time, forecast_totals
from . import forward_scores as scores
from . import guangdong_portfolio_review as review
from .forward_reports import published
from .guangdong_outlook import LAGS, MARKET, MIN_COHORT, PORTFOLIO
from .load_patterns import DAY
from .persistence_forward import load, save
from .settlement_clock import received_source

FOLDER = "guangdong-portfolio"
METHODS = ("joint", "stable", "hour", "hour_blend")
SCOPE = Scope(MARKET, PORTFOLIO)
# The only imported observation. Both December 30 receipts and all 62,400
# values were verified separately before pinning this compact representation.
ISSUED = None  # No private revision is authorized by this distribution.


def path_for(root, day, fixed=True):
    slot = "fixed" if fixed else "observation"
    return root / FOLDER / "pairs" / f"{date.fromisoformat(str(day))}-{slot}.json.gz"


def calendar_block(day, cutoff):
    if (day + DAY).day == 1:
        return "month_end"
    if known_day_type(day, cutoff) not in ("一", "工", "六", "日"):
        return "calendar"
    return None


def readiness(outlook):
    """Explain eligibility from the existing preview. No new forecast or future labels."""
    cutoff = _local(outlook["as_of"])
    return [
        {
            **{k: item.get(k) for k in ("day", "members", "covered", "status", "reason", "ranking_excluded")},
            "below_minimum": item.get("members", MIN_COHORT) < MIN_COHORT,
        }
        for item in outlook["days"]
        if not calendar_block(date.fromisoformat(item["day"]), cutoff)
    ]


def _local(stamp):
    value = datetime.fromisoformat(stamp)
    if value.utcoffset() is None:
        raise ValueError("组合复核时刻需要明确时区")
    return value.astimezone(LOCAL)


def _expand(record, now):
    """Store the joint curve once. Replay the issued binary64 multiplier only on adjustable users."""
    origin = record["origin"]
    day = date.fromisoformat(origin["day"])
    cutoff = _local(origin["cutoff"])
    through = date.fromisoformat(record["load_through"])
    fixed = record["fixed_cutoff"]
    methods = METHODS if fixed else ("joint", "primary", *METHODS[1:])
    evidence = origin["evidence"]
    recipe = record["recipe"]
    stamps = recipe["generated"]
    if (
        (record["market"], record["portfolio"], record["kind"]) != (MARKET, PORTFOLIO, "portfolio_study")
        or record["source"]["meter_scope"] != "settlement_user"
        or record["baseline"] != "hour"
        or record["missing"]
        or not record["roster_rule"]
        or not isinstance(fixed, bool)
        or set(record["methods"]) != set(methods)
        or not all(record["methods"].values())
        or set(stamps) != set(methods)
        or set(recipe["factors"]) != set(methods)
        or recipe["factors"]["joint"] != 1
        or origin["content"] != fingerprint([recipe, record["methods"], record["roster_rule"]])
        or not origin["snapshot_id"]
        or not origin["input_revision"]
        or not all(
            evidence.get(k) for k in ("workbench", "inputs", "roster", "weather", "training", "pair_sources")
        )
    ):
        raise ValueError("组合研究留样的业务盘、来源、方法或版本不符")
    if (
        now.utcoffset() is None
        or day != cutoff.date() + DAY
        or (day - through).days not in LAGS
        or calendar_block(day, cutoff)
        or _local(record["source"]["available_at"]) > cutoff
        or _local(evidence["weather_at"]) > cutoff
        or _local(evidence["roster_at"]) > cutoff
        or date.fromisoformat(evidence["train_through"]) > through
        or not 4 <= evidence["weather_pairs"] <= 21
        or not through - 20 * DAY <= date.fromisoformat(evidence["last_pair"]) <= through
        or not MIN_COHORT <= evidence["eligible"] <= record["members"]
        or not all(cutoff <= _local(t) <= _local(record["frozen_at"]) for t in stamps.values())
        or max(map(_local, stamps.values())) != _local(record["frozen_at"])
    ):
        raise ValueError("组合留样的资料时点、日型或可用样本不符")
    check_time(origin, record["frozen_at"], now)
    if fixed:
        if (
            cutoff != schedule.cutoff_at({"cutoff": schedule.DEFAULT_CUTOFF}, day - DAY)
            or len(set(stamps.values())) != 1
        ):
            raise ValueError("组合固定留样必须同批生成并使用前日约定的资料截止")
    elif (
        fingerprint(record) != ISSUED
        or not evidence.get("originals")
        or not (
            stamps["joint"] == stamps["primary"]
            and stamps["stable"] == stamps["hour"] == stamps["hour_blend"]
            and _local(stamps["joint"]) < _local(stamps["hour"])
        )
    ):
        raise ValueError("交付前观察缺少两份原件或生成时间")
    joint = recipe["joint"]
    protected = set(recipe["protected"])
    if len(protected) != len(recipe["protected"]) or not protected < joint.keys():
        raise ValueError("组合保护户与可调名单不符")
    active = joint.keys() - protected
    if any(float(v) < 0 for u in active for v in joint[u]):
        raise ValueError("负预测户必须保护")
    curves = {}
    for name in methods:
        factor = recipe["factors"][name]
        if not isfinite(factor) or factor <= 0:
            raise ValueError("组合倍率无效")
        curves[name] = {
            u: row if u in protected or factor == 1 else [str(float(v) * factor) for v in row]
            for u, row in joint.items()
        }
    batch = dict(record, curves=curves)
    users, _, totals = forecast_totals(batch)
    base = Decimal(recipe["adjustable_mwh"])
    if (
        not base.is_finite()
        or base <= 0
        or any(
            abs(Decimal(exact_sum(v for u in active for v in arm[u])) / base - 1) > Decimal("0.060000001")
            for arm in curves.values()
        )
    ):
        raise ValueError("组合可调部分超过原可调日量的上下 6%")
    return batch, users, totals


def retain(
    root,
    *,
    day,
    cutoff,
    through,
    source,
    roster_rule,
    methods,
    evidence,
    joint,
    protected,
    factors,
    adjustable_mwh,
    now,
    observation=None,
):
    """Freeze at the actual run clock. Only pre-existing, independently verified originals have two stamps."""
    fixed = observation is None
    if now.utcoffset() is None:
        raise ValueError("组合留样须有明确时区")
    if fixed and day <= now.astimezone(LOCAL).date():
        raise ValueError("交付已开始，不能补冻组合预测")
    stamps = {k: now.isoformat() for k in methods} if fixed else observation
    recipe = {
        "joint": joint,
        "protected": sorted(protected),
        "factors": factors,
        "adjustable_mwh": str(adjustable_mwh),
        "generated": stamps,
    }
    origin = {
        "day": str(day),
        "cutoff": cutoff.isoformat(),
        "input_revision": source["revision"],
        "snapshot_id": source["snapshot_id"],
        "evidence": evidence,
        "content": fingerprint([recipe, methods, roster_rule]),
    }
    record = {
        "market": MARKET,
        "portfolio": PORTFOLIO,
        "kind": "portfolio_study",
        "baseline": "hour",
        "origin": origin,
        "frozen_at": max(stamps.values(), key=_local),
        "load_through": str(through),
        "fixed_cutoff": fixed,
        "members": len(joint),
        "missing": {},
        "recipe": recipe,
        "methods": methods,
        "roster_rule": roster_rule,
        "source": {k: source[k] for k in ("available_at", "meter_scope")},
    }
    _expand(record, now)
    path = path_for(root, day, fixed)
    try:
        save(path, record)
    except FileExistsError:
        if load(path) != record:
            raise ValueError("已有不同组合留样，不能覆盖") from None
        return False
    return True


def last_verified(root):
    """Keep the last good identifiers even if an interrupted review publishes a failure."""
    report = published(root, SCOPE) or {}
    prior = report.get("assessment", {}).get("portfolio_study", {})
    fields = ("day", "fixed", "forecast_id", "batch_id", "revisions")
    return [
        {k: row[k] for k in fields if k in row} for row in prior.get("last_verified", prior.get("pairs", []))
    ]


def _row(root, conn, path, now, latest, prior):
    record = load(path)
    stamp = fingerprint(record)
    if prior.get("forecast_id", stamp) != stamp:
        raise ValueError("组合预测指纹变化，请核对原件")
    if prior.get("batch_id") and len(SCOPE.scores(root / FOLDER, prior["batch_id"])) < prior["revisions"]:
        raise ValueError("组合评分档案已缺失，请恢复原评分")
    batch, users, totals = _expand(record, now)
    origin = record["origin"]
    day = date.fromisoformat(origin["day"])
    if path != path_for(root, day, record["fixed_cutoff"]):
        raise ValueError("组合留样与日期、时点不符")
    settled = scores._settle(root / FOLDER, conn, batch, users, now, latest)
    if prior.get("revisions", 0) > settled.get("revisions", 0):
        raise ValueError("组合实绩修订回退，请核对原件")
    evidence = origin["evidence"]
    row = {
        "day": str(day),
        "cutoff": origin["cutoff"],
        "generated": record["recipe"]["generated"],
        "training": evidence["training"],
        "train_through": evidence["train_through"],
        "forecast_id": stamp,
        "fixed": record["fixed_cutoff"],
        "through": record["load_through"],
        "input_revision": origin["input_revision"],
        "lag_days": (day - date.fromisoformat(record["load_through"])).days,
        "methods": record["methods"],
        "cohort": fingerprint(sorted(users)),
        "roster_rule": record["roster_rule"],
        "roster": len(users),
        "protected": len(record["recipe"]["protected"]),
        "eligible": evidence["eligible"],
        "weather_pairs": evidence["weather_pairs"],
        "last_pair": evidence["last_pair"],
        "total_mwh": totals,
        "status": "before_delivery_end" if day >= now.date() else "waiting_for_actuals",
        "covered": 0,
        "scores": {},
    }
    if settled:
        row.update(settled)
        if settled["revisions"] > 1:
            batch_id = settled["batch_id"]
            first = SCOPE.read_score(SCOPE.scores(root / FOLDER, batch_id)[0], batch_id)
            row["first_receipt"] = review.receipt(first)
    return row


def assess(root, conn, now):
    now = _local(now.isoformat())
    paths = sorted((root / FOLDER / "pairs").glob("*.json.gz"), reverse=True)
    expected = {path_for(root, p["day"], p["fixed"]): p for p in last_verified(root)}
    if expected.keys() - set(paths) or (not paths and (root / FOLDER / "pairs").is_dir()):
        raise ValueError("上次复核的组合留样已缺失，须先恢复原件")
    if not paths:
        return {"status": "no_pairs", "pairs": [], "windows": []}
    latest = received_source(MARKET, conn, now, forecast_scores=True)
    rows = [_row(root, conn, path, now, latest, expected.get(path, {})) for path in paths]
    windows = review.windows(rows)
    status = "observations_scored" if any(r["scores"] for r in rows) else "awaiting_fixed_scores"
    return {
        "status": "evaluated" if windows else status,
        "pairs": [review.summary(r) for r in rows],
        "windows": windows,
    }
