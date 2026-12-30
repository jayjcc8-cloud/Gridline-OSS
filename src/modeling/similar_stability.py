"""Stress the shared reference selection at a single forecast origin, without changing its forecast."""

from decimal import Decimal, localcontext
from functools import cache
from itertools import combinations
from math import fsum

from . import similar_consistency, similar_decision, similar_feedback, similar_marginal
from .load_patterns import DAY

VERSION = "similar_stability_v1"
RUNNER_VERSION = "shared_day_runner_up_v1"


def candidate_range(curves, references):
    """Describe the available load range, without ranking dates against realized outcomes."""
    chosen = tuple(sorted(references, reverse=True))
    base = curves[chosen]
    totals = {refs: sum(values) for refs, values in curves.items()}
    low, high = min(totals, key=totals.get), max(totals, key=totals.get)
    gap = max(sum(abs(a-b) for a, b in zip(base, values, strict=True)) for values in curves.values())
    return {
        "scope": "同日型、负荷覆盖合格且补选后预测户完全相同，未按气象筛选。范围仅描述历史样本，不是预测区间。",
        "single_days": sum(len(refs) == 1 for refs in curves),
        "pairs": sum(len(refs) == 2 for refs in curves),
        "distinct_curves": len(set(curves.values())),
        "selected_mwh": str(totals[chosen]),
        "minimum": {"dates": list(low), "mwh": str(totals[low])},
        "maximum": {"dates": list(high), "mwh": str(totals[high])},
        "max_hourly_abs_sum_mwh": str(gap),
    }


def sample_age(choice, history, valid, dates, day, received):
    """Account for the exact shared and replacement samples, before any forecast cancellation."""
    refs = choice["reference_dates"]
    needed = len(refs)
    pool = {d for d in dates if d <= received}
    limit = similar_decision.AGE_SCALE
    cutoff = day-limit*DAY
    counts, amounts = {}, {}
    old_users = old_fills = zero = 0
    shortfalls = {}
    required_age = None
    with localcontext() as ctx:
        ctx.prec = 60
        for u in choice["predictions"]:
            available = valid[u] & pool
            extra = choice["sample_fallbacks"].get(u, [])
            used = similar_decision.user_dates(choice, u, available)
            old_users += min(used) < cutoff
            old_fills += any(d < cutoff for d in extra)
            for d in used:
                counts[d] = counts.get(d, 0)+1
                amounts[d] = amounts.get(d, Decimal(0))+sum(map(abs, history[u][d]["amounts"]))/needed

            # A user can fill from any valid same-kind date, even if it fails portfolio coverage.
            newest = sorted(available, reverse=True)[:needed]
            zero += newest[0] < cutoff
            age = (day-newest[-1]).days
            if newest[-1] < cutoff:
                last = max((d for d in valid[u] if d <= received
                            and history[u][d].get("source_record_status", "VALID") == "VALID"
                            and not history[u][d].get("sample_changes")), default=None)
                shortfalls[u] = {"recent_same_kind": sum(d >= cutoff for d in newest),
                                 "used_dates": sorted(used, reverse=True), "minimum_days": age,
                                 "last_unedited_any_kind": last}
            required_age = age if required_age is None else max(required_age, age)

        total = sum(amounts.values(), Decimal(0))
        rows = [{"day": d, "role": "shared" if d in refs else "fallback", "users": counts[d],
                 "days_to_delivery": (day-d).days, "days_before_received": (received-d).days,
                 "weighted_abs_mwh": str(amounts[d])} for d in sorted(amounts, reverse=True)]
        old = sum((v for d, v in amounts.items() if d < cutoff), Decimal(0))
        filled = sum((v for d, v in amounts.items() if d < cutoff and d not in refs), Decimal(0))
        return {"limit_days": limit, "dates": rows, "sample_count": needed, "users": len(choice["predictions"]),
                "weighted_abs_mwh": str(total), "older_users": old_users, "older_fallback_users": old_fills,
                "older_shared_mwh": str(old-filled), "older_fallback_mwh": str(filled),
                "older_share": str(old/total) if total else None,
                "no_recent_sample": zero, "insufficient_recent_samples": len(shortfalls),
                "shortfalls": shortfalls,
                "minimum_days_for_user_coverage": required_age,
                "scope": "按交付日计算样本年龄。最短天数只保证原预测户各有足量同日型记录，不保证共享选日可行。"}


def _ranked(audit):
    rows = audit["candidates"]
    if audit["weather_used"]:
        return similar_decision.ordered(rows)
    return sorted((r for r in rows if r.get("reason") != "负荷覆盖不足"), key=lambda r: r["age"])


def other_weeks(audit, references):
    """Keep the original order, excluding every ISO week used by the forecast."""
    used = {day.isocalendar()[:2] for day in references}
    return [row for row in _ranked(audit) if row["day"].isocalendar()[:2] not in used]


def direct_sample(history, valid, u, d):
    return (d in valid[u] and history[u][d].get("source_record_status", "VALID") == "VALID"
            and not history[u][d].get("sample_changes"))


def recent_range(choice, history, valid, calendar, day, end, bands):
    """Compare each account to its last three settled days, before any cancellation."""
    if end >= day:
        raise ValueError("可用负荷截止日须早于交付日")
    dates = similar_feedback.window(end)
    predictions = choice["predictions"]
    common = [u for u in predictions if all(direct_sample(history, valid, u, t) for t in dates)]
    with localcontext() as ctx:
        ctx.prec = 60
        weights = {u: sum(abs(Decimal(x)) for x in curve) for u, curve in predictions.items()}
        total = sum(weights.values(), Decimal(0))
        share = sum(weights[u] for u in common)/total if total else Decimal(0)
        report = {"dates": dates, "kinds": [calendar.get(t) for t in dates], "days_to_delivery": (day-end).days,
                  "users": len(predictions), "common": len(common), "volume_share": str(share),
                  "scope": "最近连续三日实绩可能跨日型且滞后。逐户超出范围仅提示复核，不能确定预测偏差。"}
        minimum = similar_decision.MIN_SHARE
        if not common or len(common) < minimum*len(predictions) or share < Decimal(str(minimum)):
            return {**report, "status": "coverage"}
        gaps = {u: similar_feedback.range_gap([sum(history[u][t]["amounts"]) for t in dates],
                                             sum(map(Decimal, predictions[u]))) for u in common}

        def summarize(sign):
            rows = {u: v for u, v in gaps.items() if sign*v > 0}
            net = sum(rows.values(), Decimal(0))
            largest = max(map(abs, rows.values()), default=Decimal(0))
            counts = {}
            for u in rows:
                band = bands[u] or "unclassified"
                counts[band] = counts.get(band, 0)+1
            return {"users": len(rows), "by_band": counts, "gap_mwh": str(net),
                    "largest_share": str(largest/abs(net)) if net else None}

        return {**report, "status": "compared", "above": summarize(1), "below": summarize(-1)}


def validate_peer_weeks(refs, dates, end):
    weeks = {d.isocalendar()[:2] for d in dates}
    if (len(dates) != 3 or len(weeks) != 3 or max(*dates, *refs) > end
            or any(d.isocalendar()[:2] in weeks for d in refs)):
        raise ValueError("跨周调节须使用可用截止内、与原选周不同的三个自然周")


def direct_users(choice, history, valid):
    return [u for u in choice["predictions"] if u not in choice["sample_fallbacks"]
            and all(direct_sample(history, valid, u, d) for d in choice["reference_dates"])]


def runner_up(audit, choice, history, valid, end, *, curves=False):
    """Stress a single selection with 1/8 of the runner-up, keeping unsupported accounts fixed."""
    refs = choice["reference_dates"]
    report = {"original": refs, "weather_used": audit["weather_used"], "weight": "0.125",
              "scope": "单日原选保留 87.5%，次选占 12.5%。仅比较直接共同户，其他户不动。"
                       "列出相对原选的变化，不表示误差改善，未调整原预测。"}
    if curves:
        report.update(version=RUNNER_VERSION, predictions=dict(choice["predictions"]), direct_users=[])
    if len(refs) != 1:
        return dict(report, status="not_single")
    ranked = _ranked(audit)
    if len(ranked) < 2:
        return dict(report, status="no_alternative")
    second = ranked[1]["day"]
    if ranked[0]["day"] != refs[0] or second == refs[0] or max(second, refs[0]) > end:
        raise ValueError("次选试算须使用截止内原排名的第一和第二日")
    with localcontext() as ctx:
        ctx.prec = 60
        users = sorted(u for u in direct_users(choice, history, valid) if direct_sample(history, valid, u, second))
        base = {u: list(map(Decimal, row)) for u, row in choice["predictions"].items()}
        mass = {u: sum(map(abs, row)) for u, row in base.items()}
        total = sum(mass.values())
        covered = sum(mass[u] for u in users)
        report.update(second=second, common=len(users), users=len(base),
                      volume_share=str(covered/total) if total else None)
        minimum = Decimal(str(similar_decision.MIN_SHARE))
        if not total or len(users) < minimum*len(base) or covered < minimum*total:
            return dict(report, status="coverage")
        trial = {u: [(7*x+y)/8 for x, y in zip(base[u], history[u][second]["amounts"], strict=True)]
                 for u in users}
        delta = similar_consistency.compare_curves(base, trial, users)
        if curves:
            report["direct_users"] = users
            report["predictions"].update({u: [format(v, "f") for v in row] for u, row in trial.items()})
        return dict(report, status="compared", changed_users=sum(trial[u] != base[u] for u in users),
                    **{key: delta[key] for key in ("change_mwh", "hourly_change_mwh", "peak_hour",
                                                  "peak_change_mwh", "users_up", "users_down")})


def cross_week(audit, choice, history, valid, masses):
    """Compare the original selection to three other weeks, never filling peer gaps."""
    references = choice["reference_dates"]
    rows = other_weeks(audit, references)
    report = {"weather_used": audit["weather_used"],
              "scope": "仅比较历史共同户。超出三周范围不能判断交付日高估或低估。"}
    weeks = {r["day"]: r["day"].isocalendar()[:2] for r in rows}
    if len(set(weeks.values())) < 3:
        first = {}
        for day, week in weeks.items():
            first.setdefault(week, day)
        return dict(report, dates=list(first.values()), status="insufficient_weeks")

    original_users = direct_users(choice, history, valid)

    @cache
    def covered(d):
        return {u for u in original_users if direct_sample(history, valid, u, d)}

    total = fsum(masses.values())
    limit = similar_decision.MIN_SHARE
    # Try triples by original rank. Only missing coverage may cause a retry, never the measured gap.
    for peers in combinations(rows, 3):
        dates = [row["day"] for row in peers]
        if len({weeks[d] for d in dates}) < 3:
            continue
        common = set.intersection(*(covered(d) for d in dates))
        if "initial" in report and len(common) < limit*len(masses):
            continue
        share = fsum(masses[u] for u in common)/total if total else 0
        detail = {"dates": dates, "users": len(common), "share": share,
                  "oldest_days": max(row["age"] for row in peers),
                  "max_thermal": max((similar_decision.thermal(row["today"], row["previous"])
                                      for row in peers if "score" in row), default=None)}
        if common and len(common) >= limit*len(masses) and share >= limit:
            report.update(detail)
            break
        report.setdefault("initial", detail)
    else:
        initial = report.pop("initial")
        return dict(report, status="insufficient_coverage", **initial)

    users = sorted(common)
    with localcontext() as ctx:
        ctx.prec = 60
        original = {u: list(map(Decimal, choice["predictions"][u])) for u in users}
        base = list(map(sum, zip(*original.values(), strict=True)))
        # Positive gaps mean the forecast is above the peer. Count strict departures only.
        gaps = {}
        for d in dates:
            columns = zip(*(history[u][d]["amounts"] for u in users), strict=True)
            gaps[d] = [x-sum(col) for x, col in zip(base, columns, strict=True)]
        outside = [max(0, min(hour))+min(0, max(hour)) for hour in zip(*gaps.values(), strict=True)]
        high, low = sum(x > 0 for x in outside), sum(x < 0 for x in outside)
        sign = 1 if high >= 16 else -1 if low >= 16 else 0
        minimum = None
        if sign:
            # Remove the same user from all hours and all dates, then recount every hour.
            def remaining(u):
                return sum(all(sign*(g[h]-original[u][h]+history[u][d]["amounts"][h]) > 0
                               for d, g in gaps.items()) for h in range(24))

            minimum = min(map(remaining, users))
        return dict(report, status="compared", above_hours=high, below_hours=low,
                    hourly_outside_mwh=list(map(str, outside)), min_hours_without_one=minimum)


def coverage(choice, history, valid, quarantine, day, end):
    """Distinguish a usable old sample from recent evidence. Never infer withdrawal or shutdown."""
    stale = {}
    for u, values in choice["predictions"].items():
        usable = valid[u]-quarantine
        last = max((d for d in usable if d <= end), default=None)
        if last is None:
            raise ValueError("已覆盖用户缺少可复核的历史样本")
        # An edited partial record may supply a sample, but cannot prove a complete settlement.
        if any(end-7*DAY < d <= end and history[u][d].get("source_record_status", "VALID") == "VALID"
               for d in usable):
            continue
        replacement = choice["sample_fallbacks"].get(u, [])
        refs = similar_decision.user_dates(choice, u, usable)
        stale[u] = {"last_usable": str(last), "days_to_delivery": (day-last).days,
                    "used_dates": list(map(str, refs)), "fallback": bool(replacement),
                    "all_zero": not any(map(Decimal, values))}
    return {"from": str(end-6*DAY), "through": str(end), "stale": stale,
            "recent_users": len(choice["predictions"])-len(stale), "missing_users": len(choice["missing"])}


def shift(issued, day, offset):
    # Keep previous-day temperatures, publication times and the available cities fixed.
    return {c: {d: {**r, "blocks": [v+offset for v in r["blocks"]]} if d == day else r
                for d, r in records.items()} for c, records in issued.items()}


def impact(base, trial, masses):
    a, b = base["predictions"], trial["predictions"]
    users = sorted(a.keys() & b.keys())
    total = fsum(masses.values())
    share = fsum(masses[u] for u in users)/total if total else 0
    with localcontext() as ctx:
        ctx.prec = 60
        x, y = [{u: list(map(Decimal, p[u])) for u in users} for p in (a, b)]
        delta = similar_consistency.compare_curves(x, y, users)
        offset_gap = None
        if delta["gross_gap"] is not None:
            offset_gap = Decimal(delta["gross_gap"])-Decimal(delta["hourly_gap"])
    pair = similar_consistency.assess({**delta, "users": len(users), "mass_share": share}, len(masses),
                                      similar_decision.MIN_SHARE, similar_decision.MAX_DIVERGENCE,
                                      direct=False)
    reasons = pair["reasons"]
    # Opposing moves are descriptive. Their magnitude alone has not separated good and bad days.
    if a.keys() != b.keys():
        reasons.append("覆盖名单变化，须单独核对增减用户")
    return {**pair, "offset_gap": str(offset_gap) if offset_gap is not None else None,
            "status": "review" if reasons else "ready", "lost": sorted(a.keys()-b.keys()),
            "gained": sorted(b.keys()-a.keys()), "fallback_users": len(trial["sample_fallbacks"])}


def settlement(prior, current, previous_audit, audit, through, masses, bands):
    """Compare current minus masked. Only the common, pre-delivery roster gets a group vote."""
    delta = impact(prior, current, masses)
    a, b = prior["predictions"], current["predictions"]
    common = sorted(a.keys() & b.keys())
    reasons = list(delta["reasons"])
    if not previous_audit["weather_used"] or not audit["weather_used"]:
        reasons.append("至少一侧未使用气温评分")
    elif previous_audit["lag"] != audit["lag"]:
        reasons.append("前日气温覆盖口径变化")
    changed = set(prior["reference_dates"]) != set(current["reference_dates"])
    fills = [u for u in common if set(prior["sample_fallbacks"].get(u, ())) !=
             set(current["sample_fallbacks"].get(u, ()))]
    affected = 0
    alerts = []
    if delta["gross_gap"] is not None and Decimal(delta["gross_gap"]) > 0:
        groups = similar_marginal.group_exposure(
            {u: a[u] for u in common}, {u: b[u] for u in common}, bands(common), "settlement")
        affected = groups["changed_users"]
        alerts = [{k: row[k] for k in ("hour", "band", "kind", "up", "down", "net", "top", "top_share")}
                  for row in groups["rows"] if row["kind"] in ("broad", "concentrated")]
    if alerts:
        reasons.append(f"{len(alerts)} 个用户分组与小时组合出现同向变化，核对换日或补选影响")
    return {"status": "review" if reasons else "ready", "reasons": reasons,
            "masked_through": str(through), "masked_dates": prior["reference_dates"],
            "current_dates": current["reference_dates"], "changed": changed,
            "fallback_changes": fills, "changed_users": affected, "impact": delta, "alerts": alerts}


def evaluate(base, day, dates, masses, issued, rerank, forecast):
    """A removed reference must also be absent from the per-user replacement pool."""
    scenarios = []
    selected = base["reference_dates"]
    cases = [("temperature", offset, dates, shift(issued, day, offset)) for offset in (-1, 1)]
    cases.extend(("exclude", d, [t for t in dates if t != d], issued) for d in selected)
    for kind, value, pool, weather in cases:
        audit = rerank(pool, weather)
        refs = audit["choices"].get("similar", [])
        row = {"kind": kind, "value": value, "reference_dates": refs, "changed": set(refs) != set(selected)}
        if not refs:
            row.update(status="unavailable", reasons=["剔除后无合格同日型"])
        else:
            row.update(impact(base, forecast(refs, pool), masses))
            if not audit["weather_used"]:
                row["reasons"].append("气象资料不足，情景退回最近同日型")
                row["status"] = "review"
        scenarios.append(row)
    flagged = sum(s["status"] != "ready" for s in scenarios)
    return {"version": VERSION, "scenarios": scenarios, "flagged": flagged,
            "status": "review" if flagged else "ready"}


def _score_limits(ranked, selected):
    """Upper bounds on score(left) - score(right) that preserve the chosen set."""
    if len(selected) == 2:
        a, b = selected
        yield a, b, similar_decision.SECOND_GAP
        yield b, a, similar_decision.SECOND_GAP
    # With one pick every other date must stay outside the averaging threshold.
    # With two picks no other date may displace either one.
    for other in ranked:
        if other not in selected:
            for left in selected:
                yield left, other, -similar_decision.SECOND_GAP if len(selected) == 1 else 0.


def _extreme(day, issued, observed, cities, left, right, radius):
    """Maximize the score difference per city and block, not the two scores separately."""
    # The temperature index is increasing. For x <= y, |t-x|-|t-y| is nondecreasing
    # in the transformed target t, including across the 18 and 24 degree breakpoints.
    result = dict(issued)
    offsets = {}
    for city in cities:
        x, y = observed[city][left], observed[city][right]
        offsets[city] = [radius if a < b else -radius if a > b else 0. for a, b in zip(x, y, strict=True)]
        current = issued[city][day]
        blocks = [t+v for t, v in zip(current["blocks"], offsets[city], strict=True)]
        result[city] = {**issued[city], day: {**current, "blocks": blocks}}
    return result, offsets


def temperature_bounds(day, dates, issued, observed, audit, rerank):
    """Stress independent target errors with fixed lag, candidates and positive city weights."""
    if not audit["weather_used"]:
        return {"status": "no_weather"}
    ranked = [row["day"] for row in similar_decision.ordered(audit["candidates"])]
    if len(ranked) < 2:
        return {"status": "no_alternative"}
    selected = audit["choices"]["similar"]
    limits = list(_score_limits(ranked, selected))
    stable = []
    for radius in (.1, .25, .5, 1.):
        boundary = False
        checked = {}
        for left, right, limit in limits:
            weather, offsets = _extreme(day, issued, observed, audit["weights"], left, right, radius)
            key = tuple(tuple(values) for values in offsets.values())
            if key not in checked:
                trial = rerank(dates, weather)
                scores = {row["day"]: row["score"] for row in trial["candidates"] if "score" in row}
                if (not trial["weather_used"] or trial["weights"] != audit["weights"]
                        or trial["lag"] != audit["lag"] or scores.keys() != set(ranked)):
                    raise ValueError("温度边界检查不能改变候选池、城市权重或前日气温口径")
                refs = trial["choices"]["similar"]
                if set(refs) != set(selected):
                    return {"status": "switch", "stable_c": stable, "radius_c": radius,
                            "offsets_c": offsets, "reference_dates": refs}
                checked[key] = scores
            scores = checked[key]
            # Do not certify a floating-point tie, even when the age tie-break favored our dates.
            boundary |= scores[left]-scores[right] >= limit-1e-10
        if boundary:
            return {"status": "boundary", "stable_c": stable, "radius_c": radius}
        stable.append(radius)
    return {"status": "invariant", "stable_c": stable}
