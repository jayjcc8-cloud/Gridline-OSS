"""Compare actual forecast vintages with the original dates and all non-weather inputs frozen."""

from datetime import datetime, timedelta
from decimal import Decimal, localcontext

from . import pattern_inputs, similar_stability, synchrony

VERSION = "shared_correction_revision_v1"


def _moves(block, grade):
    scale = Decimal(grade["scale"])
    return {u: sum(map(Decimal, item["delta_mwh"]))*scale for u, item in block["users"].items()}


def compare(current, previous):
    """A user's six hourly adjustments have one sign by construction in similar_correction."""
    rows = []
    with localcontext() as ctx:
        ctx.prec = 60
        for block, grade, prior, old in zip(current["blocks"], current["graded"]["blocks"],
                                             previous["blocks"], previous["graded"]["blocks"], strict=True):
            if len({r["start"] for r in (block, grade, prior, old)}) != 1:
                raise ValueError("预报更新前后的时段不一致")
            now, past = _moves(block, grade), _moves(prior, old)
            vote, before = synchrony.vote(now.values()), synchrony.vote(past.values())
            added = sum(v != 0 and not past.get(u) for u, v in now.items())
            flipped = sum(v*past.get(u, 0) < 0 for u, v in now.items())
            removed = sum(v != 0 and not now.get(u) for u, v in past.items())
            gross = sum(map(abs, now.values()), Decimal(0))
            prior_gross = sum(map(abs, past.values()), Decimal(0))
            same = [u for u, v in now.items() if v*past.get(u, 0) > 0]
            aligned = sum((abs(now[u]) for u in same), Decimal(0))
            retained = sum((min(abs(now[u]), abs(past[u])) for u in same), Decimal(0))
            if not vote["vote"]:
                state = "withdrawn" if before["vote"] else "not_collective"
            elif not before["vote"]:
                state = "new_collective"
            elif Decimal(vote["net"])*Decimal(before["net"]) < 0:
                state = "reversed"
            elif 2*aligned <= gross:
                state = "turnover"
            else:
                state = "continued"
            rows.append({"start": block["start"], "state": state, "previous": before, "current": vote,
                         "previous_basis": old["basis"], "previous_scale": old["scale"],
                         "current_basis": grade["basis"], "current_scale": grade["scale"],
                         "added": added, "flipped": flipped, "removed": removed,
                         "previous_gross_mwh": str(prior_gross), "gross_mwh": str(gross),
                         "continued_mwh": str(aligned), "retained_mwh": str(retained),
                         "flagged": state in ("new_collective", "reversed", "turnover")})
    return rows


def _previous(market, day, cutoff, issued, cities, *, include_unchanged=False):
    """Prior complete target-day vintage for exactly the cities being compared."""
    report = {"status": "unavailable"}
    keys = ("model", "source_version", "issued_at", "available_at")
    sources = {tuple(issued[c][day].get(key) for key in keys) for c in cities}
    if len(sources) != 1 or None in next(iter(sources)):
        return {**report, "message": "当前目标日缺少统一预报批次，无法比较更新风险"}, None
    current = dict(zip(keys, sources.pop(), strict=True))
    arrived = datetime.fromisoformat(current["available_at"])
    if not datetime.fromisoformat(current["issued_at"]) <= arrived <= cutoff:
        raise ValueError("当前预报时间越界")
    report.update(current_source=current, cities=len(cities))
    archive = pattern_inputs.weather_directory(market)
    limit = arrived-timedelta(microseconds=1)
    _, older = pattern_inputs._temperatures(
        archive/"weather_forecasts.csv.gz", {day}, limit, cities,
        forecast=True, complete_batch=True, day_cutoffs={day: limit})
    if any(day not in older.get(c, {}) for c in cities):
        return {**report, "message": "上一批完整预报缺失，不能据此判断稳定性"}, None
    source = older[min(cities)][day]
    if not datetime.fromisoformat(source["issued_at"]) <= datetime.fromisoformat(source["available_at"]) < arrived:
        raise ValueError("对照预报时间越界")
    report["previous_source"] = {k: source[k] for k in keys}
    if source["model"] != current["model"]:
        return {**report, "message": "相邻预报批次的模式不同，不能分离更新影响"}, None
    changed = sum(older[c][day]["blocks"] != issued[c][day]["blocks"] for c in cities)
    report["changed_cities"] = changed
    if not changed:
        report.update(status="unchanged", message="两批分时温度一致，未检验预报变动风险")
        if not include_unchanged:
            return report, None
    weather = {c: {**records, day: older[c][day]} if c in cities else records for c, records in issued.items()}
    return report, weather


def block_switches(before, after, select, old_dates, new_dates):
    """Replace one six-hour period across all cities, then replace just the other three."""
    def mixed(first, rest, index):
        return select({c: [first[c][j] if j == index else rest[c][j] for j in range(4)] for c in before})

    switches = []
    for i in range(4):
        alone = mixed(after, before, i)
        without = mixed(before, after, i)
        switches.append({"start": 6*i, "alone_dates": alone, "without_dates": without,
                         "changes_before": set(alone) != set(old_dates), "changes_after": set(without) != set(new_dates)})
    return switches


def _picks(audit, dates, weather, rerank):
    ranked = rerank(dates, weather)
    if not ranked["weather_used"] or ranked["weights"] != audit["weights"] or ranked["lag"] != audit["lag"]:
        raise ValueError("前后预报对照的城市权重或前日温度口径不一致")
    return ranked["choices"]["similar"]


def _sequence(market, day, update, weather, audit, base, before, dates, masses, rerank, forecast):
    """Compare three successive forecasts, keeping all non-target inputs at the current cutoff."""
    current, previous = update["current_source"], update["previous_source"]
    result = {"status": "insufficient"}
    if datetime.fromisoformat(previous["issued_at"]) >= datetime.fromisoformat(current["issued_at"]):
        return {**result, "message": "前两份预报起报时间重复或倒序"}
    boundary = datetime.fromisoformat(previous["available_at"])
    older, initial = _previous(market, day, boundary, weather, set(audit["weights"]), include_unchanged=True)
    if initial is None:
        return {**result, "message": older["message"]}
    first = older["previous_source"]
    if datetime.fromisoformat(first["issued_at"]) >= datetime.fromisoformat(previous["issued_at"]):
        return {**result, "message": "更早预报起报时间重复或倒序"}

    oldest = _picks(audit, dates, initial, rerank)
    middle, latest = before["reference_dates"], base["reference_dates"]
    a, b, c = map(set, (oldest, middle, latest))
    if a == b:
        pattern = "same" if b == c else "new_switch"
    elif b == c:
        pattern = "retained"
    else:
        pattern = "returned" if a == c else "three_choices"
    # The latest transition is already in forecast_update. Preserve evidence of an earlier switch.
    prior = {}
    if a != b:
        choice = base if a == c else forecast(oldest, dates)
        prior["earlier_impact"] = similar_stability.impact(choice, before, masses)
    return {"status": "compared", "pattern": pattern,
            "temperature_changes": int(bool(older["changed_cities"])) + int(bool(update["changed_cities"])),
            "batches": [{"source": src, "reference_dates": refs} for src, refs in
                        ((first, oldest), (previous, middle), (current, latest))], **prior}


def selection(market, day, cutoff, issued, audit, base, dates, masses, rerank, forecast, *, explain_blocks=False):
    """Hold the lag and portfolio fixed. Report deltas from the older forecast to today's pick."""
    if not audit["weather_used"]:
        return {"status": "unavailable", "message": "当前未按天气评分"}, None
    report, weather = _previous(market, day, cutoff, issued, set(audit["weights"]), include_unchanged=explain_blocks)
    if weather is None:
        return report, None
    refs = _picks(audit, dates, weather, rerank)
    changed = set(refs) != set(base["reference_dates"])
    # A reversal of two equally weighted dates keeps the curve but changes their reported order.
    before = forecast(refs, dates) if changed else {**base, "reference_dates": refs}
    if explain_blocks:
        report["sequence"] = _sequence(market, day, report, weather, audit, base, before, dates, masses,
                                       rerank, forecast)
        if report["status"] == "unchanged":
            return report, None

        def select(blocks):
            mixed = dict(issued)
            for c, values in blocks.items():
                mixed[c] = {**issued[c], day: {**issued[c][day], "blocks": values}}
            return rerank(dates, mixed)["choices"]["similar"]

        old, new = ({c: data[c][day]["blocks"] for c in audit["weights"]} for data in (weather, issued))
        report["block_switches"] = block_switches(old, new, select, refs, base["reference_dates"])
    impact = similar_stability.impact(before, base, masses)
    delta = list(map(Decimal, impact["hourly_change_mwh"]))
    report.update(status=impact["status"], previous_dates=refs, changed=changed, impact=impact,
                  hours_up=sum(v > 0 for v in delta), hours_down=sum(v < 0 for v in delta),
                  message="仅更新目标日预报，差额为当前方案减上批预报重算方案")
    return report, before if changed else None


def evaluate(market, day, cutoff, issued, trial, estimate):
    report = {"version": VERSION, "action": "manual_review", "status": "unavailable", "blocks": []}
    if trial["graded"]["status"] != "trial":
        return {**report, "message": trial["graded"]["message"]}
    cities = {c for c, records in issued.items() if day in records}
    update, weather = _previous(market, day, cutoff, issued, cities)
    report.update(update)
    if weather is None:
        return report
    previous = estimate(weather)
    return {**report, "status": "trial", "blocks": compare(trial, previous),
            "message": "仅替换目标日预报，固定当前原选日。集体调整新增、反向或同向延续电量不超过一半时提示复核"}
