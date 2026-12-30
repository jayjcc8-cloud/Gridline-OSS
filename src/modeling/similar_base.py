"""As-of inputs and fixed shared-day calculation used by production and research."""

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from math import fsum

from ..forecast.reference_model import model_user
from ..markets import LOCAL
from ..markets.day_types import known_day_type
from ..markets.hainan import forecast_load, january, profile_roster
from ..markets.history import comparable_history, curve_issue, history_limits, observed_bounds, window_history
from ..portfolio.scope import sample_scope_issues
from . import pattern_inputs, preprocessing, similar_convergence, similar_factor_weather
from . import similar_decision as decision
from .load_patterns import DAY, group
from .similar_temperature import distance

LEGACY_VERSION = "portfolio_similar_days_v1"
VERSION = "portfolio_similar_days_v3"
DISPLAY_NAME = "全天相似日等权"
BASE_VERSIONS = (LEGACY_VERSION, "portfolio_similar_days_v2", VERSION)
WINDOW = 56
METHODS = ("recent", "temperature", "similar")


MONTH_ABSENCE_RULE = "delivery_month_absence_v1"


def month_absent(day, received, users, history, issues):
    """Use raw row presence, including partial days. The 56-day window covers the delivery month."""
    first = day.replace(day=1)
    if received < first:
        return []
    return sorted(u for u in users if u not in issues
                  and not any(first <= d <= received for d in history.get(u, {})))


def with_absent(curves, absent):
    """Restore roster coverage only after selection and portfolio allocation."""
    if curves.keys() & set(absent):
        raise ValueError("交付月无到件户不应参与选日或分配")
    return {**curves, **{code: ["0"] * 24 for code in absent}}


def rank(day, end, dates, masses, cities, usable, observed, issued):
    total = fsum(masses.values())
    weights = Counter()
    for u, value in masses.items():
        if cities[u] and value:
            weights[cities[u]] += value
    active = sorted(c for c in weights if day in issued.get(c, {}))
    supported = fsum(weights[c] for c in active)
    weather = total > 0 and supported >= decision.MIN_SHARE*total
    lag = weather and all(day-DAY in issued[c] for c in active)
    weights = {c: weights[c]/supported for c in active}
    rows = []
    for d in sorted(dates, reverse=True):
        covered = [u for u in cities if d in usable[u]]
        share = fsum(masses[u] for u in covered)/total if total else 0
        item = {"day": d, "age": (day-d).days, "covered": len(covered), "share": share}
        rows.append(item)
        if not covered or len(covered) < decision.MIN_SHARE*len(cities) or share < decision.MIN_SHARE:
            item["reason"] = "负荷覆盖不足"
            continue
        if not weather or not all(d in observed.get(c, {}) and (not lag or d-DAY in observed[c]) for c in active):
            item["reason"] = "气温资料不足"
            continue
        gaps = [fsum(w*distance(issued[c][day-i*DAY]["blocks"], observed[c][d-i*DAY])
                     for c, w in weights.items()) for i in range(1+int(lag))]
        thermal = decision.thermal(gaps[0], gaps[1] if lag else None)
        age = (end-d).days/decision.AGE_SCALE
        item.update(today=gaps[0], previous=gaps[1] if lag else None, age_penalty=age, score=thermal+age)
    ranking = decision.ordered(rows)
    recent = [v for v in rows if v.get("reason") != "负荷覆盖不足"]
    choices = {}
    if ranking:
        picks = decision.selected(ranking)
        choices = {"recent": [recent[0]["day"]],
                   "temperature": [min(ranking, key=lambda v: (v["today"], v["age"]))["day"]],
                   "similar": picks}
    elif recent:
        choices = {m: [recent[0]["day"]] for m in METHODS}
    return {"choices": choices, "candidates": rows, "weights": weights, "lag": lag,
            "weather_share": min(1., supported/total) if total else 0, "weather_used": bool(ranking)}


def predict(history, usable, issues, dates, alternatives, *, blocked=None):
    """Use the manual forecast's equal-weight calculation, never zero-fill uncovered customers."""
    curves, missing, fills = {}, {}, {}
    for u, valid in usable.items():
        count = sum(d not in valid for d in dates)
        extra = [d for d in alternatives if d in valid and d not in dates
                 and not (blocked and u in blocked.get(d, ()))][:count] if count else []
        row = model_user(u, None, issues.get(u), [*dates, *extra], history.get(u, {}), 24, len(dates), len(dates))
        if row["gap"]:
            missing[u] = row["gap"]
        else:
            curves[u] = row["values"]
            if extra:
                fills[u] = extra
    return {"reference_dates": dates, "sample_fallbacks": fills, "missing": missing, "predictions": curves}


def _load_window(market, users, history, issues, received, *, legacy=False):
    """Finish date-wide quarantine before computing any customer's weight or load age."""
    valid = {u: set() for u in users}
    quarantine = set()
    for u in users:
        for d, row in history.get(u, {}).items():
            if d > received or curve_issue(row, 24) or (legacy and u in issues):
                continue
            if preprocessing.export_error(market, d, row["amounts"]):
                quarantine.add(d)
            elif u not in issues:
                valid[u].add(d)
    end = received
    if not legacy:
        for dates in valid.values():
            dates.difference_update(quarantine)
        end = max((d for u, dates in valid.items() for d in dates
                   if history[u][d].get("source_record_status", "VALID") == "VALID"), default=None)
        if end is None:
            raise decision.NoReference("window", "隔离后没有完整实绩可确认负荷时点", quarantine=quarantine)
        if end < received:
            for u, dates in valid.items():
                valid[u] = {d for d in dates if d <= end}
    # A missing or quarantined tail must not make older samples eligible again.
    return valid, recent_masses(history, valid, received), quarantine, end


def recent_masses(history, valid, received):
    masses = {}
    for u, dates in valid.items():
        volume = [float(sum(map(abs, history[u][d]["amounts"]))) for d in dates if d > received-28*DAY]
        masses[u] = fsum(volume)/len(volume) if volume else 0.
    return masses


def eligible_dates(calendar, target, end, quarantine):
    """Keep individual fill dates even if portfolio coverage is too low for a shared pick."""
    return sorted((d for d, kind in calendar.items() if d <= end and kind == target and d not in quarantine),
                  reverse=True)


class UnverifiedWeather(ValueError):
    """A historical weather input cannot be established at the archived cutoff."""


def _weather(market, cities, day, cutoff, calendar, version):
    args = market, cities, day, cutoff, calendar, 1
    observed, issued = pattern_inputs.weather_window(*args, require_receipts=True)
    if version == VERSION:
        return observed, issued
    # Earlier packs retained the declared availability timestamp. Keep it for exact
    # reproduction only after checking the city, vintage and temperature inputs.
    previous, old = pattern_inputs.weather_window(*args)

    def inputs(forecasts):
        return {(c, d): (v["model"], v["source_version"], v["issued_at"], v["blocks"])
                for c, rows in forecasts.items() for d, v in rows.items()}

    if previous != observed or inputs(old) != inputs(issued):
        raise UnverifiedWeather("旧选日气象输入无法按当时本地到件记录复现，暂停验收")
    return previous, old


@dataclass(frozen=True)
class Window:
    day: date
    cutoff: datetime
    source: dict
    origin: dict
    history: dict
    valid: dict
    issues: dict
    masses: dict
    quarantine: set
    cities: dict
    calendar: dict
    received: date
    end: date
    observed: dict
    issued: dict
    dates: list
    absent: list | None

    def rerank(self, pool, weather):
        cities, masses = self.cities, self.masses
        if excluded := self.origin.get("ranking_excluded"):
            # Only mapped users with comparable history can support weather ranking.
            # Keep the 95% checks on that cohort and all users in forecast() and totals.
            eligible = cities.keys() - set(excluded)
            cities = {u: city for u, city in cities.items() if u in eligible}
            masses = {u: masses[u] for u in cities}
        return rank(self.day, self.received, pool, masses, cities, self.valid, self.observed, weather)

    def ranking(self):
        audit = self.rerank(self.dates, self.issued)
        if not audit["choices"]:
            raise decision.NoReference("coverage", "无覆盖充足的同日型参考日，保留人工复核",
                                       decision.explain_rows(audit, len(self.cities)), self.quarantine)
        return audit

    def forecast(self, picks, pool, blocked=None):
        return predict(self.history, self.valid, self.issues, picks, sorted(pool, reverse=True), blocked=blocked)

    def pack(self, market, portfolio, version, audit, results):
        forecasts = {c: list(self.issued[c].values()) for c in audit["weights"]}
        data = {"version": version, "market": market, "portfolio": portfolio, "unit": "MWh",
                "origin": self.origin, "members": len(self.cities), "quarantined_dates": sorted(self.quarantine),
                "forecasts": forecasts, "audit": audit, "results": results}
        if version != LEGACY_VERSION:
            data["load_through"] = str(self.end)
        if self.absent is not None:
            data["members"] += len(self.absent)
            data["month_absent"] = self.absent
            data["roster_rule"] = MONTH_ABSENCE_RULE
        return data

    def pool(self, pack, *, max_gap_days, methods=(similar_convergence.PRIMARY,), forecast=None):
        audit = pack["audit"]
        target_weather, past = {}, {}
        if audit["weather_used"] and len(decision.ordered(audit["candidates"])) >= 2:
            target_weather, past = similar_factor_weather.as_of(pack["market"], self, audit["weights"])
        calendar = (january.weekend_calendar(self.calendar)
                    if self.origin.get("reference_kind") == january.WEEKEND else self.calendar)
        pack["factor_trial"], pack["pool_trial"] = similar_convergence.from_v3(
            self.day, self.end, audit, self.history, self.valid, self.masses, calendar,
            target_weather, past, pack["results"]["similar"], forecast=forecast,
            methods=methods, max_gap_days=max_gap_days)


def prepare(conn, market, portfolio, day, cutoff, *, operational, version, pinned_batches=None, inputs=None,
            gd_metering=None):
    if cutoff.utcoffset() is None or cutoff > datetime.now(LOCAL) or cutoff.astimezone(LOCAL).date() >= day:
        raise ValueError("选日须使用交付日前已到达的资料截止时间")
    start = day-WINDOW*DAY
    if pinned_batches is not None:
        if market != "hainan" or not operational:
            raise ValueError("冻结逐户批次仅用于海南业务预测复算")
        forecast_load.validate_selection(pinned_batches, start, cutoff.astimezone(LOCAL).date()-DAY)
    if inputs is None:
        source, roster = pattern_inputs._inputs(conn, market, portfolio, day, cutoff, None)
    else:
        source, roster = inputs
        if ((roster["market"], roster["portfolio"], roster["delivery_date"]) != (market, portfolio, str(day))
                or datetime.fromisoformat(roster["cutoff"]) != cutoff
                or datetime.fromisoformat(source["available_at"]) > cutoff):
            raise ValueError("已解析的结算或名单与本次预测市场、业务盘、交付日或截止不一致")
    if source["unit"] != "MWh" or source.get("interval_semantics", "HOUR_STARTING") != "HOUR_STARTING" or not roster["members"]:
        raise ValueError("自动选日需要有效交付名单与小时起始 MWh 结算资料")
    target = known_day_type(day, cutoff)
    contracts = operational and profile_roster.contract_roster(roster)
    if gd_metering is not None and (market != "guangdong" or not operational):
        raise ValueError("变损仅用于广东业务预测")
    holiday = (contracts and january.new_year(day, target)) or (gd_metering is not None and group(target) == "法")
    if group(target) in (None, "法") and not holiday:
        raise decision.NoReference("calendar", "日历未核或缺少独立可比假期，保留人工复核")
    revision = source["revision"]
    before = cutoff.astimezone(LOCAL).date()
    if gd_metering is not None:
        before -= 3*DAY  # observed_bounds is exclusive. All horizons share issue date minus four.
    received = observed_bounds(conn, market, before, revision)["last"]
    # Even an empty archived selection is final. A late import can have an older fetched_at.
    batches = pinned_batches
    if batches is None and operational and market == "hainan":
        batches = forecast_load.batches(conn, start, cutoff, revision)
    if batches:
        received = max(received or date.min, date.fromisoformat(max(batches)))
    if not received or received < start or received >= cutoff.astimezone(LOCAL).date():
        raise decision.NoReference("window", "选日窗口内没有可用的已结束结算日")
    calendar = {start+i*DAY: known_day_type(start+i*DAY, cutoff) for i in range((received-start).days+1)}
    issues = sample_scope_issues(roster, source["meter_scope"])
    release, directory = pattern_inputs._directory(conn, market, source, cutoff, roster)
    cities = {u: directory.get(u, (None,)*3)[2] for u in sorted(roster["members"])}
    history = window_history(conn, start, received, revision, cutoff, list(cities), market=market)
    if batches:
        forecast_load.apply(history, forecast_load.readings(conn, batches, cutoff, list(cities)))
    limits = history_limits(roster)
    history = comparable_history(history, limits)
    absent = month_absent(day, received, cities, history, issues) if operational else []
    if gd_metering is not None:
        gd_metering.restore(conn, day, cutoff, revision, received, history, cities)
        # Without an observed history, missing readings are never a measured zero.
        if absent:
            from ..markets.history import observed_users
            observed_codes = set(observed_users(conn, market, source["date_from"], received, revision))
            absent = [u for u in absent if u in observed_codes]
    if contracts and absent:
        # In the first month of a new term there is no evidence that a missing
        # user stopped consuming. Keep them eligible for history or a documented proxy.
        profiles = profile_roster.active_profiles(roster)
        absent = [u for u in absent if u not in limits and history.get(u)
                  and profiles[u]["valid_from"] < str(day.replace(day=1))]
    for code in absent:
        del cities[code]
    valid, masses, quarantine, end = _load_window(market, cities, history, issues, received, legacy=version == LEGACY_VERSION)
    dates = (eligible_dates(january.weekend_calendar(calendar), january.WEEKEND, end, quarantine)
             if holiday else eligible_dates(calendar, target, end, quarantine))
    observed, issued = _weather(market, cities, day, cutoff, calendar, version)

    origin = {"day": str(day), "cutoff": cutoff.isoformat(), "target_kind": target, "last": str(received),
              "input_revision": revision, "snapshot_id": source["snapshot_id"],
              "roster_version": roster["roster_version"], "profile_release": release}
    if batches:
        origin["user_hourly_batches"] = batches
    if limits:
        origin["history_start"] = {code: first and str(first) for code, first in limits.items()}
    if contracts:
        excluded = sorted(u for u, usable in valid.items() if not cities[u] or len(usable.intersection(dates)) < 2)
        if excluded:
            origin["ranking_excluded"] = excluded
    if holiday:
        origin["reference_kind"] = january.WEEKEND
    return Window(day, cutoff, source, origin, history, valid, issues, masses, quarantine, cities, calendar,
                  received, end, observed, issued, dates, absent if operational else None)


def operational(conn, market, portfolio, day, cutoff, *, max_gap_days, pinned_batches=None, inputs=None):
    """Compute only the adopted pool. No alternative predictions or revision experiments."""
    window = prepare(conn, market, portfolio, day, cutoff, operational=True, version=VERSION,
                     pinned_batches=pinned_batches, inputs=inputs)
    return operational_pack(window, market, portfolio, max_gap_days=max_gap_days), window


def operational_pack(window, market, portfolio, *, max_gap_days):
    """Use the same selection, weighting and fallback rules on a resolved window."""
    audit = window.ranking()
    choice = window.forecast(audit["choices"]["similar"], window.dates)
    pack = window.pack(market, portfolio, VERSION, audit, {"similar": choice})
    window.pool(pack, max_gap_days=max_gap_days)
    return pack
