"""As-of month boundary review for an already frozen forecast. Never edit its curves."""

from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, localcontext
from statistics import median

from ..markets import LOCAL
from .load_patterns import DAY
from .similar_common_bias import CAP
from .similar_period import WIDTH

VERSION = "month_boundary_review_v1"
STARTS = range(0, 24, WIDTH)


def boundary(day):
    """Name the transition by the month being entered, including December -> January."""
    if day.day <= 2:
        return "start", day.replace(day=1)
    following = day + 2*DAY
    if following.month != day.month:
        return "end", following.replace(day=1)
    return None, None


def _eligible(report, history, side, event):
    cutoff = datetime.fromisoformat(report["cut"])
    through = date.fromisoformat(report["through"])
    gap = date.fromisoformat(report["day"]) - date.fromisoformat(report["end"])
    lead = date.fromisoformat(report["day"]) - cutoff.astimezone(LOCAL).date()
    events = defaultdict(dict)
    for row in history:
        day = date.fromisoformat(row["day"])
        phase, key = boundary(day)
        if day > through or phase != side or key >= event:
            continue
        received = row.get("available")
        if received is None:
            if not report["historical"]:
                continue
        else:
            stamp = datetime.fromisoformat(received)
            if stamp.utcoffset() is None:
                raise ValueError("历史实绩到件时间需要时区")
            if stamp.astimezone(LOCAL).date() < day:
                raise ValueError("实绩到件时间早于交付日")
            if stamp > cutoff:
                continue
        origin = datetime.fromisoformat(row["cut"])
        if (origin.utcoffset() is None or day - origin.astimezone(LOCAL).date() != lead
                or origin.astimezone(LOCAL).time() != cutoff.astimezone(LOCAL).time()):
            raise ValueError("月界历史预测提前量或截止时刻不一致")
        if (any(row[k] != report[k] for k in ("market", "portfolio", "version", "protect_leaders"))
                or day - date.fromisoformat(row["end"]) != gap):
            raise ValueError("月界历史与目标的市场、组合、算法或可见滞后不一致")
        if day in events[key]:
            raise ValueError("同一交付日只能提供一份月界历史")
        blocks = row["blocks"]
        if [b["start"] for b in blocks] != list(STARTS):
            raise ValueError("月界历史需要四个顺序连续的六小时段")
        values = [(Decimal(b["net"]), Decimal(b["actual_abs"])) for b in blocks]
        if any(not x.is_finite() or not y.is_finite() or y < 0 for x, y in values):
            raise ValueError("历史偏差须有限，实绩绝对量须非负")
        events[key][day] = values
    return [events[k] for k in sorted(events)[-3:]]


def assess(report, history):
    """Positive errors indicate overforecast. Keep calendar review separate from direction."""
    day = date.fromisoformat(report["day"])
    side, event = boundary(day)
    risk = {"version": VERSION, "action": "review_only", "side": side, "review": bool(side),
            "event": str(event) if event else None, "history": [], "blocks": []}
    if report["market"] != "guangdong":
        return {**risk, "status": "unsupported_market", "review": False}
    # A calendar month end is only a proxy. The last consumption day can differ
    # by account, and these settlement curves contain no transformer loss field.
    references = report["refs"] if report["status"] == "fused" else {"regional": report["refs"]["regional"]}
    month_ends = {}
    for source, dates in references.items():
        ends = [s for s in dates if (date.fromisoformat(s) + DAY).day == 1]
        if ends:
            month_ends[source] = ends
    risk.update(status="assessed", calendar_month_end=(day + DAY).day == 1,
                month_end_references=month_ends, metering_verified=False)
    if not side:
        return risk
    groups = _eligible(report, history, side, event)
    risk["history"] = [sorted(map(str, g)) for g in groups]
    with localcontext() as ctx:
        ctx.prec = 40
        for i, start in enumerate(STARTS):
            ratios = []
            for group in groups:
                pairs = [v[i] for v in group.values()]
                if all(y > 0 for _, y in pairs):
                    ratios.append(sum(x for x, _ in pairs)/sum(y for _, y in pairs))
            direction = "insufficient"
            if len(ratios) >= 2 and len(ratios) == len(groups):
                direction = "high" if min(ratios) > 0 else "low" if max(ratios) < 0 else "mixed"
            risk["blocks"].append({"start": start, "direction": direction, "n": len(ratios),
                                   "median_bias": str(median(ratios)) if direction in ("high", "low") else None})
    return risk


def trial(predictions, risk):
    """Separate counterfactual. The incremental cap is relative to the frozen positive load."""
    rates = [Decimal(0)] * len(STARTS)
    with localcontext() as ctx:
        ctx.prec = 90
        for block in risk["blocks"]:
            if block["median_bias"] is not None:
                half = -Decimal(block["median_bias"])/2
                rates[block["start"]//WIDTH] = max(-CAP, min(CAP, half))
        curves = {}
        for user, row in predictions.items():
            curves[user] = [
                format(x + x*rates[h//WIDTH], "f") if x > 0 and rates[h//WIDTH] else row[h]
                for h, x in enumerate(map(Decimal, row))
            ]
    return {"action": "diagnostic_only", "rates": list(map(str, rates)), "predictions": curves}
