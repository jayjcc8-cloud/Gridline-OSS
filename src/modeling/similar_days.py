"""Read-only diagnostics and historical replays on the shared selection window."""

from decimal import Decimal
from functools import cache
from itertools import combinations

from . import (
    predictability,
    similar_alignment,
    similar_base,
    similar_balance,
    similar_benefit,
    similar_calendar,
    similar_classified,
    similar_common_bias,
    similar_confidence,
    similar_consistency,
    similar_convergence,
    similar_correction,
    similar_direction,
    similar_extrapolate,
    similar_extreme,
    similar_factors,
    similar_grade,
    similar_local,
    similar_marginal,
    similar_need,
    similar_period,
    similar_profile,
    similar_redistribute,
    similar_remainder,
    similar_representative,
    similar_response,
    similar_revision,
    similar_robust,
    similar_runner_support,
    similar_spillover,
    similar_stability,
    similar_synthetic,
    similar_temperature,
    similar_users,
    similar_weather,
    similar_weather_grid,
)
from . import similar_decision as decision
from .load_patterns import DAY
from .similar_base import (
    BASE_VERSIONS, DISPLAY_NAME, LEGACY_VERSION, METHODS, MONTH_ABSENCE_RULE, VERSION, WINDOW,
    UnverifiedWeather, _load_window, eligible_dates, month_absent, predict, rank, recent_masses, with_absent,
)
from .similar_temperature import distance, temperature_index


# Existing replay scripts also import the baseline primitives from this module.
__all__ = [
    "BASE_VERSIONS", "DISPLAY_NAME", "LEGACY_VERSION", "METHODS", "MONTH_ABSENCE_RULE", "VERSION", "WINDOW",
    "UnverifiedWeather", "eligible_dates", "month_absent", "predict", "rank", "recent_masses", "with_absent",
    "build", "recommendation", "same_coverage_curves", "weekly_bands", "without_latest",
]


def same_coverage_curves(history, valid, issues, audit, choice):
    """Enumerate load-feasible shared choices for the unmodified baseline only.

    Hold the predicted accounts fixed, including any that later lack actuals.
    As in predict(), dates failing portfolio coverage can still fill individual gaps.
    """
    pool = sorted((row["day"] for row in audit["candidates"]), reverse=True)
    eligible = {row["day"] for row in audit["candidates"] if row.get("reason") != "负荷覆盖不足"}
    users = choice["predictions"].keys()
    counts = {u: len(days.intersection(pool)) for u, days in valid.items()}
    # Users present on every eligible date need no substitution. Aggregate once
    # per date so a large workday pool does not require hundreds of full forecasts.
    complete = [u for u in users if eligible <= valid[u]]
    partial = {u: valid[u] for u in users if not eligible <= valid[u]}
    direct = {d: [sum(hour) for hour in zip(*(history[u][d]["amounts"] for u in complete), strict=True)]
              if complete else [Decimal(0)]*24 for d in eligible}
    curves = {}
    for n in (1, 2):
        # Every missing sample can use any remaining valid date in the same pool.
        if {u for u, count in counts.items() if count >= n} != users:
            continue
        for refs in combinations(sorted(eligible, reverse=True), n):
            curve = [sum(hour)/n for hour in zip(*(direct[d] for d in refs), strict=True)]
            if partial:
                fills = predict(history, partial, issues, refs, pool)["predictions"]
                if fills.keys() != partial.keys():
                    raise ValueError("同名单候选曲线补选后覆盖不一致")
                curve = [base + sum(map(Decimal, hour)) for base, hour in
                         zip(curve, zip(*fills.values(), strict=True), strict=True)]
            curves[refs] = tuple(curve)
    return curves


def weekly_bands(users, history, valid, calendar, day, end, target, quarantine):
    return {u: predictability.weekly(
        {d: history[u][d]["amounts"] for d in sorted(valid[u]-quarantine) if d <= end},
        calendar, day, end, target)["band"] for u in users}


def without_latest(market, day, received, target, calendar, cities, history, issues, observed, issued):
    """Hide one calendar day of settlement only. Keep the delivery roster and weather vintage fixed."""
    limit = received-DAY
    valid, masses, quarantine, end = _load_window(market, cities, history, issues, limit)
    pool = eligible_dates(calendar, target, end, quarantine)
    audit = rank(day, limit, pool, masses, cities, valid, observed, issued)
    if not audit["choices"]:
        raise decision.NoReference("coverage", "遮挡后无覆盖充足的同日型参考日")
    choice = predict(history, valid, issues, audit["choices"]["similar"], pool)
    return choice, audit, end


def profile_trial(window, pack, *, classified_ranking=False, offset_check=False, amplitude=False,
                  period_risk=False, downside=False, extrapolate=False, remainder=False, spillover=False,
                  confidence=False, common_bias=False, redistribute=False):
    """Evaluate profile variants against a finished baseline, using its original input window."""
    common_bias = common_bias or redistribute
    spillover = spillover or confidence or common_bias
    remainder = remainder or spillover
    extrapolate = extrapolate or remainder
    downside = downside or extrapolate
    period_risk = period_risk or downside
    classified_ranking = classified_ranking or offset_check or amplitude or period_risk
    market, audit, choice = pack["market"], pack["audit"], pack["results"]["similar"]
    day, end = window.day, window.end
    history, valid, issues = window.history, window.valid, window.issues
    masses, calendar, target = window.masses, window.calendar, window.origin["target_kind"]
    cities, observed, issued = window.cities, window.observed, window.issued

    def select(refs):
        return window.forecast(refs, window.dates)

    trial = similar_profile.evaluate(
        day, end, audit, history, valid, masses, calendar, cities, observed, issued, choice, select)
    if classified_ranking:
        similar_classified.extend(trial, day, end, audit, history, valid, masses, calendar,
                                  observed, issued, choice, select,
                                  offset_check=offset_check, amplitude=amplitude)
        if period_risk:
            similar_period.extend(trial, end, audit, history, valid, choice)
        options = {}
        if downside and trial["status"] == "trial":
            rain = similar_extreme.archived_rain(market, window, audit["weights"])
            info = similar_extreme.assess(day, end, audit, observed, issued, rain)
            options = same_coverage_curves(history, valid, issues, audit, choice)
            similar_extreme.extend(trial, choice, info, options, select)
            if extrapolate:
                similar_extrapolate.extend(trial, day, end, audit, history, valid, calendar,
                                           observed, check_previous=remainder)
            if remainder:
                similar_remainder.extend(trial, end, audit, observed, options)
            if spillover:
                similar_spillover.extend(trial, end, options)
        if common_bias:
            similar_common_bias.extend(trial, day, end, target, calendar, history, valid,
                                       observed, audit, options)
        if redistribute:
            similar_redistribute.extend(trial, day, end, target, calendar, history, valid,
                                        masses, choice)
        if confidence:
            trial["confidence"] = similar_confidence.assess(
                day, end, audit, observed, options, choice, trial)
    return trial


def build(conn, market, portfolio, day, cutoff, *, personalized=False, marginal=False, collective=False,
          stability=False, robust=False, representative=False, local_distortion=False, bias_direction=False,
          synthetic_reference=False, reference_correction=False, correction_need=False, graded_correction=False,
          correction_revision=False, response_check=False, weather_errors=False, profile_ranking=False,
          classified_ranking=False, offset_check=False, amplitude=False, period_risk=False, downside=False,
          extrapolate=False, remainder=False, spillover=False, confidence=False, common_bias=False, redistribute=False,
          multifactor=False, operational=False, _pool_methods=(), _weekly_bands=False, _version=VERSION):
    if _version not in BASE_VERSIONS:
        raise ValueError("未知选日基准版本")
    graded_correction = graded_correction or correction_revision or response_check
    correction_need = correction_need or graded_correction
    reference_correction = reference_correction or correction_need
    local_distortion = local_distortion or bias_direction or synthetic_reference or reference_correction
    representative = representative or local_distortion
    profile_ranking = any((profile_ranking, classified_ranking, offset_check, amplitude, period_risk, downside,
                           extrapolate, remainder, spillover, confidence, common_bias, redistribute))
    if (multifactor or _pool_methods) and (representative or _version != VERSION):
        raise ValueError("多因素对照仅接受当前版原始组合选日")
    if profile_ranking and (representative or _version != VERSION):
        raise ValueError("画像排序对照仅接受当前版原始组合选日")
    if representative and (personalized or marginal or collective or stability or robust or weather_errors):
        raise ValueError("代表性筛选须独立运行，其他试验尚未接入筛选后的候选池")
    window = similar_base.prepare(conn, market, portfolio, day, cutoff, operational=operational, version=_version)
    audit = window.ranking()
    history, valid, issues = window.history, window.valid, window.issues
    masses, quarantine, cities = window.masses, window.quarantine, window.cities
    calendar, target, dates = window.calendar, window.origin["target_kind"], window.dates
    observed, issued, received, end = window.observed, window.issued, window.received, window.end
    rerank = window.rerank
    blocked = {}

    def forecast(picks, pool):
        return window.forecast(picks, pool, blocked)

    def synthetic(original_dates):
        ordinary = [d for d, kind in calendar.items() if kind == "工" and 1 <= d.weekday() <= 4
                    and end-7*DAY < d <= end and d not in quarantine]
        return similar_synthetic.evaluate(day, end, target, calendar, history, valid, masses, quarantine,
                                          rerank(ordinary, issued)["candidates"], original_dates)

    def correction(screen):
        refs = screen["original_dates"]
        disputed = {u for row in screen["account_review"] if row["day"] in refs for u in row["users"]}
        disputed.update(u for row in screen["checks"] if row["day"] in refs for u in row.get("isolated_users", []))

        def estimate(weather):
            trial = similar_correction.evaluate(original, history, valid, quarantine, calendar, day, end,
                                                 cities, observed, weather, disputed)
            if not correction_need:
                return trial

            @cache
            def refit(excluded):
                return similar_correction._estimate(original, history, valid, quarantine | {excluded}, calendar,
                                                    day, end, cities, observed, weather, disputed)["blocks"]

            trial["necessity"] = similar_need.evaluate(trial, original, history, valid, quarantine, original_audit,
                                                       observed, weather, temperature_index, day, end, refit)
            if graded_correction:
                trial["graded"] = similar_grade.evaluate(trial, original, target, history, valid, refit)
            return trial

        trial = estimate(issued)
        if response_check:
            trial["response_check"] = similar_response.evaluate(trial, history, valid, quarantine, calendar,
                                                                cities, observed)
        if correction_revision:
            trial["revision_check"] = similar_revision.evaluate(market, day, cutoff, issued, trial, estimate)
        return trial

    if reference_correction:
        original_audit = audit
        original = forecast(audit["choices"]["similar"], dates)
    if representative:
        try:
            audit, report = similar_representative.screen(
                audit, received, history, valid, masses, observed, distance, quarantine, local_distortion=local_distortion)
        except decision.NoReference as exc:
            failure = exc.decision["representativeness"]
            if failure["failure_kind"] == "sparse":
                if synthetic_reference:
                    exc.decision["synthetic_reference"] = synthetic(audit["choices"]["similar"])
                if reference_correction:
                    exc.decision["reference_correction"] = correction(failure)
            raise
        if local_distortion:
            blocked = {r["day"]: set(r["isolated_users"]) for r in report["checks"] if "isolated_users" in r}
        dates = report["eligible_dates"]
    results = {k: forecast(picks, dates) for k, picks in audit["choices"].items()}
    pack = window.pack(market, portfolio, _version, audit, results)
    pack["load_comparisons"] = similar_consistency.comparisons(
        decision.ordered(audit["candidates"]), history, valid, masses)
    if multifactor or _pool_methods:
        window.pool(pack, methods=_pool_methods or (similar_convergence.PRIMARY,), max_gap_days=similar_convergence.LIMIT,
                    forecast=(lambda refs: forecast(refs, dates)) if multifactor else None)
    if profile_ranking:
        pack["profile_trial"] = profile_trial(
            window, pack, classified_ranking=classified_ranking, offset_check=offset_check, amplitude=amplitude,
            period_risk=period_risk, downside=downside, extrapolate=extrapolate, remainder=remainder,
            spillover=spillover, confidence=confidence, common_bias=common_bias, redistribute=redistribute)
    if _weekly_bands or (stability and _version == VERSION):
        # The ranking and replacements above never see these groups.
        groups = weekly_bands(results["similar"]["predictions"], history, valid, calendar,
                              day, end, target, quarantine)
        if _weekly_bands:
            pack["weekly_bands"] = groups
    if _version == VERSION and not representative:
        pack["forecast_update"], prior = similar_revision.selection(
            market, day, cutoff, issued, audit, results["similar"], dates, masses, rerank, forecast,
            explain_blocks=weather_errors)
        if prior is not None:
            results["previous_weather"] = prior
    if representative:
        pack["version"] = report["version"]
        report["coverage"] = similar_stability.coverage(results["similar"], history, valid, quarantine, day, received)
        pack["representativeness"] = report
    if local_distortion:
        pack["local_distortion"] = similar_local.evaluate(
            results["similar"], report["checks"], history, valid, quarantine, calendar, day, end, audit)
        pack["local_benefit"] = similar_benefit.evaluate(
            results["similar"], pack["local_distortion"], audit, history, valid, quarantine, end)
    if reference_correction:
        pack["reference_correction"] = correction(report)
    if synthetic_reference and target in ("一", "六", "日"):
        pack["synthetic_reference"] = synthetic(report["original_dates"])
    if bias_direction:
        def replay(past_day, past_cutoff):
            return build(conn, market, portfolio, past_day, past_cutoff, local_distortion=True)

        pack["bias_direction"] = similar_direction.evaluate(pack, history, valid, quarantine, calendar, replay)
    if weather_errors:
        @cache
        def weather_curve(refs):
            return forecast(refs, dates)["predictions"]

        base = results["similar"]
        pair = similar_temperature.pair_check(day, audit, observed, issued, base, weather_curve)
        pack["weather_errors"] = similar_weather.evaluate(market, day, cutoff, base, dates, masses,
                                                          issued, audit, rerank, forecast)
        pack["weather_errors"]["block_grid"] = similar_weather_grid.preview(
            day, audit, observed, issued, base, weather_curve)
        pack["weather_errors"]["pair_check"] = pair
    if stability:
        pack["stability"] = similar_stability.evaluate(results["similar"], day, dates, masses, issued, rerank, forecast)
        pack["stability"]["coverage"] = similar_stability.coverage(
            results["similar"], history, valid, quarantine, day, received)
        if _version == VERSION:
            choice = results["similar"]
            comparison = similar_stability.cross_week(audit, choice, history, valid, masses)
            balance, direction = similar_balance.diagnostic(
                choice, masses, groups, history, valid, calendar, end, target, day, cities, observed, issued)
            _, frozen = direction
            alignment = similar_alignment.evaluate(choice, comparison, groups, history, valid, end, frozen)
            trial = similar_balance.peer_trial(choice, comparison, groups, history, valid, end, direction=direction)
            agreement = trial.pop("agreement")
            cap_check = trial.pop("cap_check")
            agreement["comparison_events"] = decision.comparison_events(pack["origin"], comparison, end)
            runner = similar_stability.runner_up(audit, choice, history, valid, end, curves=True)
            bounds = similar_stability.temperature_bounds(day, dates, issued, observed, audit, rerank)
            if bounds["status"] == "switch":
                alternative = forecast(bounds["reference_dates"], dates)
                bounds["impact"] = similar_stability.impact(choice, alternative, masses)
            transition = similar_temperature.evaluate(day, audit, observed, issued)
            if transition.get("changed"):
                alternative = forecast(transition["reference_dates"], dates)
                transition["impact"] = similar_stability.impact(choice, alternative, masses)
            pack["stability"]["temperature_change"] = transition
            pack["stability"]["recent_range"] = similar_stability.recent_range(
                choice, history, valid, calendar, day, end, groups)
            pack["stability"]["temperature_bounds"] = bounds
            pack["stability"]["sample_age"] = similar_stability.sample_age(
                choice, history, valid, dates, day, received)
            pack["stability"]["cross_week"] = comparison
            pack["stability"]["group_alignment"] = alignment
            pack["stability"]["runner_up"] = {k: v for k, v in runner.items()
                                              if k not in ("predictions", "version", "direct_users")}
            pack["stability"]["runner_support"] = similar_runner_support.evaluate(
                audit, choice, runner, history, valid, end, frozen)
            pack["stability"]["peer_cap_check"] = cap_check
            pack["stability"]["peer_balance"] = {k: v for k, v in trial.items() if k not in ("predictions", "bands")}
            pack["stability"]["candidate_range"] = similar_stability.candidate_range(
                same_coverage_curves(history, valid, issues, audit, choice), choice["reference_dates"])

            pack["stability"]["user_balance"] = balance
            pack["stability"]["direction_agreement"] = agreement
            pack["stability"]["calendar_stress"], _ = similar_calendar.stress(
                pack["origin"], end, dates, choice, audit, masses, lambda pool: rerank(pool, issued), forecast)

            def bands(users):
                return {u: groups[u] for u in users}

            try:
                prior, previous_audit, through = without_latest(
                    market, day, received, target, calendar, cities, history, issues, observed, issued)
            except decision.NoReference as exc:
                sensitivity = {"status": "unavailable", "reasons": [str(exc)]}
            else:
                sensitivity = similar_stability.settlement(
                    prior, results["similar"], previous_audit, audit, through, masses, bands)
            pack["stability"]["settlement"] = {"hidden_date": str(received), **sensitivity}
    if robust:
        pack["robust"] = similar_robust.evaluate(results["similar"], audit, day, dates, issued, rerank, forecast,
                                                 history, valid, masses)
    if personalized or marginal or collective:
        pack["personalized"] = similar_users.forecast(results["similar"], history, valid, quarantine, calendar,
                                                     day, end, cities, observed, issued)
    if marginal or collective:
        pack["marginal"] = similar_marginal.stress(results["similar"], pack["personalized"], audit,
                                                   history, valid, quarantine, end, collective=collective)
    return pack


def recommendation(pack):
    picked = pack["results"]["similar"]
    curves = picked["predictions"]
    private = ("results", "load_comparisons", "peer_trial", "runner_trial", "temperature_trial", "repeat_trial", "profile_trial", "factor_trial", "pool_trial")
    preview = {k: v for k, v in pack.items() if k not in private}
    if pack.get("version") == VERSION:
        preview["display_name"] = DISPLAY_NAME
    if "factor_trial" in pack:
        preview["multifactor"] = similar_factors.preview(pack["factor_trial"])
        if "pool_trial" in pack:
            preview["multifactor"]["reference_pool"] = similar_convergence.preview(pack["pool_trial"])
    if "profile_trial" in pack:
        preview["profile_ranking"] = similar_profile.summary(pack["profile_trial"])
    for key in ("robust", "local_distortion"):
        if key in pack:
            preview[key] = {k: v for k, v in pack[key].items() if k != "predictions"}
    absent = len(pack.get("month_absent", ()))
    explanation = decision.explain(dict(pack, members=pack["members"] - absent))
    covered = len(curves) + absent
    preview.update(decision=explanation, covered=covered, full=covered == pack["members"],
                   missing=picked["missing"], sample_fallbacks=picked["sample_fallbacks"])
    if explanation.get("action") == "manual_review":
        # The shadow trial remains scoreable internally, but cannot masquerade as an automatic choice.
        preview["audit"] = {**pack["audit"], "choices": {}}
        for row in explanation["candidates"]:
            row["proposed_weight"], row["weight"] = row["weight"], 0
        return {**preview, "proposed_dates": picked["reference_dates"]}
    hours = [str(sum(map(Decimal, col))) for col in zip(*curves.values(), strict=True)]
    return {**preview, "reference_dates": picked["reference_dates"], "subtotal_hours": hours}
