"""Freeze and settle automatic choices against an original operator forecast at the same cutoff."""

import argparse
from collections import Counter
from datetime import date, datetime
from decimal import Decimal
from itertools import combinations
from pathlib import Path

from ..amounts import exact_difference, exact_sum
from ..local_db import local_connection
from ..markets import LOCAL, read_snapshot
from ..markets.day_types import known_day_type
from ..markets.hainan import forecast_load
from ..versions import fingerprint, frozen_json
from . import (
    pattern_inputs,
    persistence_forward,
    persistence_score,
    selection_replay,
    similar_days,
    similar_decision,
    similar_replay,
    similar_tie,
    similar_weather_review,
    thermal_inputs,
)
from .load_patterns import DAY
from .settlement_clock import received_source

VERSION = "paired_similar_days_v1"


def matched_predictions(pack, record, source):
    """Only intersect predictions after ranking the full roster. No delivery actuals are used here."""
    origin = pack["origin"]
    day = date.fromisoformat(origin["day"])
    cutoff = datetime.fromisoformat(origin["cutoff"])
    manual = record["payload"]
    if (pack["version"] not in similar_days.BASE_VERSIONS
            or manual["method"] != selection_replay.MANUAL_REFERENCE_METHOD
            or manual.get("correction_of") or manual["scope"] != "roster"
            or (manual.get("roster_evidence") or {}).get("retrospective")
            or manual["delivery_date"] != str(day) or manual["market"] != pack["market"]
            or manual["portfolio"] != pack["portfolio"] or datetime.fromisoformat(manual["cutoff"]) != cutoff
            or manual["roster_version"] != origin["roster_version"]
            or manual["settlement_revision"] != origin["input_revision"] or source["revision"] != origin["input_revision"]
            or source["snapshot_id"] != origin["snapshot_id"] or manual["input"]["snapshot_id"] != origin["snapshot_id"]
            or datetime.fromisoformat(source["available_at"]) > cutoff or pack["unit"] != "MWh"
            or manual["unit"] != "MWh" or source["unit"] != "MWh"
            or manual["input"]["meter_scope"] != source["meter_scope"]
            or source.get("interval_semantics", "HOUR_STARTING") != "HOUR_STARTING"
            or cutoff > record["generated_at"] or record["generated_at"].astimezone(LOCAL).date() >= day):
        raise ValueError("人工原选与自动方案的来源、名单、时间或计量口径不一致")
    auto = pack["results"]["similar"]
    if pack.get("month_absent"):
        auto = dict(auto, predictions=similar_days.with_absent(auto["predictions"], pack["month_absent"]))
    rows = {r["user_code"]: r for r in manual["users"]}
    if (len(rows) != len(manual["users"]) or len(rows) != pack["members"]
            or rows.keys() != auto["predictions"].keys() | auto["missing"].keys()
            or auto["predictions"].keys() & auto["missing"].keys()):
        raise ValueError("两种方案必须核对同一完整名单")
    params = manual["params"]
    overrides = set(params.get("zeroed_users", ())) | set(params.get("shutdown_users", ()))
    paired = {"manual": {}, "similar": {}}
    excluded = {}
    for u, row in sorted(rows.items()):
        old, new = row["values"], auto["predictions"].get(u)
        if row["meter_scope"] != source["meter_scope"]:
            reason = "scope"
        elif u in overrides or row.get("zeroed"):
            reason = "override"
        elif row["gap"] or not old or len(old) != 24 or None in old:
            reason = "both_missing" if new is None else "manual_missing"
        elif new is None:
            reason = "auto_missing"
        else:
            if len(new) != 24 or any(not Decimal(str(x)).is_finite() for x in [*old, *new]):
                raise ValueError("配对预测必须有 24 段有限电量")
            paired["manual"][u], paired["similar"][u] = old, new
            continue
        excluded[u] = reason
    return paired, excluded


def pair(pack, record, source):
    origin = pack["origin"]
    generated = datetime.fromisoformat(pack["generated_at"])
    if (pack["prospective"] is not True or generated < datetime.fromisoformat(origin["cutoff"])
            or generated.astimezone(LOCAL).date() >= date.fromisoformat(origin["day"])):
        raise ValueError("人工原选与自动方案的来源、名单、时间或计量口径不一致")
    paired, excluded = matched_predictions(pack, record, source)
    manual = record["payload"]
    return {"version": VERSION, "market": pack["market"], "portfolio": pack["portfolio"], "origin": origin,
            **({k: pack[k] for k in ("load_through", "quarantined_dates")} if "load_through" in pack else {}),
            "meter_scope": source["meter_scope"], "candidate_id": record["candidate_id"],
            "manual_generated_at": record["generated_at"].isoformat(), "manual_dates": manual["shared_reference_dates"],
            "manual_segments": manual["params"].get("reference_segments"),
            "automatic_dates": pack["results"]["similar"]["reference_dates"],
            "automatic_id": fingerprint(pack), "automatic_generated_at": pack["generated_at"],
            "predictions": paired, "excluded": excluded, "members": pack["members"]}


def without_recent_actual(conn, market, origin, source, users):
    last = date.fromisoformat(origin["last"])
    missing = set(users)
    for offset in range(7):
        if not missing:
            break
        actual, _ = persistence_score.actuals(conn, market, last-offset*DAY, missing, source)
        missing.difference_update(actual)
    return missing


def recent_predictions(conn, market, origin, paired):
    """Restrict a secondary comparison using only the original settlement snapshot."""
    source = thermal_inputs.source_at(conn, market, date.fromisoformat(origin["day"]), origin)
    missing = without_recent_actual(conn, market, origin, source, paired["manual"])
    predictions = {k: {u: y for u, y in curves.items() if u not in missing} for k, curves in paired.items()}
    return predictions, missing


def recent_subset(conn, original):
    """Predeclare a second cohort without altering the all-paired comparison."""
    predictions, missing = recent_predictions(conn, original["market"], original["origin"], original["predictions"])
    excluded = {**original["excluded"], **dict.fromkeys(sorted(missing), "no_recent_actual")}
    return {**original, "predictions": predictions, "excluded": excluded, "parent": fingerprint(original)}


def save_pair(dest, item):
    now = datetime.now(LOCAL)
    retry = dest.exists()
    saved = persistence_forward.load(dest) if retry else dict(item, frozen_at=now.isoformat())
    if retry and not similar_replay.matches_saved(saved, dict(item, frozen_at=saved["frozen_at"])):
        raise ValueError("同名人工对照内容有变化")
    # recent_subset inherits the parent's clock. The child has its own first freeze time.
    if "parent" in item and datetime.fromisoformat(item["frozen_at"]) > datetime.fromisoformat(saved["frozen_at"]):
        raise ValueError("近期配对不能早于原件冻结")
    validate_frozen(saved, now)
    if retry:
        return saved
    persistence_forward.save(dest, saved)
    return persistence_forward.load(dest)


def sample_name(market, day, record):
    return f'{market}-{day}-{record["candidate_id"]}.json.gz'


def freeze_record(market, portfolio, day, record, output):
    """Persist one original and its predeclared subset, reusing matching files on retries."""
    manual = record["payload"]
    cutoff = datetime.fromisoformat(manual["cutoff"])
    name = sample_name(market, day, record)
    dest = output/"pairs"/name
    pack = similar_replay.freeze(output/"auto"/name, market, portfolio, day, cutoff, prospective=True)
    with read_snapshot(local_connection(), market) as conn:
        source, _ = pattern_inputs._inputs(conn, market, portfolio, day, cutoff, manual)
        item = save_pair(dest, pair(pack, record, source))
        recent = save_pair(output/"recent"/name, recent_subset(conn, item))
    return item, recent


def capture_or_refusal(market, portfolio, day, record, output, *, capture):
    """Preserve a decision to abstain as rigorously as a successful pair."""
    name = sample_name(market, day, record)
    refused = output/"refused"/name
    if not refused.exists() and not capture:
        return None
    manual = record["payload"]
    cutoff = datetime.fromisoformat(manual["cutoff"])
    identity = {"market": market, "portfolio": portfolio, "day": str(day), "candidate_id": record["candidate_id"],
                "manual_id": fingerprint(manual), "manual_generated_at": record["generated_at"].isoformat(),
                "cutoff": manual["cutoff"], "roster_version": manual["roster_version"],
                "input_revision": manual["settlement_revision"], "snapshot_id": manual["input"]["snapshot_id"]}
    if not refused.exists():
        if day <= datetime.now(LOCAL).date() and not (output/"pairs"/name).exists():
            raise ValueError("交付后不能补建自动选日或拒选记录")
        try:
            freeze_record(market, portfolio, day, record, output)
            return None
        except similar_decision.NoReference as exc:
            # Check the same roster and settlement even when no curve was produced.
            with read_snapshot(local_connection(), market) as conn:
                source, roster = pattern_inputs._inputs(conn, market, portfolio, day, cutoff, None)
            now = datetime.now(LOCAL)
            if (not cutoff <= record["generated_at"] <= now or now.date() >= day
                    or roster["roster_version"] != identity["roster_version"]
                    or source["revision"] != identity["input_revision"] or source["snapshot_id"] != identity["snapshot_id"]):
                raise ValueError("拒选与人工原选的时点、名单或结算版本不一致") from exc
            persistence_forward.save(refused, {**identity, "frozen_at": now.isoformat(), "algorithm": similar_days.VERSION,
                                              "target_kind": known_day_type(day, cutoff), "decision": exc.decision})
    item = persistence_forward.load(refused)
    frozen = datetime.fromisoformat(item["frozen_at"])
    if (not similar_replay.matches_saved({k: item[k] for k in identity}, identity)
            or item["algorithm"] not in similar_days.BASE_VERSIONS
            or not cutoff <= record["generated_at"] <= frozen <= datetime.now(LOCAL)
            or frozen.astimezone(LOCAL).date() >= day or item["decision"]["status"] != "unavailable"
            or not item["decision"]["reasons"] or any((output/folder/name).exists() for folder in ("auto", "pairs", "recent"))):
        raise ValueError("拒选记录与人工原件、冻结时点或已有预测冲突")
    return item


def freeze(market, portfolio, start, end, output):
    with read_snapshot(local_connection(), market) as conn:
        archive = selection_replay._archive(conn, market, portfolio, start, end)
    for day, record in sorted(archive.items()):
        refusal = capture_or_refusal(market, portfolio, day, record, output, capture=True)
        if refusal:
            print(market, day, "拒选", refusal["decision"]["reasons"])
            continue
        name = sample_name(market, day, record)
        item, recent = (persistence_forward.load(output/group/name) for group in ("pairs", "recent"))
        print(market, day, item["manual_dates"], item["automatic_dates"],
              len(item["predictions"]["manual"]), len(recent["predictions"]["manual"]))
    if not archive:
        raise ValueError("指定日期没有交付前原始手选候选")
    for i in range((end-start).days+1):
        if start+i*DAY not in archive:
            print(market, start+i*DAY, "无人工原选，未配对")


def verify_pair(conn, item, pack, record, *, weekly_bands=False):
    """Rebuild the original comparison, then prove the archived inputs were visible at cutoff."""
    origin = item["origin"]
    day, cutoff = date.fromisoformat(origin["day"]), datetime.fromisoformat(origin["cutoff"])
    source, _ = pattern_inputs._inputs(conn, item["market"], item["portfolio"], day, cutoff, record["payload"])
    expected = pair(pack, record, source)
    if not similar_replay.matches_saved({k: v for k, v in item.items() if k != "frozen_at"}, expected):
        raise ValueError("人工对照与原始候选或冻结自动预测不一致")
    return similar_replay.reproduce(conn, pack, _weekly_bands=weekly_bands)


def paired_record(conn, parent):
    record = conn.execute("""
        SELECT candidate_id, generated_at, payload FROM forecast.candidates WHERE candidate_id=%s
    """, (parent["candidate_id"],)).fetchone()
    if not record:
        raise ValueError("缺少对应人工原选，不能核算配对")
    return record


def verify_files(conn, path, item):
    """Use the exact archived candidate, even if a later original now exists."""
    root = path.parent.parent
    parent = persistence_forward.load(root/"pairs"/path.name) if "parent" in item else item
    pack = persistence_forward.load(root/"auto"/path.name)
    record = paired_record(conn, parent)
    verify_pair(conn, parent, pack, record)
    if "parent" in item:
        verify_recent(conn, parent, item)


def verify_recent(conn, parent, item):
    try:
        validate_frozen(parent, datetime.fromisoformat(item["frozen_at"]))
    except ValueError as exc:
        raise ValueError(f"近期配对原件不合法：{exc}") from exc
    expected = recent_subset(conn, parent)
    if not similar_replay.matches_saved(item, dict(expected, frozen_at=item["frozen_at"])):
        raise ValueError("近期配对与冻结原件不一致")


def validate_frozen(item, now):
    origin = item["origin"]
    day = date.fromisoformat(origin["day"])
    cutoff = datetime.fromisoformat(origin["cutoff"])
    frozen = datetime.fromisoformat(item["frozen_at"])
    p = item["predictions"]
    users = p["manual"].keys()
    if (item["version"] != VERSION or not item["members"] or users != p["similar"].keys()
            or len(users)+len(item["excluded"]) != item["members"] or users & item["excluded"].keys()
            or not cutoff <= datetime.fromisoformat(item["manual_generated_at"]) <= frozen <= now
            or not cutoff <= datetime.fromisoformat(item["automatic_generated_at"]) <= frozen
            or frozen.astimezone(LOCAL).date() >= day):
        raise ValueError("留样时点或固定用户集合不合法")


def assess(conn, item, now):
    validate_frozen(item, now)
    day, market = date.fromisoformat(item["origin"]["day"]), item["market"]
    p = item["predictions"]
    users = p["manual"].keys()
    result = {"status": "pending", "cohort": "recent" if "parent" in item else "all",
              "market": market, "day": str(day), "pair": fingerprint(item), "users": len(users),
              "excluded": len(item["excluded"])}
    if not users:
        return {**result, "status": "no_recent" if "parent" in item else "no_common"}
    return score_frozen(conn, market, day, now, item["meter_scope"], p, result)


def assess_automatic(conn, pack, now):
    """Score one immutable forecast without claiming a comparison to the operator."""
    origin, market = pack["origin"], pack["market"]
    day = date.fromisoformat(origin["day"])
    cutoff = datetime.fromisoformat(origin["cutoff"])
    generated = datetime.fromisoformat(pack["generated_at"])
    if (pack["version"] not in similar_days.BASE_VERSIONS or pack["prospective"] is not True or pack["unit"] != "MWh"
            or not cutoff <= generated <= now or generated.astimezone(LOCAL).date() >= day):
        raise ValueError("单独核算仅接受交付前已冻结的自动选日基准")
    original = thermal_inputs.source_at(conn, market, day, origin)
    similar_replay.reproduce(conn, pack)
    choice = pack["results"]["similar"]
    predictions = choice["predictions"]
    if (not predictions or len(predictions)+len(choice["missing"]) != pack["members"]
            or predictions.keys() & choice["missing"].keys()):
        raise ValueError("自动预测覆盖与冻结名单不符")
    result = {"status": "pending", "cohort": "automatic_only", "forecast": fingerprint(pack),
              "market": market, "day": str(day), "algorithm": pack["version"], "cutoff": origin["cutoff"],
              "members": pack["members"], "users": len(predictions), "excluded": len(choice["missing"]),
              "reference_dates": choice["reference_dates"]}
    forecasts = {"similar": predictions}
    prior = pack["results"].get("previous_weather")
    update = pack.get("forecast_update", {})
    if (prior is not None) != bool(update.get("changed")):
        raise ValueError("前次气象预报换日记录与冻结曲线不一致")
    if prior is not None:
        if prior["reference_dates"] != update["previous_dates"]:
            raise ValueError("前次预报的参考日与冻结记录不一致")
        if prior["predictions"].keys() == predictions.keys():
            forecasts["previous_weather"] = prior["predictions"]
            result["weather_comparison"] = {"status": "pending", "previous_dates": prior["reference_dates"]}
        else:
            result["weather_comparison"] = {"status": "coverage_changed",
                                            "lost": sorted(prior["predictions"].keys()-predictions.keys()),
                                            "gained": sorted(predictions.keys()-prior["predictions"].keys())}
    return score_frozen(conn, market, day, now, original["meter_scope"], forecasts, result, methods=("similar",))


def score_frozen(conn, market, day, now, meter_scope, predictions, result, *, methods=("manual", "similar"),
                 sensitivity_pair=None):
    """Never drop a missing label after delivery, even for a standalone forecast."""
    users = predictions[methods[0]].keys()
    if not users or any(users != predictions[k].keys() for k in methods):
        raise ValueError("预测必须覆盖相同的固定用户")
    if sensitivity_pair is not None and (len(sensitivity_pair) != 2 or len(set(sensitivity_pair)) != 2
                                         or not set(sensitivity_pair) <= set(methods)):
        raise ValueError("打平试验只能使用两个已核对的评分方法")
    if day >= now.astimezone(LOCAL).date():
        return result
    source, actual, issues = received_labels(conn, market, day, now, meter_scope, users)
    report = score_labels(predictions, result, source, actual, issues, methods=methods)
    if sensitivity_pair is not None and actual and issues:
        report["sensitivity"] = {"methods": list(sensitivity_pair),
                                 **similar_tie.sensitivity(predictions, actual, methods=sensitivity_pair)}
    return report


def received_labels(conn, market, day, now, meter_scope, users):
    """Resolve the same as-of snapshot and quality rules for scoring and receipt history."""
    if day >= now.astimezone(LOCAL).date():
        raise ValueError("交付日尚未结束，不能读取评分实绩")
    source = received_source(market, conn, now, forecast_scores=True)
    if (source["unit"] != "MWh" or source["meter_scope"] != meter_scope
            or source.get("interval_semantics", "HOUR_STARTING") != "HOUR_STARTING"
            or datetime.fromisoformat(source["available_at"]) > now):
        raise ValueError("到件实绩与选日计量口径不一致")
    batch = source.get("user_hourly_batches", {}).get(str(day))
    if batch is not None:
        rows = forecast_load.readings(conn, {str(day): batch}, now)[day]
        source = dict(source, user_hourly_batch=batch, available_at=next(iter(rows.values()))["fetched_at"].isoformat())
        actual, issues = persistence_score.measured(market, day, users, rows)
    else:
        actual, issues = persistence_score.actuals(conn, market, day, users, source)
    return source, actual, issues


def score_labels(predictions, result, source, actual, issues, *, methods=("manual", "similar")):
    """Score an exact partition of a predeclared cohort, including all unresolved labels."""
    users = predictions[methods[0]].keys()
    if (not users or any(users != predictions[k].keys() for k in methods)
            or users != actual.keys() | issues.keys() or actual.keys() & issues.keys()):
        raise ValueError("评分实绩和缺项必须完整对应固定预测名单")
    result.update(revision=source["revision"], snapshot_id=source["snapshot_id"],
                  available_at=source["available_at"], covered=len(actual), issues=issues)
    if issues:
        if actual or set(issues.values()) != {"未到件"}:
            result["status"] = "incomplete"
            if len(methods) == 2 and actual:
                result["partial_bounds"] = partial_bounds(predictions, actual, methods=methods)
            elif len(methods) > 2 and actual:
                result["partial_bounds"] = [partial_bounds(predictions, actual, methods=pair)
                                            for pair in combinations(methods, 2)]
            if "previous_weather" in predictions:
                result["weather_comparison"]["status"] = "incomplete"
        return result
    if methods == ("similar",) and "previous_weather" in predictions:
        scores = compare(predictions, actual, methods=("previous_weather", "similar"))
        previous, current = (scores["models"][k] for k in ("previous_weather", "similar"))
        # Keep weather effects separate from manual-vs-automatic performance.
        return {**result, "status": "scored", "profile": current["profile"], "gross_mwh": current["gross"],
                "weather_comparison": {**result["weather_comparison"], "status": "scored",
                                       "previous_profile": previous["profile"], "previous_gross_mwh": previous["gross"],
                                       "saved_mwh": scores["saved_mwh"], "gross_saved_mwh": scores["gross_saved_mwh"]}}
    return {**result, **compare(predictions, actual, methods=methods)}


def partial_bounds(predictions, actual, *, methods=("manual", "similar")):
    """Bounds on first minus second absolute error, with unrestricted signed missing loads.

    For each unknown y, |a-y| - |b-y| ranges from -|a-b| to |a-b|.
    At portfolio level one missing account makes the whole hourly total unknown.
    At account level only the missing accounts contribute to the uncertainty.
    """
    first, second = (predictions[k] for k in methods)
    if not actual or not actual.keys() < first.keys() or first.keys() != second.keys():
        raise ValueError("缺测界限须保留完整配对名单且实绩只覆盖部分用户")
    if any(len(row) != 24 for group in (first, second, actual) for row in group.values()):
        raise ValueError("配对曲线与已到实绩须含 24 段")
    missing = first.keys() - actual.keys()
    observed = {u: {"actual": y, **{k: predictions[k][u] for k in methods}} for u, y in actual.items()}
    scores = selection_replay.curve_scores(observed, sorted(actual), methods)
    return bounds_from_scores(predictions, missing, scores["gross"], methods=methods)


def bounds_from_scores(predictions, missing, gross, *, methods):
    """Use frozen observed-user errors when the original labels are archived separately."""
    first, second = (predictions[k] for k in methods)
    if not missing or not set(missing) < first.keys() or first.keys() != second.keys():
        raise ValueError("缺测界限须保留完整配对名单且实绩只覆盖部分用户")
    if any(len(row) != 24 for group in (first, second) for row in group.values()):
        raise ValueError("配对曲线与已到实绩须含 24 段")
    known = exact_difference(*map(Decimal, gross))
    radius = Decimal(exact_sum(exact_difference(Decimal(a), Decimal(b)).copy_abs()
                               for u in missing for a, b in zip(first[u], second[u], strict=True)))

    def portfolio(curves):
        return [Decimal(exact_sum(hour)) for hour in zip(*curves.values(), strict=True)]

    spread = Decimal(exact_sum(exact_difference(a, b).copy_abs()
                               for a, b in zip(portfolio(first), portfolio(second), strict=True)))
    return {"methods": list(methods), "missing_users": len(missing),
            "portfolio_mwh": [spread.copy_negate(), spread],
            "gross_mwh": [exact_difference(known, radius), exact_difference(known, radius.copy_negate())]}


def compare(predictions, actual, *, methods=("manual", "similar")):
    if not actual or any(predictions[k].keys() != actual.keys() for k in methods):
        raise ValueError("两套预测和实绩必须覆盖相同用户")
    pairs = {u: {"actual": y, **{k: predictions[k][u] for k in methods}} for u, y in actual.items()}
    scores = selection_replay.curve_scores(pairs, sorted(actual), methods)
    models = {r["method"]: r for r in selection_replay.summaries([scores], methods)}
    if len(methods) == 1:
        model = models[methods[0]]
        return {"status": "scored", "profile": model["profile"], "gross_mwh": model["gross"]}

    def reduction(i, j):
        return {name: exact_difference(Decimal(scores[key][i]), Decimal(scores[key][j]))
                for name, key in (("saved_mwh", "absolute"), ("gross_saved_mwh", "gross"))}

    if len(methods) == 2:
        return {"status": "scored", "models": models, **reduction(0, 1)}
    return {"status": "scored", "models": models,
            "comparisons": [{"methods": [methods[i], methods[j]], **reduction(i, j)}
                            for i, j in combinations(range(len(methods)), 2)]}


def save_score(report, output):
    if report["status"] != "scored":
        return
    key = "auto-"+report["forecast"] if "forecast" in report else report["pair"]
    dest = output/(key+"-"+fingerprint(report["snapshot_id"])+".json.gz")
    if not dest.exists():
        persistence_forward.save(dest, report)
    elif frozen_json(persistence_forward.load(dest)) != frozen_json(report):
        raise ValueError("同一版本配对评分变化")


def settle(paths, output, *, automatic=False):
    evaluate = assess_automatic if automatic else assess
    for path in paths:
        item = persistence_forward.load(path)
        with read_snapshot(local_connection(), item["market"]) as conn:
            if not automatic:
                verify_files(conn, path, item)
            now = datetime.now(LOCAL)
            report = evaluate(conn, item, now)
        save_score(report, output)
        # Keep the immutable score format independent of reporting dimensions.
        summary = {k: v for k, v in report.items() if k not in ("models", "issues")}
        if automatic:
            summary["issues"] = dict(Counter(report.get("issues", {}).values()))
            summary["weather_review"] = similar_weather_review.evaluate(item, now)
            if effect := similar_decision.switch_effect(item):
                summary["switch_effect"] = effect
        timing = (similar_decision.load_timing(item) if automatic or "load_through" in item
                  else similar_decision.horizons(item["origin"]))
        print(frozen_json({**summary, **timing,
                           "target_kind": item["origin"].get("target_kind"), "portfolio": item["portfolio"]}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    new = sub.add_parser("freeze")
    new.add_argument("market", choices=["guangdong", "hainan"])
    new.add_argument("portfolio")
    new.add_argument("start", type=date.fromisoformat)
    new.add_argument("end", type=date.fromisoformat)
    new.add_argument("--output", type=Path, required=True)
    for name in ("settle", "settle-auto"):
        score = sub.add_parser(name)
        score.add_argument("paths", type=Path, nargs="+")
        score.add_argument("--output", type=Path, required=True)
        score.set_defaults(automatic=name == "settle-auto")
    args = vars(parser.parse_args())
    (freeze if args.pop("command") == "freeze" else settle)(**args)
