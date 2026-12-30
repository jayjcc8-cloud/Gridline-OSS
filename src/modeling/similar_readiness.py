"""Track every requested delivery date, including missing controls and unscored days."""

import argparse
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from ..amounts import exact_sum
from ..local_db import local_connection
from ..markets import LOCAL, read_snapshot
from ..markets.day_types import known_day_type
from ..versions import fingerprint, frozen_json
from . import (
    persistence_forward,
    persistence_score,
    selection_replay,
    similar_days,
    similar_decision,
    similar_feedback,
    similar_marginal,
    similar_pairs,
    similar_weather_review,
)
from .load_patterns import DAY, group

MIN_BIAS_RUN = similar_feedback.MIN_BIAS_RUN


def _time_window(items):
    """An upper bound only. A through-date does not establish complete, matching labels."""
    third = items[MIN_BIAS_RUN-1]["day"]
    opportunities = []
    unknown = 0
    for row in items[MIN_BIAS_RUN:]:
        if not row.get("load_date_verified") or not row.get("load_through"):
            unknown += 1
        elif row["load_through"] >= third:
            opportunities.append(row["day"])
    return {"third_day": third, "first_possible_day": opportunities[0] if opportunities else None,
            "possible_days": len(opportunities), "unknown_days": unknown}


def _load_pair(output, market, portfolio, day, record):
    name = similar_pairs.sample_name(market, day, record)
    item = persistence_forward.load(output/"pairs"/name)
    pack = persistence_forward.load(output/"auto"/name)
    if (item["market"] != market or item["portfolio"] != portfolio or item["origin"]["day"] != str(day)
            or item["candidate_id"] != record["candidate_id"] or "parent" in item):
        raise ValueError("验收仅接受对应交付日的完整配对留样")
    return item, pack


def _prior_pairs(conn, item, dates, output, previous):
    """Also verify frozen pairs before the reporting period, without scoring or capturing them."""
    missing = [d for d in dates if d not in previous]
    if not missing:
        return
    market, portfolio = item["market"], item["portfolio"]
    records = selection_replay._archive(conn, market, portfolio, min(missing), max(missing))
    for day in missing:
        record = records.get(day)
        if not record or not (output/"pairs"/similar_pairs.sample_name(market, day, record)).exists():
            continue
        past, pack = _load_pair(output, market, portfolio, day, record)
        try:
            similar_pairs.verify_pair(conn, past, pack, record)
        except similar_days.UnverifiedWeather:
            continue
        similar_pairs.validate_frozen(past, datetime.now(LOCAL))
        previous[day] = pack["version"], past


def _feedback(conn, item, pack, previous, output):
    """Use only previously verified original pairs and this decision's settlement revision."""
    if "load_through" not in pack:
        return {"status": "unverified_through"}
    origin = item["origin"]
    through = similar_decision.load_end(pack)
    cutoff = datetime.fromisoformat(origin["cutoff"])
    if not through < cutoff.astimezone(LOCAL).date() < date.fromisoformat(origin["day"]):
        raise ValueError("连续偏差核验的负荷日期、决策截止与交付日错位")
    lead = similar_decision.horizons(origin)["lead_days"]
    dates = similar_feedback.window(through)
    _prior_pairs(conn, item, dates, output, previous)
    history = {}
    excluded = {}
    for day in dates:
        if str(day) in pack.get("quarantined_dates", ()):
            excluded[str(day)] = "quarantined"
            continue
        if day not in previous:
            excluded[str(day)] = "no_verified_pair"
            continue
        version, past = previous[day]
        if (version != pack["version"] or past["meter_scope"] != item["meter_scope"]
                or similar_decision.horizons(past["origin"])["lead_days"] != lead
                or datetime.fromisoformat(past["frozen_at"]) > cutoff):
            excluded[str(day)] = "incompatible_pair"
            continue
        history[day] = past["predictions"]
    report = {"through": str(through), "revision": origin["input_revision"], "dates": list(map(str, dates))}
    if excluded:
        return {**report, "status": "missing", "excluded": excluded}

    report["pairs"] = [{"day": str(d), "candidate_id": previous[d][1]["candidate_id"],
                        "pair": fingerprint(previous[d][1])} for d in dates]
    # Never look up a score computed with a later revision, even for the same day.
    actuals = {}
    for day, forecasts in history.items():
        users = forecasts["similar"].keys() & item["predictions"]["similar"].keys()
        if not users:
            return {**report, "status": "coverage"}
        actuals[day], issues = persistence_score.actuals(
            conn, item["market"], day, users, {"revision": origin["input_revision"]})
        if "交易中心导出异常" in issues.values():
            return {**report, "status": "quarantined", "day": str(day)}
    for method in ("manual", "similar"):
        pairs = {d: (history[d][method], actuals[d]) for d in dates}
        report[method] = similar_feedback.evaluate(item["predictions"][method], through, pairs)
    return {**report, "status": "checked"}


def bias_runs(rows, method):
    """Retrospective only. Never join across an unscored day, a zero or a model change."""
    runs = []
    streak = []
    previous = None
    for row in sorted(rows, key=lambda item: item["day"]):
        if row["status"] != "scored" or row.get("lead_days") != 1:
            streak = []
            continue
        error = Decimal(row[method]["error_mwh"])
        if not error:
            streak = []
            continue
        day = date.fromisoformat(row["day"])
        key = row.get("algorithm"), "high" if error > 0 else "low"
        if not streak or previous != (day-DAY, key):
            streak = []
        streak.append(row)
        previous = day, key
        if len(streak) == MIN_BIAS_RUN:
            runs.append((key, streak))

    result = []
    for (version, direction), items in runs:
        cohorts = {v.get("scoring_cohort") for v in items}
        result.append({"start": items[0]["day"], "end": items[-1]["day"], "days": len(items),
                       "algorithm": version, "direction": direction, "timing": _time_window(items),
                       "same_users": len(cohorts) == 1 if None not in cohorts else None,
                       "full_days": sum(v["full_comparison"] for v in items),
                       "error_mwh": exact_sum(v[method]["error_mwh"] for v in items),
                       "absolute_mwh": exact_sum(v[method]["absolute_mwh"] for v in items)})
    return result


def _coverage(rows):
    """Count decisions before settlement. Missing pairs and abstentions stay in the denominator."""
    decided = [r for r in rows if "selection" in r]
    return {"days": len(rows), "states": dict(Counter(r["status"] for r in rows)),
            "selection_ready": sum(r["selection"] == "ready" for r in decided),
            "full_ready": sum(r["decision"] == "ready" and r["full_comparison"] for r in decided),
            "review_reasons": dict(Counter(code for r in rows for code in dict.fromkeys(r.get("reasons", [])))),
            "same_cutoff_date": sum(r.get("generated_on_cutoff_date", False) for r in rows)}


def _summary(rows):
    scored = [r for r in rows if r["status"] == "scored"]
    summary = {"days": len(rows), "states": dict(Counter(r["status"] for r in rows)),
               "scored": len(scored), "selection_ready": sum(r.get("selection") == "ready" for r in scored),
               "full_ready": sum(r["full_comparison"] and r["decision"] == "ready" for r in scored)}
    versions = sorted({r["algorithm"] for r in rows if "algorithm" in r})
    summary["algorithms"] = versions
    if len(versions) > 1:
        summary["by_algorithm"] = {v: _summary([r for r in rows if r.get("algorithm") == v]) for v in versions}
        return summary
    if not scored:
        return summary
    saved = [Decimal(r["saved_mwh"]) for r in scored]
    summary.update(saved_mwh=exact_sum(saved), gross_saved_mwh=exact_sum(r["gross_saved_mwh"] for r in scored),
                   wins=sum(v > 0 for v in saved), losses=sum(v < 0 for v in saved),
                   worst_saved_mwh=str(min(saved)),
                   offset_days=sum(Decimal(r["saved_mwh"]) > 0 > Decimal(r["gross_saved_mwh"]) for r in scored))
    for method in ("manual", "similar"):
        summary[method] = {key: exact_sum(r[method][key] for r in scored)
                           for key in ("error_mwh", "absolute_mwh")}
    return summary


def summarize(rows):
    """One latest original per delivery date, assigned to its actual forecast lead."""
    if len({r["day"] for r in rows}) != len(rows):
        raise ValueError("同一市场组合的交付日不能重复计入验收")
    ahead = [r for r in rows if r.get("lead_days") == 1]
    groups = defaultdict(list)
    coverage = defaultdict(list)
    for row in rows:
        if "lead_days" in row:
            coverage[row["lead_days"], group(row.get("target_kind")) or "未核"].append(row)
        if "settlement_lag_days" in row:
            groups[row["lead_days"], row["target_kind"], row["settlement_lag_days"],
                   row.get("load_lag_days", row["settlement_lag_days"]), row.get("algorithm", "unknown")].append(row)
    single = defaultdict(list)
    for row in ahead:
        if "single_support" in row:
            single[row["single_support"]["status"]].append(row)
    return {"requested": len(rows), "no_original": sum(r["status"] == "no_original" for r in rows),
            "states": dict(Counter(r["status"] for r in rows)),
            "coverage": [{"lead_days": lead, "target_kind": kind, **_coverage(items)}
                         for (lead, kind), items in sorted(coverage.items())],
            "day_ahead": _summary(ahead),
            "day_ahead_bias_runs": {method: bias_runs(ahead, method) for method in ("manual", "similar")},
            "day_ahead_single_support": {k: _summary(v) for k, v in sorted(single.items())},
            "day_ahead_selection_ready": _summary([r for r in ahead if r.get("selection") == "ready"]),
            "day_ahead_full_ready": _summary([r for r in ahead if r.get("full_comparison") and r["decision"] == "ready"]),
            "groups": [{"lead_days": lead, "target_kind": kind, "settlement_lag_days": lag,
                        "load_lag_days": usable, "algorithm": algorithm, **_summary(items)}
                       for (lead, kind, lag, usable, algorithm), items in sorted(groups.items())]}


def _group_report(conn, item, exposure, score):
    """Outcomes require all labels at the exact scored revision, with no new vote."""
    rows = exposure["rows"]
    report = {k: exposure[k] for k in ("version", "bands", "changed_users", "counts")}
    report["exposure_id"] = fingerprint(exposure)
    outcomes = None
    if score["status"] == "scored":
        predictions = item["predictions"]
        actual, issues = persistence_score.actuals(conn, item["market"], date.fromisoformat(item["origin"]["day"]),
                                                  predictions["manual"].keys(), score)
        if issues:
            raise ValueError("分组归因无法取得原评分修订的完整实绩")
        result = similar_marginal.realized(predictions["manual"], predictions["similar"], actual,
                                           collective=exposure)
        if (Decimal(result["change_mwh"]).copy_negate() != Decimal(score["saved_mwh"])
                or Decimal(result["gross_change_mwh"]).copy_negate() != Decimal(score["gross_saved_mwh"])):
            raise ValueError("分组归因与配对评分不一致")
        outcomes = result["groups"]
    alerts = []
    for i, row in enumerate(rows):
        if row["kind"] not in ("broad", "concentrated"):
            continue
        alert = {k: row[k] for k in ("band", "hour", "kind", "up", "down", "net", "top_share")}
        if outcomes is not None:
            alert["outcome"] = {k: outcomes[i][k] for k in ("aligned", "aligned_worse", "group_mwh", "pattern",
                                                           "alone_mwh", "last_mwh")}
        alerts.append(alert)
    report["alerts"] = alerts
    return report


def _measure(conn, item, pack, record, now, output, previous=None):
    """Reconstruct the pair before reading any delivery-day actuals."""
    try:
        verified = similar_pairs.verify_pair(conn, item, pack, record, weekly_bands=True)
    except similar_days.UnverifiedWeather as exc:
        return {"status": "unverified_weather", "reasons": [str(exc)]}
    decision = similar_decision.explain(verified)
    exposure = (similar_marginal.paired_exposure(item["predictions"], verified["weekly_bands"])
                if item["predictions"]["manual"] else None)
    feedback = _feedback(conn, item, pack, previous if previous is not None else {}, output)
    score = similar_pairs.assess(conn, item, now)
    groups = _group_report(conn, item, exposure, score) if exposure else None
    similar_pairs.save_score(score, output/"settled")
    detail = {k: v for k, v in score.items() if k not in ("issues", "models")}
    detail.update(group_risk=groups, weather_verified=True, cutoff_bias=feedback,
                  weather_review=similar_weather_review.evaluate(pack, now),
                  members=item["members"], scoring_cohort=fingerprint(sorted(item["predictions"]["manual"])),
                  exclusions=dict(Counter(item["excluded"].values())),
                  selection=decision["selection_status"], decision=decision["status"],
                  full_comparison=score["users"] == item["members"],
                  reasons=[v["code"] for v in decision["reasons"]], missing_users=decision["missing_users"],
                  auto_dates=item["automatic_dates"], manual_dates=item["manual_dates"],
                  issues=dict(Counter(score.get("issues", {}).values())))
    detail.update({k: decision[k] for k in ("switch_effect", "old_fallbacks", "single_support", "calendar_context")
                   if k in decision})
    for method, model in score.get("models", {}).items():
        detail[method] = {k: model["profile"][k] for k in ("error_mwh", "absolute_mwh", "wape_pct")}
    return detail


def run(market, portfolio, start, end, output, *, capture=False):
    if start > end:
        raise ValueError("开始日期须不晚于结束日期")
    with read_snapshot(local_connection(), market) as conn:
        archive = selection_replay._archive(conn, market, portfolio, start, end)
    rows = []
    previous = {}
    for i in range((end-start).days+1):
        day = start+i*DAY
        record = archive.get(day)
        row = {"day": str(day), "status": "no_original"}
        rows.append(row)
        if not record:
            continue
        manual = record["payload"]
        cutoff = datetime.fromisoformat(manual["cutoff"]).astimezone(LOCAL)
        row.update(candidate_id=record["candidate_id"], cutoff=cutoff.isoformat(),
                   lead_days=(day-cutoff.date()).days, target_kind=known_day_type(day, cutoff), status="not_frozen")
        name = similar_pairs.sample_name(market, day, record)
        dest = output/"pairs"/name
        partial = not dest.exists() or not (output/"recent"/name).exists()
        refusal = similar_pairs.capture_or_refusal(
            market, portfolio, day, record, output, capture=capture and partial and day > datetime.now(LOCAL).date())
        if refusal:
            row.update(status="refused", reasons=[v["code"] for v in refusal["decision"]["reasons"]],
                       algorithm=refusal["algorithm"], target_kind=refusal["target_kind"],
                       frozen_at=refusal["frozen_at"], refusal_id=fingerprint(refusal))
            continue
        if not dest.exists():
            continue
        item, pack = _load_pair(output, market, portfolio, day, record)
        row.update(similar_decision.load_timing(pack), target_kind=item["origin"]["target_kind"],
                   algorithm=pack["version"], frozen_at=item["frozen_at"],
                   automatic_generated_at=pack["generated_at"],
                   generated_on_cutoff_date=datetime.fromisoformat(pack["generated_at"]).astimezone(LOCAL).date()
                   == cutoff.date())
        with read_snapshot(local_connection(), market) as conn:
            row.update(_measure(conn, item, pack, record, datetime.now(LOCAL), output, previous))
            if row.get("weather_verified"):
                previous[day] = pack["version"], item
    return {"market": market, "portfolio": portfolio, "summary": summarize(rows), "daily": rows}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("market", choices=["guangdong", "hainan"])
    parser.add_argument("portfolio")
    parser.add_argument("start", type=date.fromisoformat)
    parser.add_argument("end", type=date.fromisoformat)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--capture", action="store_true", help="交付前保存新出现的原选对照")
    print(frozen_json(run(**vars(parser.parse_args()))))
