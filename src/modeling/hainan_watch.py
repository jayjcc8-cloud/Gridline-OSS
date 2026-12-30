"""Predeclared Hainan day-ahead comparisons. No input here selects a forecast."""

from datetime import datetime
from decimal import Decimal
from statistics import fmean

from ..amounts import exact_sum
from ..forecast import metrics
from ..markets import LOCAL
from ..markets.day_types import known_day_type
from ..markets.hainan.profile_roster import PORTFOLIO
from ..portfolio import rosters
from . import similar_pairs
from .hainan_layered import METHOD
from .hainan_run_hours import FOCUS_USERS
from .load_patterns import DAY, group

SITE_A = FOCUS_USERS["样本户A"]
SITE_B = FOCUS_USERS["样本户B"]
FOCUS = {code: name for name, code in FOCUS_USERS.items()}


def occasions(day, cutoff, through=None):
    tags = []
    if day.month != cutoff.month:
        tags.append("跨月")
    if day.year != cutoff.year:
        tags.append("跨年")
    if through and through.month != day.month:
        tags.append("实绩跨月")
        if through.year != day.year:
            tags.append("实绩跨年")
    if (day.month, day.day) == (12, 31):
        tags.append("年末")
    if day.month == 1 and day.day <= 7:
        if group(known_day_type(day, cutoff)) == "法":
            tags.append("元旦假期")
        elif group(known_day_type(day - DAY, cutoff)) == "法":
            tags.append("元旦节后首日")
    return tags


def context(window, profiles, baseline, changed=()):
    """Compare the two daily forecasts already visible in the selection window."""
    day = window.day
    deltas = {}
    for city, forecasts in window.issued.items():
        if day in forecasts and day - DAY in forecasts:
            deltas[city] = fmean(forecasts[day]["blocks"]) - fmean(forecasts[day - DAY]["blocks"])
    users = {}
    weighted = covered = total = 0.0
    for code in sorted(baseline.keys() | FOCUS.keys()):
        mapping = profiles.get(code, {}).get("account_cities") or {}
        multi = len(set(mapping.values()) - {None}) > 1
        delta = None if multi else deltas.get(window.cities.get(code))
        if code in FOCUS or code in changed:
            names = profiles.get(code, {}).get("source_names") or [code]
            users[code] = dict(name=FOCUS.get(code, names[0]), delta_c=delta, multi_city=multi)
        weight = max(0., sum(map(float, baseline.get(code, ()))))
        total += weight
        if delta is not None:
            weighted += weight * delta
            covered += weight
    delta = weighted / covered if covered else None
    tags = occasions(day, window.cutoff, window.end)
    if delta is not None and round(delta, 1) < 0:
        tags.append("降温")
    return dict(tags=tags, delta_c=delta, coverage=covered / total if total else None, users=users)


def _comparison(base, candidate, actual):
    result = {"forecast": exact_sum(candidate)}
    if actual is None:
        return result
    hours = metrics.paired_hours(actual, candidate)
    worst = max(hours, key=lambda h: abs(Decimal(h["error_mwh"])))
    stats = metrics.summarize(hours)
    return dict(result, actual=exact_sum(actual), error=stats["error_mwh"],
                wape=stats["wape_pct"], base_wape=metrics.summarize(metrics.paired_hours(actual, base))["wape_pct"],
                worst_hour=worst["hour"], worst_error=worst["error_mwh"])


def evaluate(batch, row, actual):
    """Use the same complete-hour cohort for the forecast and actual on partial receipts."""
    watch = batch["watch"]
    scores = row.get("scores")
    if scores:
        base = [h["predicted_mwh"] for h in scores["workbench"]["hours"]]
        candidate = [h["predicted_mwh"] for h in scores[METHOD]["hours"]]
        observed = [h["actual_mwh"] for h in scores[METHOD]["hours"]]
    else:
        base, candidate, observed = row["hourly"]["workbench"], row["hourly"][METHOD], None
    users = {}
    for code, info in watch["users"].items():
        if code not in FOCUS:
            continue
        users[code] = dict(info)
        if code in batch["curves"][METHOD]:
            curves = [list(map(str, batch["curves"][key][code])) for key in ("workbench", METHOD)]
            users[code].update(_comparison(*curves, actual.get(code)))
    return dict(watch, users=users, portfolio=_comparison(base, candidate, observed))


def holiday_actuals(conn, day, now, source):
    """An unforecast holiday can describe load, never model accuracy."""
    try:
        roster = rosters.resolve(conn, "hainan", PORTFOLIO, day, now, persist=False)
    except rosters.NoRosterBaseline:
        return None
    members = set(roster["members"])
    if not members:
        return None
    revision, actual, issues = similar_pairs.received_labels(
        conn, "hainan", day, now, source["meter_scope"], members
    )
    totals = {u: exact_sum(hours) for u, hours in actual.items()}
    return dict(revision=revision["revision"], roster_version=roster["roster_version"],
                covered=len(actual), members=len(members),
                portfolio=exact_sum(totals.values()) if not issues else None,
                users={FOCUS[u]: totals[u] for u in FOCUS if u in totals})


def markdown(rows):
    lines = ["## 申报前日前观察",
             "温差为截止时可见的交付日与前一日预报均温之差。组合按 V1 正日量加权，排除跨市和缺天气户。"
             "温差按 0.1℃ 显示，负值标记降温，仅用于分组。分时误差为 WAPE，日偏差为 V4 预测减实绩。"]
    for r in reversed(rows):
        watch = r["watch"]
        tags = "、".join(watch["tags"]) or "常规"
        coverage = watch["coverage"]
        share = f"{coverage:.1%}" if coverage is not None else "—"
        covered = r.get("covered", 0)
        frozen = datetime.fromisoformat(r["frozen_at"]).astimezone(LOCAL)
        lines.extend(["", f"### {r['day']} · {tags} · 实绩 {covered}/{r['common']} 户 · 温差覆盖 {share}",
                      f"冻结于 {frozen:%Y-%m-%d %H:%M:%S}，结算实绩截至 {r['through']}。",
                      "实绩部分到件时组合按已到件共同户暂计。" if r["status"] == "incomplete" else "",
                      "",
                      "|对象|温差 ℃|V4 日量|实绩|日偏差|V1 分时|V4 分时|V4 最大绝差小时及偏差|",
                      "|---|---:|---:|---:|---:|---:|---:|---:|"])
        for entry in [dict(watch["portfolio"], name="海南组合", delta_c=watch["delta_c"]), *watch["users"].values()]:
            def value(key, fmt, item=entry):
                return format(Decimal(str(item[key])), fmt) if item.get(key) is not None else "—"

            temp = "跨市" if entry.get("multi_city") else value("delta_c", "+.1f")
            worst = f"{entry['worst_hour']:02}时 {value('worst_error', '+.3f')}" if "worst_hour" in entry else "—"
            rates = "|".join(value(k, ".2f") + "%" if entry.get(k) is not None else "—" for k in ("base_wape", "wape"))
            lines.append(f"|{entry['name']}|{temp}|{value('forecast', '.3f')}|{value('actual', '.3f')}|"
                         f"{value('error', '+.3f')}|{rates}|{worst}|")
    return lines
