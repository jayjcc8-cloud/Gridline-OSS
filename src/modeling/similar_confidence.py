"""Pre-delivery screening for keep_alert. No outcomes or scoring cohort enter this module."""

from decimal import Decimal, localcontext
from math import fsum, isfinite
from statistics import median

from . import similar_decision as decision
from .similar_period import WIDTH

VERSION = "reference_confidence_v1"
MIN_PEERS = 3
MAX_PEERS = 5
TEMP_LIMIT = 2
STARTS = range(0, 24, WIDTH)


def _total(curves, users):
    if not users or curves.keys() != users:
        raise ValueError("可信度检查要求各方案使用相同的完整预测名单")
    return [sum(map(Decimal, col)) for col in zip(*curves.values(), strict=True)]


def _screen(target, comparisons, peers, span, excursion, gaps):
    scale = sum(map(abs, target[span]))
    missing = gaps.copy()
    if not scale:
        missing.append("zero_load")

    def difference(curve):
        return sum(abs(a-b) for a, b in zip(target[span], curve[span], strict=True))/scale

    peer_gap = median(map(difference, peers)) if scale and len(peers) >= MIN_PEERS else None
    model_gap = max(map(difference, comparisons)) if scale else None
    values = {"peer_gap": peer_gap, "model_gap": model_gap, "outside_c": excursion}
    limits = {"peer_gap": decision.MAX_DIVERGENCE, "model_gap": decision.MAX_DIVERGENCE, "outside_c": TEMP_LIMIT}
    priority = [k for k, v in values.items() if v is not None and v >= limits[k]]
    watch = [k for k, v in values.items() if v is not None and limits[k]/2 <= v < limits[k]]
    level = "insufficient" if missing else "priority" if priority else "watch" if watch else "ordinary"
    return {"level": level, "review": bool(priority or missing), "missing": missing,
            "priority": priority, "watch": watch, "outside_c": excursion,
            "peer_gap": str(peer_gap) if peer_gap is not None else None,
            "model_gap": str(model_gap) if model_gap is not None else None}


def assess(day, end, audit, observed, options, base, trial):
    report = {"version": VERSION, "method": "keep_alert", "action": "diagnostic_only", "load_through": str(end)}
    if end >= day:
        raise ValueError("可信度检查的负荷截止日须早于交付日")
    if trial["status"] != "trial":
        return {**report, "status": "unavailable", "day": {"level": "insufficient", "review": True,
                                                          "missing": ["profile_unavailable"]}, "blocks": []}
    info = trial["downside"]
    dates = [v["day"] for v in decision.ordered(audit["candidates"])]
    excluded = set(base["reference_dates"])
    if info["cold"]:
        excluded.update(info["low_dates"])
    if not dates or len(set(dates)) != len(dates) or max(excluded.union(dates)) > end:
        raise ValueError("可信度检查需要可评分且不晚于负荷截止日的不同日期")
    selected = [d for d in dates if d not in excluded and (d,) in options][:MAX_PEERS]
    gaps = []
    if len(selected) < MIN_PEERS:
        gaps.append("few_peers")
    if (day-end).days > decision.MAX_GAP_DAYS:
        gaps.append("long_gap")
    if [b["start"] for b in info["blocks"]] != list(STARTS):
        raise ValueError("可信度检查需要连续四段气温")
    with localcontext() as ctx:
        ctx.prec = 90
        users = base["predictions"].keys()
        target, prior = [_total(trial["variants"][k]["predictions"], users) for k in ("keep_alert", "period_alert")]
        comparisons = [_total(base["predictions"], users), prior]
        peers = [options[d,] for d in selected]
        if any(len(row) != 24 or not all(v.is_finite() for v in row) for row in (target, *comparisons, *peers)):
            raise ValueError("可信度检查需要完整的 24 小时有限负荷")
        blocks = []
        for i, b in enumerate(info["blocks"]):
            h = b["start"]
            high = max(fsum(w*observed[c][d][i] for c, w in audit["weights"].items()) for d in dates)
            low, forecast = b["minimum_c"], b["target_c"]
            if not all(map(isfinite, (high, low, forecast))) or low > high:
                raise ValueError("同日型气温范围无效")
            outside = max(low-forecast, forecast-high, 0.)
            row = _screen(target, comparisons, peers, slice(h, h+WIDTH), outside, gaps)
            blocks.append({"start": h, "maximum_c": high, "minimum_c": low, "target_c": forecast, **row})
        # Require two exposed blocks for a day-level weather warning.
        second = sorted(b["outside_c"] for b in blocks)[-2]
        daily = _screen(target, comparisons, peers, slice(None), second, gaps)
    return {**report, "status": "assessed", "peers": selected, "day": daily, "blocks": blocks,
            "review_starts": [b["start"] for b in blocks if b["review"]]}
