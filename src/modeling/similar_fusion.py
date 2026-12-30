"""Replay three reference forecasts before any settlement labels are joined."""

import argparse
import json
import sys
from datetime import date, datetime
from decimal import Decimal, DecimalException, localcontext

from ..markets import LOCAL
from . import similar_marginal, similar_month_risk
from .similar_common_bias import CAP
from .similar_period import WIDTH

VERSION = "reference_weather_fusion_v1"
SOURCES = ("regional", "ecmwf_ifs", "gfs_global")
CONTEXT = ("market", "portfolio", "revision", "day", "cut", "end", "through", "kind")


def _time(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("缺少时区")
    return stamp


def _read(name, record, primary, historical):
    if record["mode"] != name or any(not str(primary[k] or "").strip() or record[k] != primary[k] for k in CONTEXT):
        raise ValueError("来源或回放条件不一致")
    cut = _time(record["cut"])
    day, end, last = (date.fromisoformat(record[k]) for k in ("day", "end", "through"))
    if not last <= end <= cut.astimezone(LOCAL).date() < day:
        raise ValueError("负荷末日或截止时间越界")
    if not record["refs"] or any(date.fromisoformat(d) > last for d in record["refs"]):
        raise ValueError("参考日不可用")
    issued, received = record.get("issued"), record.get("available")
    if issued is None and (not historical or name != "regional"):
        raise ValueError("缺起报时间")
    if received is None and not historical:
        raise ValueError("缺到件时间")
    if received is not None and _time(received) > cut:
        raise ValueError("预报到件过晚")
    if issued is not None and _time(issued) > (_time(received) if received is not None else cut):
        raise ValueError("起报时间越界")

    rates = [Decimal(v) for v in record["rates"]]
    if len(rates) != 24 // WIDTH or any(not v.is_finite() or abs(v) > CAP for v in rates):
        raise ValueError("修正率异常")
    base, moved = (record["curves"][k] for k in ("K", "F"))
    if not base or base.keys() != moved.keys() or base.keys() != primary["curves"]["K"].keys():
        raise ValueError("预测名单不一致")
    curves = {}
    balance = [Decimal(0)] * 24
    for u in base:
        a, b = similar_marginal._curve(base[u]), similar_marginal._curve(moved[u])
        for h, (x, y) in enumerate(zip(a, b, strict=True)):
            rate = rates[h // WIDTH]
            if x != y and (abs(y-x) > max(0, x)*CAP or (y-x)*rate <= 0):
                raise ValueError("逐户修正越界或反向")
            balance[h] += y-x-max(x, 0)*rate
        curves[u] = (a, b)
    if any(balance):
        raise ValueError("分配后组合修正不守恒")
    return rates, curves


def fuse(sources, *, historical=False, protect_leaders=False, month_history=None, month_trial=False):
    """Optional month diagnostics always preserve the original predictions."""
    result = _combine(sources, historical, protect_leaders)
    if month_history is not None or month_trial:
        risk = similar_month_risk.assess({**result, "protect_leaders": protect_leaders}, month_history or [])
        result["month_risk"] = risk
        if month_trial:
            result["month_trial"] = similar_month_risk.trial(result["predictions"], risk)
    return result


def _combine(sources, historical, protect_leaders):
    """K = keep_alert, F = leader_share. Never intersect rosters or vote with two sources."""
    with localcontext() as ctx:
        ctx.prec = 90
        primary = sources.get("regional")
        if not primary:
            raise ValueError("区域来源不可用，无法回退")
        inputs, rejected = {}, {}
        for name in SOURCES:
            if not isinstance(sources.get(name), dict):
                rejected[name] = "缺少来源"
                continue
            try:
                inputs[name] = _read(name, sources[name], primary, historical)
            except (DecimalException, ValueError, KeyError, TypeError, AttributeError) as exc:
                rejected[name] = str(exc)
        if "regional" in rejected:
            raise ValueError("区域来源不可用，无法回退 " + rejected["regional"])
        # Freeze the union ranked by the regional trial, before any labels are available.
        leaders = primary.get("leaders") if protect_leaders else []
        if (not isinstance(leaders, list) or not all(isinstance(u, str) for u in leaders)
                or len(set(leaders)) != len(leaders) or not set(leaders) <= inputs["regional"][1].keys()):
            raise ValueError("需要区域预测名单内的事前大户清单")
        result = {k: primary[k] for k in CONTEXT}
        result.update(version=VERSION, action="diagnostic_only", historical=historical,
                      protected=leaders, rejected=rejected, refs={k: sources[k]["refs"] for k in inputs})
        if rejected:
            return dict(result, status="regional_fallback", blocks=[], predictions=primary["curves"]["F"])

        blocks = []
        for i in range(24 // WIDTH):
            rates = {k: data[0][i] for k, data in inputs.items()}
            sign = "up" if min(rates.values()) > 0 else "down" if max(rates.values()) < 0 else "hold"
            blocks.append({"start": i*WIDTH, "direction": sign, "rates": {k: str(x) for k, x in rates.items()}})
        predictions = {}
        for u in inputs["regional"][1]:
            if u in leaders:
                predictions[u] = primary["curves"]["F"][u]
                continue
            rows = [curves[u] for _, curves in inputs.values()]
            predictions[u] = []
            for block in blocks:
                variant = 0 if block["direction"] == "hold" else 1
                for h in range(block["start"], block["start"] + WIDTH):
                    mean = sum(row[variant][h] for row in rows)/len(rows)
                    predictions[u].append(format(mean, "f"))
        return dict(result, status="fused", blocks=blocks, predictions=predictions)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--historical", action="store_true", help="仅用于缺到件记录的历史模拟")
    parser.add_argument("--protect-leaders", action="store_true", help="区域事前大户整日沿用区域 F")
    parser.add_argument("--month-risk", action="store_true", help="用区域输入中的 month_history 诊断月界偏差")
    parser.add_argument("--month-trial", action="store_true", help="附加月界预警及独立的限幅试算曲线")
    args = parser.parse_args()
    for line in sys.stdin:
        sources = json.loads(line)
        history = sources.get("regional", {}).get("month_history", []) if args.month_risk or args.month_trial else None
        result = fuse(sources, historical=args.historical, protect_leaders=args.protect_leaders,
                      month_history=history, month_trial=args.month_trial)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    main()
