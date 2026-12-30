"""Score only pre-delivery forecasts, with separately retained settlement revisions."""

from collections import Counter, defaultdict
from datetime import UTC, date, datetime, time
from decimal import Decimal

from ..amounts import exact_difference, exact_sum, scaled_magnitude
from ..forecast import metrics
from ..markets import LOCAL
from ..versions import fingerprint, frozen_json
from . import guangdong_review, selection_replay, similar_days, similar_pairs, thermal_inputs
from .load_ml_conditional import calendar_group
# Local audits of historical samples also call forward_scores._read_batch.
from .forward_archive import Scope, check_time, forecast_totals, read_batch as _read_batch
from .forward_reports import published
from .load_patterns import DAY
from .persistence_forward import load, save
from .settlement_clock import receipt_times, received_source

NAMES = {
    "similar": similar_days.DISPLAY_NAME,
    "pool": "分时多日加权（研究）",
    "workbench": "分时多日加权（工作台）",
    "ml": "机器学习组合",
    "manual": "人工原选",
}


def _metric(hours, gross):
    stats = metrics.summarize(hours)
    blocks = []
    for i in range(0, 24, 6):
        part = hours[i : i + 6]
        summary = metrics.summarize(part)
        denominator = Decimal(exact_sum(Decimal(h["actual_mwh"]).copy_abs() for h in part))
        blocks.append(
            {
                "start": i,
                "wape": summary["wape_pct"],
                "over": scaled_magnitude(Decimal(summary["absolute_mwh"]), 10) > denominator
                if denominator
                else None,
            }
        )
    worst = max((b for b in blocks if b["wape"] is not None), key=lambda b: Decimal(b["wape"]), default=None)
    return {
        "hours": hours,
        "wape": stats["wape_pct"],
        "absolute": stats["absolute_mwh"],
        "gross": gross,
        "blocks": blocks,
        "worst": worst,
        "energy": exact_sum(Decimal(h["actual_mwh"]).copy_abs() for h in hours),
        "worst_hour": max(hours, key=lambda h: Decimal(h["error_mwh"]).copy_abs()),
        "over": [b["start"] for b in blocks if b["over"]],
    }


def _user_energy(actual):
    return exact_sum(Decimal(x).copy_abs() for y in actual.values() for x in y)


def _label_stamp(actual, issues):
    return fingerprint(frozen_json([sorted(actual.items()), sorted(issues.items())]))


def compare(curves, actual, issues, *, baseline="similar"):
    users = set.intersection(*(set(v) for v in curves.values()))
    if not users or users != actual.keys() | issues.keys() or actual.keys() & issues.keys():
        raise ValueError("实绩及缺项需精确覆盖预测的共同名单")
    if not actual:
        return {}
    pairs = {
        u: dict(actual=y, **{k: [str(x) for x in c[u]] for k, c in curves.items()}) for u, y in actual.items()
    }
    stats = selection_replay.curve_scores(pairs, sorted(pairs), curves)
    results = {k: _metric(h, g) for k, h, g in zip(curves, stats["hours"], stats["gross"], strict=True)}
    base = results[baseline]
    user_energy = _user_energy(actual)
    daily_actual = {u: Decimal(exact_sum(y)) for u, y in actual.items()}
    for method, result in results.items():
        result["daily_gross"] = exact_sum(
            exact_difference(Decimal(exact_sum(pairs[u][method])), y).copy_abs()
            for u, y in daily_actual.items()
        )
        result["daily_absolute"] = str(Decimal(exact_sum(
            h["error_mwh"] for h in result["hours"]
        )).copy_abs())
        result["user_energy"] = user_energy
        result["added"] = sorted(set(result["over"]) - set(base["over"]))
        result["resolved"] = sorted(set(base["over"]) - set(result["over"]))
        result["saved"] = str(Decimal(base["absolute"]) - Decimal(result["absolute"]))
    return results


def _prior_batches(conn, root, market, portfolio, now):
    """Read the earlier paired originals without re-predicting, moving or re-dating them."""
    folder = root.parent / "similar-convergence"
    pairs = {
        p["baseline_id"]: p
        for path in (folder / "packs").glob("*.json.gz")
        if (p := load(path))["market"] == market and p["portfolio"] == portfolio
    }
    for path in (folder / "forward").glob(f"{market}-*.json.gz"):
        old = load(path)
        if old["portfolio"] != portfolio:
            continue
        paired = pairs[fingerprint(old)]
        origin = old["origin"]
        if not old["prospective"] or paired["origin"] != origin or paired["portfolio"] != old["portfolio"]:
            raise ValueError("既有留样与配对来源不符")
        for stamp in (old["generated_at"], paired["frozen_at"]):
            check_time(origin, stamp, now)
        source = thermal_inputs.source_at(conn, market, date.fromisoformat(origin["day"]), origin)
        base = old["results"]["similar"]
        yield {
            "kind": "prior",
            "market": market,
            "portfolio": old["portfolio"],
            "origin": origin,
            "members": old["members"],
            "missing": base["missing"],
            "load_through": old["load_through"],
            "source": source,
            "frozen_at": paired["frozen_at"],
            "curves": {"similar": base["predictions"], "pool": paired["predictions"]["pool"]},
            "reference_dates": base.get("reference_dates", []),
            "methods": {"similar": old["version"], "pool": paired["version"]},
        }


def _settle(root, conn, batch, users, now, latest, previous=None):
    origin = batch["origin"]
    day = date.fromisoformat(origin["day"])
    if day >= now.date():
        return {}
    market = batch["market"]
    batch_id = fingerprint([origin, batch["kind"], batch["frozen_at"], list(batch["curves"])])
    scope = Scope(market, batch["portfolio"])
    folder = scope.folders(root, "scores")[0] / batch_id
    paths = scope.scores(root, batch_id)
    last = scope.read_score(paths[-1], batch_id) if paths else None
    if not last and str(latest["date_to"]) < str(day):
        return {}
    start = datetime.fromisoformat(last["as_of"]) if last else datetime.combine(day + DAY, time(), LOCAL)
    count = len(paths)
    checked = None
    if last and previous and previous.get("revisions") == count and previous.get("batch_id") == batch_id:
        # Hainan batches can sync after a local check with an earlier upstream fetched_at.
        if market != "hainan":
            start = max(start, datetime.fromisoformat(previous["checked_at"]))
        checked = previous["checked_source"]
    current = [latest["snapshot_id"], latest["revision"], latest.get("semantics_id")]
    if str(day) in latest.get("user_hourly_batches", {}):
        current.append(latest["user_hourly_batches"][str(day)])
    # Recreate the first receipt even if the computer missed multiple revisions while offline.
    if current != checked:
        for at in receipt_times(market, conn, start, now, delivery=day):
            # receipt_times includes start. A saved score at that instant is immutable.
            if market == "hainan" and last and at == start:
                continue
            source, actual, issues = similar_pairs.received_labels(
                conn, market, day, at, batch["source"]["meter_scope"], users
            )
            if not last and not actual and set(issues.values()) == {"未到件"}:
                continue
            stamp = _label_stamp(actual, issues)
            if last and last["labels"] == stamp and last.get("user_hourly_batch") == source.get("user_hourly_batch"):
                continue
            last = {
                "snapshot_id": source["snapshot_id"],
                "revision": source["revision"],
                **({"user_hourly_batch": source["user_hourly_batch"]} if "user_hourly_batch" in source else {}),
                "origin": origin,
                "market": market,
                "portfolio": batch["portfolio"],
                "batch_id": batch_id,
                "kind": batch["kind"],
                "frozen_at": batch["frozen_at"],
                "available_at": source["available_at"],
                "as_of": at.isoformat(),
                "checked_at": now.isoformat(),
                "status": "incomplete" if issues else "scored",
                "labels": stamp,
                "issues": issues,
                "covered": len(actual),
                "scores": compare(batch["curves"], actual, issues, baseline=batch.get("baseline", "similar")),
            }
            # Preserve the same receipt revision for the preselected individual comparisons.
            if "watch" in batch:
                last["watch_actual"] = {u: actual[u] for u in batch["watch"]["users"] if u in actual}
                for method in batch["watch"].get("peak_methods", ()):
                    if not actual:
                        continue
                    points = (
                        (exact_difference(Decimal(batch["curves"][method][u][i]), Decimal(y)), u, i)
                        for u in sorted(actual) for i, y in enumerate(actual[u])
                    )
                    error, user, hour = max(points, key=lambda p: abs(p[0]))
                    last["scores"][method]["user_peak"] = dict(user=user, hour=hour, error_mwh=str(error))
            save(folder / f"{at.astimezone(UTC):%Y%m%dT%H%M%S%f}.json.gz", last)
            count += 1
    if not last:
        return {}
    scores = last["scores"]
    paired = market == "guangdong" and batch["kind"] == "daily" and "ml" in scores and "workbench" in scores
    if paired and any("user_energy" not in s for s in scores.values()):
        # Legacy files retained gross error but only the net portfolio denominator.
        # Re-read their original labels, never amend the immutable score on disk.
        _, actual, issues = similar_pairs.received_labels(
            conn, market, day, datetime.fromisoformat(last["as_of"]), batch["source"]["meter_scope"], users
        )
        if _label_stamp(actual, issues) != last["labels"]:
            raise ValueError("原评分实绩指纹不符，不能补算逐户分母")
        energy = _user_energy(actual)
        scores = {k: dict(v, user_energy=energy) for k, v in scores.items()}
    bounds = None
    allocation = market == "guangdong" and batch["kind"] == "allocation" and "allocation" in scores
    if (paired or allocation) and last["issues"] and len(users) == batch["members"]:
        # Never infer the missing readings. A bound for the full book requires
        # two forecasts for every member, including those without labels.
        methods = ("allocation" if allocation else "ml", "workbench")
        predictions = {k: {u: list(map(str, curve)) for u, curve in batch["curves"][k].items()} for k in methods}
        bounds = similar_pairs.bounds_from_scores(predictions, last["issues"], [scores[k]["gross"] for k in methods],
                                                 methods=methods)
    return {
        "status": last["status"],
        "revisions": count,
        "revision": last["revision"],
        **({"user_hourly_batch": last["user_hourly_batch"]} if "user_hourly_batch" in last else {}),
        "covered": last["covered"],
        "checked_source": current,
        "checked_at": now.isoformat(),
        "batch_id": batch_id,
        "issues": dict(Counter(last["issues"].values())),
        "scores": scores,
        **({"partial_bounds": bounds} if bounds else {}),
        **({"watch_actual": last["watch_actual"]} if "watch_actual" in last else {}),
        "available_at": last["available_at"],
    }


def _row(root, conn, b, now, latest, previous=None):
    users, hourly, totals = forecast_totals(b)
    o, curves = b["origin"], b["curves"]
    day = date.fromisoformat(o["day"])
    cutoff = datetime.fromisoformat(o["cutoff"]).astimezone(LOCAL)
    row = {
        "day": str(day),
        "cutoff": cutoff.isoformat(),
        "frozen_at": b["frozen_at"],
        "kind": b["kind"],
        "input_revision": o["input_revision"],
        **({"user_hourly_batches": o["user_hourly_batches"]} if o.get("user_hourly_batches") else {}),
        "through": b["load_through"],
        "period": calendar_group(day),
        "lead": (day - cutoff.date()).days,
        "gap": (day - date.fromisoformat(b["load_through"])).days,
        "roster": b["members"],
        "coverage": {k: len(c) for k, c in curves.items()},
        "common": len(users),
        "excluded": dict(Counter(b.get("excluded", b["missing"]).values())),
        "branch": b.get("branch"),
        "zeroed": len(b.get("zeroed", {})),
        "ml_zero": b.get("ml_zero"),
        "month_absent": len(set(b.get("month_absent", ()))),
        "roster_rule": b.get("roster_rule"),
        "fallbacks": b.get("plan", {}).get("fallbacks", {}),
        "reason": b.get("unavailable"),
        "status": "pending",
        "scores": {},
        "primary": False,
    }
    # Publish only common-cohort sums. The reporting server has no access to raw batches.
    if b["market"] == "guangdong" and b["kind"] == "daily":
        row["cohort"] = fingerprint(sorted(users | b["missing"].keys()))
        if b.get("fixed_cutoff"):
            row["fixed_cutoff"] = cutoff.time().isoformat()
    if b.get("shared_fallbacks"):
        row["shared_fallbacks"] = len(b["shared_fallbacks"])
    if reference := b.get("plan", {}).get("january_reference"):
        row["january_reference"] = reference
    row["hourly"] = hourly
    row["totals"] = totals
    row["algorithm_ids"] = {
        k: "AF_" + b["market"] + "_" + fingerprint([b["portfolio"], o, b["kind"], b["frozen_at"], k, hours])
        for k, hours in row["hourly"].items()
    }
    row["methods"] = b.get("methods", {})
    row["ml_frozen_at"] = b.get("ml_frozen_at")
    row["reference_dates"] = b.get("reference_dates", [])
    row["manual_dates"] = b.get("manual_dates", [])
    row["pool_dates"] = sorted({d for segment in b.get("plan", {}).get("segments", [])
                                for d in segment["mean_weights"]}, reverse=True)
    row.update(_settle(root, conn, b, users, now, latest, previous))
    return row


def summarize(rows):
    """One latest daily batch per day. Never select a winner or a batch by its actuals."""
    latest = {}
    for row in rows:
        row["primary"] = False
        day = row["day"]
        if row["kind"] == "daily" and (day not in latest or row["cutoff"] > latest[day]["cutoff"]):
            latest[day] = row
    groups = defaultdict(list)
    for r in latest.values():
        r["primary"] = True
        if not r["scores"]:
            continue
        gap = "≤7天" if r["gap"] <= 7 else "8–14天" if r["gap"] <= 14 else ">14天"
        for key, s in r["scores"].items():
            groups[
                r["lead"], gap, r["period"], r["branch"], r["status"], tuple(sorted(r["coverage"])),
                r.get("roster_rule"), r.get("methods", {}).get("ml"), key
            ].append(s)
    summary = []
    for (lead, gap, period, branch, status, methods, roster_rule, ml_version, method), scores in groups.items():
        total = Decimal(exact_sum(s["energy"] for s in scores))
        error = Decimal(exact_sum(s["absolute"] for s in scores))
        summary.append(
            dict(
                lead=lead,
                gap=gap,
                period=period,
                branch=branch,
                method=method,
                days=len(scores),
                status=status,
                methods=list(methods),
                roster_rule=roster_rule,
                ml_version=ml_version,
                wape=str(100 * error / total) if total else None,
                gross=exact_sum(s["gross"] for s in scores),
                saved=exact_sum(s["saved"] for s in scores),
                **{k: sum(len(s[k]) for s in scores) for k in ("over", "added", "resolved")},
            )
        )
    return summary


def collect(root, conn, market, portfolio, now, first_day, notes):
    latest = received_source(market, conn, now, forecast_scores=True)
    scope = Scope(market, portfolio)
    previous = published(root, scope)
    prior = {r["frozen_at"]: r for r in previous["rows"]} if previous else {}
    batches = [_read_batch(path, now) for folder in scope.folders(root, "batches")
               for path in sorted(folder.glob("*/*/forecast.json.gz"))]
    batches.extend(_prior_batches(conn, root, market, portfolio, now))
    rows = []
    for batch in batches:
        if batch["market"] != market or batch["portfolio"] != portfolio:
            raise ValueError("前瞻留样市场或组合不符")
        rows.append(_row(root, conn, batch, now, latest, prior.get(batch["frozen_at"])))
    rows.sort(key=lambda r: (r["day"], r["cutoff"]), reverse=True)
    summary = summarize(rows)
    seen = {r["day"] for r in rows if r["primary"]}
    d = date.fromisoformat(first_day)
    missing = []
    while d <= now.date():
        if str(d) not in seen:
            missing.append(str(d))
        d += DAY
    return {
        "market": market,
        "portfolio": portfolio,
        "checked_at": now.isoformat(),
        "through": str(latest["date_to"]),
        "names": NAMES,
        "first_day": first_day,
        "rows": rows,
        "notes": notes,
        "missing": missing,
        "summary": summary,
        **({"comparison": guangdong_review.compare(rows)} if market == "guangdong" else {}),
        "days": len(seen),
        "scored": sum(r["primary"] and r["status"] == "scored" for r in rows),
        "partial": sum(r["primary"] and r["status"] == "incomplete" and bool(r["scores"]) for r in rows),
    }
