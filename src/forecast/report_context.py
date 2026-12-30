"""Historical load comparisons for a forecast, using its frozen inputs and one common set of users."""

from datetime import date, datetime, timedelta, timezone
from decimal import Context, Decimal, InvalidOperation, localcontext

from ..markets import LOCAL, frozen_source_id, market_store
from ..markets.history import curve_issue
from ..markets.projections import projection
from ..markets.day_types import known_day_type
from ..markets.weather_archive import timestamp
from ..markets.registry import market_weather_weights, registered, weather_comparison
from .report_weather import report_weather
from ..amounts import exact_sum
from .reference_segments import segment_dates


def reference_dates(snapshot, review_users=None):
    dates = snapshot.get("shared_reference_dates")
    params = snapshot.get("params") or {}
    if segments := params.get("reference_segments"):
        dates = segment_dates(segments)
    elif dates is None:
        dates = params.get("reference_dates")
    if dates is None:
        # Old weekday replay chose dates per user. Its wider search window also contains unused dates.
        dates = {day for user in snapshot["users"] if (review_users is None or user["user_code"] in review_users)
                 and not user.get("gap") and any(
            value is not None for value in user["values"]
        ) for day in user.get("reference_dates", [])}
    return sorted({date.fromisoformat(day) for day in dates}, reverse=True)


def _common(coverage, days, users):
    for day in days:
        users = users.intersection(coverage[day])
    return users


def _complete_days(store, conn, days, revision, codes):
    covered = {day: {} for day in days}
    if days:
        rows = store._user_days(conn, max(days), revision, start_date=min(days), user_codes=codes, dates=sorted(days))
        for row in rows:
            if curve_issue(row, 24) is None:
                covered[row["reading_date"]][row["user_code"]] = row["amounts"]
    return covered


def _hourly_sums(curves, codes):
    return [exact_sum(hour) for hour in zip(*(curves[code] for code in codes), strict=True)]


def _load_comparison(dsn, snapshot, cutoff, month_days, refs, users, *, fixed):
    store = market_store(snapshot["market"])
    with store._read(dsn) as conn:
        source_id = frozen_source_id(conn, snapshot, cutoff)
        before = cutoff.astimezone(LOCAL).date()
        days = sorted(set(month_days).union(refs))
        if not source_id or not (days and users):
            return dict.fromkeys(days, 0), users if fixed else set(), [], {}, source_id
        revision = snapshot["settlement_revision"]
        batches = {}
        if registered(snapshot["market"]).upstream:
            origin = (snapshot.get("reference_source") or {}).get("origin") or {}
            pinned = origin.get("user_hourly_batches", {})
            batches = {str(day): pinned[str(day)] for day in days if str(day) in pinned}
        key = ("report_load", snapshot["market"], revision, month_days, refs, sorted(users),
               cutoff if batches else before, fixed, batches)

        def calculate():
            files = [day for day in days if day < before and str(day) not in batches]
            covered = {day: {} for day in days}
            covered.update(_complete_days(store, conn, files, revision, sorted(users)))
            if batches:
                # Match the forecast's entire frozen day. Never backfill a missing customer from another version.
                covered.update(store.frozen_hourly_curves(conn, batches, cutoff, sorted(users)))
            return _aggregate_days(covered, month_days, refs, users, fixed)

        result = projection(conn, key, calculate)
        return (*result, source_id)


def _aggregate_days(covered, month_days, refs, users, fixed):
    if fixed:
        common = users
        complete_days = {day for day, rows in covered.items() if common.issubset(rows)}
        references = [d for d in refs if d in complete_days]
        month = [d for d in month_days if d in complete_days]
    else:
        month = [d for d in month_days if covered[d]]
        references = [d for d in refs if covered[d]]
        ref_group = _common(covered, references, users) if references else set()
        month_group = _common(covered, month, users) if month else set()
        if ref_group:
            common = ref_group & month_group
            if not common:
                month, common = [], ref_group
        else:
            references, common = [], month_group
    curves = {d: _hourly_sums(covered[d], common) for d in set(references).union(month)} if common else {}
    return {d: len(rows) for d, rows in covered.items()}, common, month if common else [], curves


_WEATHER_FIELDS = (
    ("temperature_c", "mean"), ("apparent_temperature_c", "mean"),
    ("relative_humidity_pct", "mean"), ("shortwave_radiation_w_m2", "mean"),
    ("precipitation_mm", "sum"),
)


def _daily_numbers(hours, field, count):
    values = [point.get(field) for point in hours]
    if count != 24 or len(values) != 24 or any(value is None for value in values):
        return None
    try:
        numbers = [Decimal(value) for value in values]
    except (InvalidOperation, TypeError, ValueError):
        return None
    return numbers if all(number.is_finite() for number in numbers) else None


def _daily_weather(profile, weights, weather_version):
    """Daily summary of the same archive weather the selection calendar uses."""
    if not profile:
        return None
    result = {
        "status": profile.get("status"), "reason": profile.get("reason"),
        "source": profile.get("model"), "source_version": profile.get("source_version"),
        "available_at": profile.get("available_at"), "availability_basis": profile.get("availability_basis"),
        "weight_version": (weights or {}).get("version"), "weight_basis": (weights or {}).get("basis"),
        "weather_version": weather_version,
        **{key: profile[key] for key in ("historical_backfill", "issued_at", "retrieved_at", "source_url") if key in profile},
    }
    hours = profile.get("hours") or []
    if hours and (len(hours) != 24 or {point.get("hour") for point in hours} != set(range(24))):
        result.update(status="missing", reason="该批次缺少 24 个不重复的逐时时段")
        hours = []
    result["hours"] = [{"hour": point["hour"], **{key: point.get(key) for key, _ in _WEATHER_FIELDS}}
                       for point in sorted(hours, key=lambda point: point["hour"])]
    counts = profile.get("field_hours") or {}
    for field, mode in _WEATHER_FIELDS:
        numbers = _daily_numbers(hours, field, counts.get(field))
        if numbers is None:
            result[field] = None
            continue
        total = sum(numbers)
        result[field] = format(total if mode == "sum" else total / 24, "f")
    shortwave = _daily_numbers(hours, "shortwave_radiation_w_m2", counts.get("shortwave_radiation_w_m2"))
    result["radiation_mj_m2"] = (
        format(sum(shortwave) * Decimal(3600) / Decimal(1_000_000), "f") if shortwave else None
    )
    return result


def _merge_weather(full, frozen):
    """Keep the frozen selection's own reading, and add fields it did not retain."""
    if not frozen:
        return full
    batch_fields = ("source", "source_version", "available_at")
    if not full or not frozen.get("source_version") or any(full.get(k) != frozen.get(k) for k in batch_fields):
        return {**frozen, "status": "partial", "reason": "该版仅留存部分逐时气象，缺少同批次的其余指标"}
    merged = {**full, **{key: value for key, value in frozen.items() if value is not None}}
    if full.get("hours") and frozen.get("hours"):
        # Both profiles have validated, sorted hours. Keep the frozen selection's readings.
        merged["hours"] = [{**current, **original} for current, original in
                           zip(full["hours"], frozen["hours"], strict=True)]
    return merged


def _completed_weather_weights(dsn, candidate, shutdown_users):
    """Fill a missing Guangdong portfolio mix from the roster's published profile cities."""
    from .reference_weather import reference_weights

    params = candidate.get("params") or {}
    excluded = tuple(sorted(set(shutdown_users) | set(params.get("zeroed_users", ()))))
    try:
        with market_store(candidate["market"])._read(dsn) as connection:
            result = reference_weights(
                connection, candidate["market"], candidate["portfolio"], candidate["scope"],
                date.fromisoformat(candidate["delivery_date"]), datetime.fromisoformat(candidate["cutoff"]),
                "roster_city_actuals", pinned=candidate, shutdown_users=excluded,
            )
    except (ValueError, OSError, KeyError):
        return None
    weights = result.get("weights") or {}
    if result.get("weight_gap") or not weights.get("cities"):
        return None
    return result


def _uses_retrospective_roster(candidate, weights, available_at):
    """Only the roster may postdate the cutoff in an explicit frozen-roster replay."""
    roster = candidate.get("roster_evidence") or {}
    return (roster.get("retrospective") is True and roster.get("basis") == "frozen_version"
            and roster.get("roster_version") == candidate.get("roster_version") and bool(roster.get("roster_version"))
            and weights.get("basis") in {"roster_city_actuals", "portfolio_actuals"}
            and available_at == timestamp(roster.get("roster_known_at")))


def report_weather_days(dsn, candidate, *, review_users=None, observed_at=None, public_comparison=False, comparison_basis=None):
    """Keep forecast evidence at its original cutoff and review observations at the settlement revision."""
    from .reference_weather import frozen_weights, reference_comparison, reference_profiles

    if public_comparison:
        comparison_basis = "published_city_consumption"
    adapter = market_weather_weights(candidate["market"])
    if comparison_basis and comparison_basis not in adapter.MANUAL_WEIGHT_OPTIONS:
        raise ValueError("所选城市权重仅适用于广东市场")
    delivery = date.fromisoformat(candidate["delivery_date"])
    references = reference_dates(candidate, review_users)
    cutoff = datetime.fromisoformat(candidate["cutoff"])
    selection = None if comparison_basis else candidate.get("weather_selection")
    evidence = None if comparison_basis else frozen_weights(candidate)
    if evidence and evidence.get("shutdown_users"):
        # The ranking keeps its original weather, while the adopted day and its
        # references must both use the adjusted city mix.
        selection = None
    completion = None
    if (evidence is not None and not comparison_basis and evidence.get("weight_gap")
            and adapter.USES_PROFILE_RELEASES and candidate["scope"] == "roster"
            and (evidence.get("weights") or {}).get("basis", "portfolio_actuals") == "portfolio_actuals"):
        # The frozen portfolio mix lacked verified metering cities. Complete the
        # weather comparison from the roster's published profile cities instead.
        completed = _completed_weather_weights(dsn, candidate, evidence.get("shutdown_users", ()))
        if completed is not None:
            evidence = completed
            completion = {key: value for key, value in completed.items()
                          if key not in {"shutdown_users", "zeroed_users"}}
    target, profiles, observed, weights = None, [], None, {}
    retrospective_weight_at = None
    try:
        if evidence is not None:
            weights = evidence["weights"]
            available_at = timestamp(weights.get("available_at"))
            if (not evidence.get("weight_gap") and available_at and available_at > cutoff
                    and (completion is not None or _uses_retrospective_roster(candidate, weights, available_at))):
                retrospective_weight_at = available_at.isoformat()
            target, profiles = reference_profiles(candidate["market"], delivery, references, cutoff, evidence,
                                                  allow_late_weights=retrospective_weight_at is not None)
        elif not selection:
            basis = (comparison_basis or
                     (candidate.get("params") or {}).get("weight_basis") or "portfolio_actuals")
            data = reference_comparison(
                dsn, market=candidate["market"], portfolio=candidate["portfolio"], scope=candidate["scope"],
                delivery_date=delivery, cutoff=cutoff, reference_dates=references, weight_basis=basis,
            )
            target, profiles, weights = data["target"], data["references"], data["weights"]
            evidence = data
    except (ValueError, OSError, KeyError) as error:
        target = {"status": "missing", "reason": str(error)}
        profiles = [dict(target, date=day.isoformat()) for day in references]
    observed_cutoff = datetime.fromisoformat(observed_at) if observed_at else None
    observed_backfilled = False
    if observed_cutoff and evidence is not None:
        try:
            _, [observed] = reference_profiles(candidate["market"], None, [delivery], observed_cutoff, evidence,
                                               allow_late_weights=retrospective_weight_at is not None)
        except (ValueError, OSError, KeyError) as error:
            observed = {"status": "missing", "reason": str(error)}
        if (observed or {}).get("status") != "available":
            # A review is retrospective: fill the delivery-day observation that
            # reached the archive after the settlement revision did.
            try:
                _, [later] = reference_profiles(candidate["market"], None, [delivery],
                                                datetime.now(timezone.utc), evidence)
            except (ValueError, OSError, KeyError):
                later = None
            if (later or {}).get("status") == "available":
                observed = later
                observed_backfilled = True
    version = (selection or {}).get("weather_version") or weights.get("version")
    profiles_by_date = {p["date"]: p for p in profiles}

    def weather_for(day, profile):
        return _merge_weather(_daily_weather(profile, weights, version), report_weather(selection, day.isoformat()))

    target_day = weather_for(delivery, target)
    supplement_for = weather_comparison(candidate["market"]).archived_report_forecast
    if (supplement_for and evidence and not evidence.get("weight_gap") and weights.get("cities")
            and not any((target_day or {}).get(field) is not None for field, _ in _WEATHER_FIELDS)):
        supplement = supplement_for(delivery, cutoff, weights, allow_late_weights=retrospective_weight_at is not None)
        if supplement:
            target_day = _daily_weather(supplement, weights, version)
    return {"target": target_day, "observed": _daily_weather(observed, weights, version),
            "observed_cutoff": observed_at, "observed_backfilled": observed_backfilled,
            "weight_basis": weights.get("basis"),
            "weight_gap": evidence.get("weight_gap") if evidence else (selection or {}).get("reason"),
            "weight_evidence": completion, "retrospective_weight_at": retrospective_weight_at,
            "references": [{"date": day.isoformat(), "weather": weather_for(day, profiles_by_date.get(day.isoformat()))}
                           for day in references]}


def review_reference_curves(dsn, forecast, cohort, references):
    """Compare the same users on each selected day using the forecast's own settlement revision."""
    if not references:
        return []
    cutoff = datetime.fromisoformat(forecast["cutoff"])
    market = market_store(forecast["market"])
    scope_matches = all(u.get("meter_scope") == market.METER_SCOPE
                        for u in forecast["users"] if u["user_code"] in cohort)
    days = [date.fromisoformat(ref["date"]) for ref in references]
    coverage, _, _, curves, source = _load_comparison(dsn, forecast, cutoff, [], days,
                                                        cohort if scope_matches else set(), fixed=True)
    results = []
    for ref, day in zip(references, days, strict=True):
        reason = None
        if not cohort:
            reason = "暂无可比用户"
        elif not source or day >= cutoff.astimezone(LOCAL).date():
            reason = "预测截止前无法核验该参考日的结算快照"
        elif not scope_matches:
            reason = "参考日计量范围与本版预测不一致"
        elif day not in curves:
            reason = f"该参考日仅 {coverage[day]} / {len(cohort)} 户有完整实绩"
        hours = curves.get(day, [None] * 24)
        results.append({"date": ref["date"], "hours": hours, "total_mwh": exact_sum(hours), "reason": reason})
    return results


def build_report_context(dsn, candidate, *, review_user_codes=None, public_comparison=False, comparison_basis=None):
    delivery = date.fromisoformat(candidate["delivery_date"])
    cutoff = datetime.fromisoformat(candidate["cutoff"])
    previous_end = delivery.replace(day=1) - timedelta(days=1)
    first = previous_end.replace(day=1)
    # The published schedules apply nationwide.
    target_type = known_day_type(delivery, cutoff) or candidate.get("day_type")
    calendar_days = [first + timedelta(days=i) for i in range(previous_end.day)]
    month_days = [d for d in calendar_days if target_type and known_day_type(d, cutoff) == target_type]
    fixed = review_user_codes is not None
    review_users = set(review_user_codes) if fixed else None
    weather = report_weather_days(dsn, candidate, review_users=review_users, public_comparison=public_comparison, comparison_basis=comparison_basis)
    reference_weather = {date.fromisoformat(row["date"]): row["weather"] for row in weather["references"]}
    refs = list(reference_weather)

    expected = len(candidate["users"])
    meter_scope = (candidate.get("input") or {}).get("meter_scope") or market_store(candidate["market"]).METER_SCOPE
    load_field = "final" if fixed and candidate.get("adoption_id") else "values"
    users = {row["user_code"]: row[load_field] for row in candidate["users"]
             if (not fixed or row["user_code"] in review_users) and row.get("meter_scope") == meter_scope
             and len(row[load_field]) == 24 and all(v is not None and Decimal(v).is_finite() for v in row[load_field])}
    coverage, common, month, curves, source = _load_comparison(
        dsn, candidate, cutoff, month_days, refs, set(users), fixed=fixed)
    roster = candidate["scope"] == "roster"
    missing = [d for d in month_days if d not in month] if fixed else [d for d in month_days if not coverage[d]]
    full = bool(common) and len(common) == expected and roster
    empty = [None] * 24
    forecast = [exact_sum(users[code][h] for code in common) for h in range(24)] if common else empty
    with localcontext(Context(prec=28)):
        means = ([format(Decimal(exact_sum(curves[d][h] for d in month)) / len(month), "f")
                  for h in range(24)] if month else empty)
    unavailable = None
    if not source:
        unavailable = "无法核对候选冻结的结算修订、快照及其截止时可用性"
    elif not expected:
        unavailable = "冻结范围为空"
    elif fixed and not users:
        unavailable = "该预测版本没有计量口径一致且全天预测完整的用户"
    elif not users:
        unavailable = "冻结范围内没有完整 24 段模型且计量口径相同的用户"
    previous_gap = unavailable
    if not month and not previous_gap:
        if not target_type:
            previous_gap = "预测截止时缺少交付日的日型日历"
        elif not month_days:
            previous_gap = "前一个自然月没有可核验的同日型日期"
        elif fixed:
            previous_gap = "上月同日型实绩未完整覆盖本次复盘的固定可比用户"
        elif len(missing) == len(month_days):
            previous_gap = "冻结修订内没有可比用户在上月同型日的完整实绩"
        else:
            previous_gap = "上月各有资料的同型日与参考日未匹配到固定可比用户"
    reference_days = []
    for day in refs:
        hours = curves.get(day)
        gap = unavailable
        if hours is None and not gap and fixed:
            gap = f"该参考日仅 {coverage[day]}/{len(common)} 个复盘可比用户有完整实绩"
        elif hours is None and not gap:
            gap = ("该日无可比用户的完整实绩" if not coverage[day] else "入选日期之间没有共同可比用户")
        reference_days.append({"date": day.isoformat(), "day_type": known_day_type(day, cutoff),
                               "hours": hours if hours is not None else empty, "total_mwh": exact_sum(hours or []),
                               "available_users": coverage[day], "covered_users": len(common) if hours else 0,
                               "expected_users": expected, "full_group": bool(hours) and full,
                               "status": "available" if hours else "no_data", "reason": gap,
                               "weather": reference_weather[day]})
    return {
        "day_type": target_type, "expected_users": expected, "covered_users": len(common), "full_group": full,
        "scope": candidate["scope"], "snapshot_id": source, "settlement_revision": candidate["settlement_revision"],
        "coverage_basis": ("参考日固定在原版预测有完整分时量的用户。缺任一户完整参考日实绩时该日留空。"
                           if fixed else "只比较冻结范围内模型及参与对照日期均有完整 24 段的同一批用户。上月均值按有资料的同日型日期等权计算。"),
        "comparable_forecast_hours": forecast, "comparable_forecast_total_mwh": exact_sum(forecast),
        "previous_month": {"month": first.strftime("%Y-%m"), "day_type": target_type,
                           "dates": [d.isoformat() for d in month], "missing_dates": [d.isoformat() for d in missing],
                           "expected_dates": [d.isoformat() for d in month_days],
                           "covered_users": len(common) if month else 0, "expected_users": expected,
                           "full_group": bool(month) and full, "hours": means, "total_mwh": exact_sum(means),
                           "status": "available" if month else "no_data", "reason": previous_gap},
        "reference_days": reference_days,
        "weather": weather["target"], "weather_weight_basis": weather["weight_basis"],
        "retrospective_weight_at": weather["retrospective_weight_at"],
        "weather_weight_gap": weather["weight_gap"], "weight_evidence": weather.get("weight_evidence"),
    }
