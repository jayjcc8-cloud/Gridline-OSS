"""Score pre-delivery cold-weather experiments without rerunning any model."""

from datetime import date
from decimal import Decimal

from ..forecast import metrics
from ..markets import LOCAL
from ..versions import load_frozen
from .forward_archive import check_time, forecast_totals
from . import forward_scores, similar_pairs
from .hainan_layered import METHOD

METHODS = {METHOD: "V4", "recent": "近期42天", "january": "1月跨季节"}


def _day(conn, batch, frozen_at, now, latest):
    origin, curves = batch["origin"], batch["curves"]
    check_time(origin, frozen_at, now)
    users, _, totals = forecast_totals(batch)
    panel = set(batch["evidence"])
    if (curves.keys() != METHODS.keys() or batch["baseline"] != METHOD
            or not panel <= set(batch["focus"]) <= users
            or any(c[u] != curves[METHOD][u] for c in curves.values() for u in users - panel)):
        raise ValueError("低温试验方案、共同名单或试验范围不一致")
    day = date.fromisoformat(origin["day"])
    row = dict(day=str(day), members=len(users), panel=len(panel), totals=totals,
               covered=0, panel_covered=0, status="pending", scores={}, focus={})
    if day >= now.astimezone(LOCAL).date() or str(day) > str(latest["date_to"]):
        return row
    source, actual, issues = similar_pairs.received_labels(
        conn, "hainan", day, now, batch["source"]["meter_scope"], users
    )
    if source["revision"] != latest["revision"]:
        raise ValueError("低温试验与海南滚动验证的结算版本不一致")
    scores = forward_scores.compare(curves, actual, issues, baseline=METHOD)
    row.update(revision=source["revision"], issues=issues)
    if not actual:
        return row
    covered = panel & actual.keys()
    row.update(covered=len(actual), panel_covered=len(covered), scores=scores,
               status="partial" if issues else "scored")
    for user in batch["focus"]:
        entry = row["focus"][user] = {"name": batch["names"][user]}
        if user not in actual:
            entry["issue"] = issues[user]
            continue
        for method, values in curves.items():
            hours = metrics.paired_hours(actual[user], values[user])
            entry[method] = dict(metrics.summarize(hours), hours=hours)
    for method, score in scores.items():
        score["panel_absolute"] = sum(
            Decimal(row["focus"][u][method]["absolute_mwh"]) for u in covered
        )
        score["panel_energy"] = sum(abs(Decimal(x)) for u in covered for x in actual[u])
    return row


def collect(root, conn, now, latest):
    trials = []
    for path in sorted((root / "cold").glob("*.json.gz")):
        pack = load_frozen(path)
        if pack["version"] != "hn_cold_transfer_v1":
            raise ValueError("未知低温试验版本")
        rows = [_day(conn, batch, pack["frozen_at"], now, latest) for batch in pack["rows"]]
        trials.append(dict(cutoff=pack["origin"]["cutoff"], frozen_at=pack["frozen_at"], rows=rows))
    return trials


def _rates(rows, loss, energy):
    rates = []
    for method in METHODS:
        parts = [r["scores"][method] for r in rows]
        den = sum(Decimal(p[energy]) for p in parts)
        num = sum(Decimal(p[loss]) for p in parts)
        rates.append(f"{100 * num / den:.4f}%" if den else "—")
    return " / ".join(rates)


def markdown(trials):
    lines = []
    for trial in trials:
        rows = trial["rows"]
        lines.extend([
            "## 低温外推前瞻验证",
            f"资料截止 {trial['cutoff']}，冻结于 {trial['frozen_at']}。表内顺序为 V4 / 近期42天 / 1月跨季节。",
            "只对三套共同到件且24段完整的用户评分。部分到件时随结算更新复算，缺失不补零。",
            "|交付日|到件户|试验户到件|海南组合分时 WAPE|试验户逐户分时 WAPE|",
            "|---|---:|---:|---:|---:|",
        ])
        for row in rows:
            part = [row] if row["scores"] else []
            lines.append(f"|{row['day']}|{row['covered']}/{row['members']}|"
                         f"{row['panel_covered']}/{row['panel']}|"
                         f"{_rates(part, 'absolute', 'energy') if part else '待到件'}|"
                         f"{_rates(part, 'panel_absolute', 'panel_energy') if part else '待到件'}|")
        if rows and all(r["scores"] for r in rows):
            lines.append(f"|按已到件电量汇总|—|—|{_rates(rows, 'absolute', 'energy')}|"
                         f"{_rates(rows, 'panel_absolute', 'panel_energy')}|")
    return lines
