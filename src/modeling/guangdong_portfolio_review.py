"""Aggregate prospective portfolio results on the very same complete 24-hour labels."""

from collections import defaultdict
from datetime import datetime
from decimal import Decimal

from ..amounts import display_mwh, exact_difference, exact_sum
from ..markets import LOCAL
from . import guangdong_review as review

NAMES = {
    "joint": "原组合",
    "primary": "原分组（旧门槛）",
    "stable": "分组（修正门槛）",
    "hour": "单独校温",
    "hour_blend": "温区混合",
}
STATES = {
    "before_delivery_end": "交付尚未结束",
    "waiting_for_actuals": "等待实绩",
    "incomplete": "部分到件",
    "scored": "全部到齐",
    "before_cutoff": "未到固定截止",
    "month_end": "月末单列，变损由人工核对",
    "calendar": "特殊或未核日型，单列",
    "no_fixed_workbench": "没有可配对的工作台固定批",
    "incomplete_workbench": "工作台预测名单不全",
    "unsupported_lag": "可见负荷不在 D−5 至 D−7",
    "insufficient_weather": "可核对的气象资料不足",
    "insufficient_cohort": "可比企业不足，暂不能检验温区调整",
    "no_eligible_users": "无可调户",
    "existing": "沿用原留样",
    "frozen": "已留样",
    "failed": "处理失败，需重试",
}
REASONS = {
    "single_day": "只有一天",
    "incomplete_coverage": "实绩尚未到齐",
    "zero_denominator": "有日期的实绩分母为零",
    "hourly_target": "逐时降幅未达要求或无法计算",
    "tail_risk": "最差一成的表现变差或无法比较",
    "best_day_dependency": "去掉最大获益日后未能保持改善",
}


def _metrics(arms):
    old = review._metrics(arms, "portfolio")
    net = [Decimal(exact_sum(h["error_mwh"] for h in s["hours"])) for s in arms]
    daily = [Decimal(exact_sum(h["actual_mwh"] for h in s["hours"])) for s in arms]
    daily_error = exact_sum(v.copy_abs() for v in net)
    return {
        "hourly_wape_pct": old["portfolio_wape_pct"],
        "daily_wape_pct": review._rate(Decimal(daily_error), Decimal(exact_sum(v.copy_abs() for v in daily))),
        "worst_decile_pct": old["worst_decile_pct"],
        "net_mwh": old["net_mwh"],
        "under_days": sum(v < 0 for v in net),
        "hourly_absolute_mwh": exact_sum(s["absolute"] for s in arms),
        "daily_absolute_mwh": daily_error,
    }


def receipt(row):
    info = {k: row[k] for k in ("status", "revision", "available_at", "covered") if k in row}
    if not row["scores"]:
        return info
    scores = row["scores"]
    info["metrics"] = {k: _metrics([s]) for k, s in scores.items()}
    info["actual_mwh"] = exact_sum(h["actual_mwh"] for h in scores["hour"]["hours"])
    for metric in info["metrics"].values():
        metric["matched_forecast_mwh"] = exact_sum((info["actual_mwh"], metric["net_mwh"]))
    for level, key in (("hourly", "absolute"), ("daily", "daily_absolute")):
        first, second = (Decimal(scores[k][key]) for k in ("hour", "hour_blend"))
        info[level + "_saved_mwh"] = str(exact_difference(first, second))
    return info


def summary(row):
    # No raw customer codes or user-level errors in the published report.
    fields = (
        "day",
        "fixed",
        "cutoff",
        "generated",
        "through",
        "input_revision",
        "lag_days",
        "methods",
        "roster",
        "cohort",
        "roster_rule",
        "protected",
        "eligible",
        "weather_pairs",
        "last_pair",
        "training",
        "train_through",
        "forecast_id",
        "batch_id",
        "total_mwh",
        "revisions",
        "issues",
        "first_receipt",
    )
    return {**{k: row[k] for k in fields if k in row}, **receipt(row)}


def _window(group):
    rows = sorted(group, key=lambda r: r["day"])
    first = rows[0]
    results = {name: _metrics([r["scores"][name] for r in rows]) for name in first["methods"]}
    pairs = [
        (Decimal(r["scores"]["hour"]["absolute"]), Decimal(r["scores"]["hour_blend"]["absolute"]))
        for r in rows
    ]
    gain, stable = review._improvement(pairs)
    best = max(range(len(rows)), key=lambda j: pairs[j][0] - pairs[j][1])
    without = pairs[:best] + pairs[best + 1 :] if pairs[best][0] > pairs[best][1] else []
    base, trial = (results[k]["worst_decile_pct"] for k in ("hour", "hour_blend"))
    target = review.TARGETS["absolute"]
    reasons = []
    if len(rows) < 2:
        reasons.append("single_day")
    if first["status"] != "scored":
        reasons.append("incomplete_coverage")
    if any(not Decimal(r["scores"]["hour"]["energy"]) for r in rows):
        reasons.append("zero_denominator")
    if gain is None or gain < target:
        reasons.append("hourly_target")
    if base is None or trial is None or trial > base:
        reasons.append("tail_risk")
    if not stable:
        reasons.append("best_day_dependency")
    return {
        "from": first["day"],
        "through": rows[-1]["day"],
        "days": len(rows),
        "cohort": first["cohort"],
        "roster": first["roster"],
        "roster_rule": first["roster_rule"],
        "training": first["training"],
        "train_through": first["train_through"],
        "methods": first["methods"],
        "coverage": first["status"],
        "user_days": sum(r["covered"] for r in rows),
        "roster_days": sum(r["roster"] for r in rows),
        "metrics": results,
        "relative_pct": gain,
        "target_pct": target,
        "best_day": rows[best]["day"] if pairs[best][0] > pairs[best][1] else None,
        "without_best_pct": review._improvement(without)[0] if without else None,
        "screen": "hold" if reasons else "research_signal",
        "reasons": reasons,
    }


def windows(rows):
    groups = defaultdict(list)
    seen = set()
    for row in rows:
        if not row["fixed"]:
            continue
        if row["day"] in seen:
            raise ValueError("同一天有多份固定组合留样")
        seen.add(row["day"])
        if not row["scores"]:
            continue
        full = row["covered"] == row["roster"]
        if (row["status"] == "scored") != full or not 0 < row["covered"] <= row["roster"]:
            raise ValueError("组合评分的实绩覆盖不符")
        if (
            row["scores"].keys() != row["methods"].keys()
            or len({tuple(h["actual_mwh"] for h in s["hours"]) for s in row["scores"].values()}) != 1
        ):
            raise ValueError("组合各方法必须以相同实绩复核")
        key = (
            row["cohort"],
            row["roster_rule"],
            row["training"],
            row["train_through"],
            tuple(sorted(row["methods"].items())),
            row["status"],
        )
        groups[key].append(row)
    return sorted((_window(v) for v in groups.values()), key=lambda w: w["through"], reverse=True)


def _pct(value):
    return "未定义" if value is None else f"{value:.4f}%"


def _time(stamp):
    return datetime.fromisoformat(stamp).astimezone(LOCAL).strftime("%m-%d %H:%M:%S")


def _amount(v):
    return "—" if v is None else display_mwh(v)


def _conclusion(window):
    if not window["reasons"]:
        return "达到研究筛查条件，继续验证。"
    reasons = [
        REASONS[k]
        for k in window["reasons"]
        if k != "best_day_dependency" or (window["best_day"] and window["days"] > 1)
    ]
    return "暂缓判断。" + "，".join(reasons) + "。"


def render(study, checked_at, through):
    lines = [
        "# 广东零售组合预测前瞻复盘",
        "",
        f"北京时间 {_time(checked_at)} 核对，结算档案截至 {through}。电量单位为 MWh。",
        "",
        (
            "主对照为温区混合与单独校温。节省量等于校温绝差减去混合绝差，正值表示混合更好。"
            "净差按预测减实绩计算，负值表示少估。只有 24 段完整的同一批企业参与比较。"
        ),
        "",
    ]
    if study["status"] == "failed":
        return "\n".join(lines + ["**本轮组合复核失败。请核对留样和日志，重跑后再使用结果。**", ""])
    if freeze := study.get("freeze"):
        lines.extend([f"**{freeze['day']} 次日留样**　{STATES[freeze['status']]}", ""])
    if study.get("readiness"):
        lines.extend(
            [
                "## 未来七天内的普通日",
                "",
                (
                    f"按本次试算检查名单，温区对照至少需要 {study['minimum_cohort']} 户可比企业。"
                    "是否留样以交付前一日固定批次为准。"
                ),
                "",
                "| 交付日 | 工作台预测覆盖 | 当前限制 |",
                "|---|---:|---|",
            ]
        )
        for r in study["readiness"]:
            constraints = []
            if r["below_minimum"]:
                constraints.append("名单少于模型要求")
            if r.get("ranking_excluded"):
                constraints.append(f"{r['ranking_excluded']} 户缺少选日所需历史")
            elif r["status"] == "partial":
                constraints.append("工作台预测覆盖不全")
            if r["status"] == "blocked":
                constraints.append("工作台未能试算")
            coverage = "—" if not r["members"] else f"{r['covered']} / {r['members']}"
            lines.append(f"| {r['day']} | {coverage} | {'、'.join(constraints) or '待固定时点核验'} |")
        lines.append("")
    lines.extend(["## 固定 11 点普通日", ""])
    if not study["windows"]:
        lines.extend(["尚无可评分的固定普通日。非固定时点的观察单列，不据此更换算法。", ""])
    for w in study["windows"]:
        scope = "完整名单" if w["coverage"] == "scored" else "部分到件，仅供诊断"
        sensitivity = ""
        if w["best_day"] and w["days"] > 1:
            sensitivity = f"去掉最大获益日 {w['best_day']} 后为 {_pct(w['without_best_pct'])}。"
        lines.extend(
            [
                f"### {w['from']} 至 {w['through']} · {scope}",
                "",
                (
                    f"{w['days']} 天，实绩 {w['user_days']} / {w['roster_days']} 户日。"
                    f"逐时绝差相对降幅 {_pct(w['relative_pct'])}。{sensitivity}{_conclusion(w)}"
                ),
                "",
                "| 方法 | 逐时 WAPE | 日量 WAPE | 最差一成日均 | 少估天数 | 净差 |",
                "|---|---:|---:|---:|---:|---:|",
            ]
        )
        for name, m in w["metrics"].items():
            lines.append(
                f"| {NAMES[name]} | {_pct(m['hourly_wape_pct'])} | {_pct(m['daily_wape_pct'])} | "
                f"{_pct(m['worst_decile_pct'])} | {m['under_days']} | {_amount(m['net_mwh'])} |"
            )
        lines.append("")
    if study["pairs"]:
        lines.extend(["## 逐日核对", ""])
    for p in study["pairs"]:
        label = "固定批" if p["fixed"] else "交付前观察，单列"
        state = STATES[p["status"]] if p["covered"] or p["status"] != "incomplete" else "暂无完整户日"
        lines.extend(
            [
                f"### {p['day']} · {label} · {state}",
                "",
                (
                    f"资料截止 {_time(p['cutoff'])}，修订 {p['input_revision']}，负荷截至 {p['through']}（D−{p['lag_days']}）。"
                    f"预测 {p['roster']} 户，保护 {p['protected']} 户，实绩 {p['covered']} / {p['roster']} 户。"
                    f"校温使用截至 {p['last_pair']} 的 {p['weather_pairs']} 对预报和观测。"
                ),
                "",
            ]
        )
        if "revision" in p:
            lines.extend(
                [
                    f"评分用修订 {p['revision']}，累计 {p['revisions']} 个实绩版本。"
                    + " ".join(f"{k} {n} 户" for k, n in p["issues"].items()),
                    "",
                ]
            )
        if "metrics" in p:
            lines.extend(
                [
                    (
                        f"同户实绩 {_amount(p['actual_mwh'])}，混合比校温逐时节省 {_amount(p['hourly_saved_mwh'])}，"
                        f"日量节省 {_amount(p['daily_saved_mwh'])}。"
                    ),
                    "",
                ]
            )
        if first := p.get("first_receipt"):
            lines.extend(
                [
                    (
                        f"首次到件为修订 {first['revision']}，完整 {first['covered']} 户，"
                        f"逐时节省 {_amount(first.get('hourly_saved_mwh'))}。覆盖变化时两次成绩不可直接相减。"
                    ),
                    "",
                ]
            )
        lines.extend(
            [
                "| 方法 | 生成时刻 | 全名单预测 | 同户预测 | 同户净差 | 日量绝差 | 逐时绝差 | 逐时 WAPE |",
                "|---|---|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for name, amount in p["total_mwh"].items():
            m = p.get("metrics", {}).get(name, {})
            lines.append(
                f"| {NAMES[name]} | {_time(p['generated'][name])} | {_amount(amount)} | "
                f"{_amount(m.get('matched_forecast_mwh'))} | {_amount(m.get('net_mwh'))} | "
                f"{_amount(m.get('daily_absolute_mwh'))} | "
                f"{_amount(m.get('hourly_absolute_mwh'))} | {_pct(m['hourly_wape_pct']) if m else '—'} |"
            )
        lines.append("")
    lines.extend(
        [
            (
                "按名单、版本和覆盖情况分别汇总。观察批和部分到件均不作为全盘改善证据。"
                "逐时相对降幅至少 3%、最差一成不升、去掉最大获益日仍改善，仅作研究筛查。"
                "月末和特殊日单列，复盘不补变损，不改交易版本。"
            ),
            "",
        ]
    )
    return "\n".join(lines)
