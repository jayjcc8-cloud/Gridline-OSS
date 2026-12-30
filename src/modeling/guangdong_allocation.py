"""Independent, locally supplied Guangdong allocation pairs. No fetch or prediction on review."""

from datetime import date, datetime
from decimal import Decimal

from ..amounts import exact_difference
from ..forecast import schedule
from ..markets import LOCAL
from ..versions import fingerprint
from .forward_archive import check_time, forecast_totals
from . import forward_scores as scores
from . import guangdong_review as review
from .guangdong_outlook import MARKET, PORTFOLIO
from .load_patterns import DAY
from .persistence_forward import load, save
from .settlement_clock import received_source

# Original trial matrices contain binary floating-point forecasts in MWh.
MAX_DRIFT = Decimal("0.000000001")


def _path(root, day, fixed):
    day = date.fromisoformat(str(day))
    slot = "fixed" if fixed else "research"
    return root / "guangdong-allocation" / "pairs" / f"{day}-{slot}.json.gz"


def _check(batch, now):
    if (
        batch["market"],
        batch["portfolio"],
        batch["kind"],
        batch["baseline"],
        batch["source"]["meter_scope"],
    ) != (MARKET, PORTFOLIO, "allocation", "workbench", "settlement_user"):
        raise ValueError("逐户留样的市场、业务盘或计量口径不符")
    origin, curves = batch["origin"], batch["curves"]
    if (
        not isinstance(batch["fixed_cutoff"], bool)
        or not origin["evidence"]
        or not batch["roster_rule"]
        or set(curves) != set(review.ALLOCATION)
        or set(batch["methods"]) != set(curves)
        or not all(batch["methods"].values())
        or batch["missing"]
        or origin["content"] != fingerprint([curves, batch["protected"], batch["methods"]])
    ):
        raise ValueError("逐户留样必须保留同一完整预测名单和原始版本")
    day = date.fromisoformat(origin["day"])
    cutoff = datetime.fromisoformat(origin["cutoff"])
    if (
        now.utcoffset() is None
        or cutoff.utcoffset() is None
        or datetime.fromisoformat(batch["source"]["available_at"]).utcoffset() is None
        or datetime.fromisoformat(batch["frozen_at"]).utcoffset() is None
        or date.fromisoformat(batch["load_through"]) >= cutoff.astimezone(LOCAL).date()
    ):
        raise ValueError("逐户留样的资料时点无效")
    check_time(origin, batch["frozen_at"], now)
    if batch["fixed_cutoff"] and cutoff != schedule.cutoff_at({"cutoff": schedule.DEFAULT_CUTOFF}, day - DAY):
        raise ValueError("逐户固定留样须使用前日约定的资料截止")
    users, hourly, totals = forecast_totals(batch)
    base, trial = (curves[k] for k in review.ALLOCATION)
    protected = set(batch["protected"])
    if len(protected) != len(batch["protected"]) or not protected <= users:
        raise ValueError("逐户留样包含名单之外的保护户")
    for u in users:
        before, after = ([Decimal(str(value)) for value in row] for row in (base[u], trial[u]))
        if u in protected or min(before) < 0:
            if before != after:
                raise ValueError("保护户的预测不得改变")
        elif min(after) < 0:
            raise ValueError("逐户分配不能产生负预测")
    drift = max(
        exact_difference(Decimal(x), Decimal(y)).copy_abs()
        for x, y in zip(hourly["workbench"], hourly["allocation"], strict=True)
    )
    if drift > MAX_DRIFT:
        raise ValueError("逐户分配改变了组合逐时总量")
    return users, totals["workbench"], drift


def retain(
    root,
    *,
    day,
    cutoff,
    frozen_at,
    revision,
    available_at,
    through,
    methods,
    roster_rule,
    workbench,
    allocation,
    protected,
    evidence,
    fixed,
    now,
):
    """Bind independent evidence to a single immutable slot, never to the rolling ML archive."""
    curves = {"workbench": workbench, "allocation": allocation}
    protected = sorted(protected)
    origin = {
        "day": date.fromisoformat(str(day)).isoformat(),
        "cutoff": cutoff.isoformat(),
        "input_revision": revision,
        "evidence": evidence,
        "content": fingerprint([curves, protected, methods]),
    }
    batch = {
        "market": MARKET,
        "portfolio": PORTFOLIO,
        "origin": origin,
        "kind": "allocation",
        "baseline": "workbench",
        "source": {"available_at": available_at, "meter_scope": "settlement_user"},
        "roster_rule": roster_rule,
        "methods": methods,
        "members": len(workbench),
        "missing": {},
        "protected": protected,
        "curves": curves,
        "fixed_cutoff": fixed,
        "frozen_at": frozen_at.isoformat(),
        "load_through": str(through),
    }
    _check(batch, now)
    path = _path(root, day, fixed)
    if fixed and now.astimezone(LOCAL).date() >= date.fromisoformat(origin["day"]) and not path.exists():
        raise ValueError("交付日已开始，不能补冻逐户预测")
    try:
        save(path, batch)
    except FileExistsError:
        old = load(path)
        if old != batch:
            raise ValueError("已有不同的逐户留样，保留原件，不能覆盖") from None
        return False
    return True


def _row(root, conn, path, now, latest):
    batch = load(path)
    users, total, drift = _check(batch, now)
    origin = batch["origin"]
    day = date.fromisoformat(origin["day"])
    cutoff = datetime.fromisoformat(origin["cutoff"]).astimezone(LOCAL)
    if path != _path(root, day, batch["fixed_cutoff"]):
        raise ValueError("逐户留样的路径与日期、时点不符")
    # Reuse the revision-aware score writer in a separate root. A future
    # correction can add a score, never change the forecasts or old scores.
    settled = scores._settle(root / "guangdong-allocation", conn, batch, users, now, latest)
    row = {
        "day": str(day),
        "kind": batch["kind"],
        "lead": (day - cutoff.date()).days,
        "cutoff": origin["cutoff"],
        "frozen_at": batch["frozen_at"],
        "input_revision": origin["input_revision"],
        "through": batch["load_through"],
        "fixed_cutoff": cutoff.time().isoformat() if batch["fixed_cutoff"] else None,
        "roster_rule": batch["roster_rule"],
        "methods": batch["methods"],
        "cohort": fingerprint(sorted(users)),
        "roster": len(users),
        "protected": len(batch["protected"]),
        "total_mwh": total,
        "hourly_conserved": True,
        "max_hourly_drift_mwh": str(drift),
        "status": "before_delivery_end" if day >= now.date() else "waiting_for_actuals",
        "covered": 0,
        "scores": {},
    }
    row.update(settled)
    return row


def _summary(row):
    fields = (
        "day",
        "lead",
        "cutoff",
        "frozen_at",
        "input_revision",
        "through",
        "fixed_cutoff",
        "methods",
        "roster",
        "protected",
        "total_mwh",
        "hourly_conserved",
        "max_hourly_drift_mwh",
        "status",
        "revision",
        "revisions",
        "covered",
        "issues",
    )
    result = {key: row[key] for key in fields if key in row}
    if row["scores"]:
        result["user_wape_pct"] = {
            k: review._rate(Decimal(s["gross"]), Decimal(s["user_energy"])) for k, s in row["scores"].items()
        }
        base, trial = (Decimal(row["scores"][k]["gross"]) for k in review.ALLOCATION)
        result["user_savings_mwh"] = str(exact_difference(base, trial))
        if "partial_bounds" in row:
            result["full_book_gross_delta_mwh"] = row["partial_bounds"]["gross_mwh"]
    return result


def assess(root, conn, now):
    if now.utcoffset() is None:
        raise ValueError("广东复核时刻需要明确时区")
    now = now.astimezone(LOCAL)
    paths = sorted((root / "guangdong-allocation/pairs").glob("*.json.gz"))
    if not paths:
        return {"status": "no_pairs", "pairs": [], "windows": []}
    latest = received_source(MARKET, conn, now, forecast_scores=True)
    rows = [_row(root, conn, path, now, latest) for path in paths]
    windows = review.compare(rows, layer="allocation")
    return {
        "status": "evaluated" if windows else "awaiting_fixed_scores",
        "pairs": [_summary(r) for r in rows],
        "windows": windows,
    }
