"""Estimate as-of errors of the rest of the portfolio without counting a disputed account twice."""

from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, localcontext
from statistics import median

from ..markets import LOCAL, SettlementRevisionNotFound, SettlementSemanticsUnavailable
from ..portfolio.rosters import NoRosterBaseline
from . import portfolio_guard, similar_benefit, similar_decision, similar_marginal
from .load_patterns import DAY, LOOKBACK, MIN_DAYS
from .settlement_clock import NoReceipt

VERSION = "portfolio_direction_v1"
MAX_DAYS = 8


def _hour(values):
    high = sum(v > 0 for v in values)
    low = sum(v < 0 for v in values)
    n = len(values)
    # Require the signed total to survive removal of the most influential day.
    direction = "unknown"
    if 4*high >= 3*n and sum(values)-max(values) > 0:
        direction = "high"
    elif 4*low >= 3*n and sum(values)-min(values) < 0:
        direction = "low"
    return {"direction": direction, "high": high, "low": low, "median_mwh": str(median(values))}


def summarize(base, pairs, references=None):
    if not base:
        return {"fallback": "no_remaining_users", "core_users": 0, "dates": [], "hours": []}
    coverage = portfolio_guard.coverage(pairs, base)
    users = coverage.pop("core")
    result = {**coverage, "core_users": len(users), "hours": []}
    if not coverage["fallback"]:
        daily = []
        for d in coverage["dates"]:
            errors = [similar_marginal._diff(*map(similar_marginal._curve, pairs[d][u])) for u in users]
            daily.append(similar_marginal._sum(errors))
        result["hours"] = [_hour(col) for col in zip(*daily, strict=True)]
        if references is not None:
            # Multiple delivery dates can reuse exactly the same shared curve.
            groups = defaultdict(list)
            for d, errors in zip(coverage["dates"], daily, strict=True):
                groups[tuple(sorted(references[d]))].append(errors)
            result["reference_sets"] = len(groups)
            if len(groups) >= MIN_DAYS:
                curves = [[median(col) for col in zip(*rows, strict=True)] for rows in groups.values()]
                result["grouped_hours"] = [_hour(col) for col in zip(*curves, strict=True)]
    return result


def consensus(replayed, recent, gap):
    conflicts, hours = [], []
    def direction(rows, i):
        return rows[i]["direction"] if rows else "unknown"

    for i in range(24):
        old = direction(replayed["hours"], i)
        current = direction(recent["hours"], i)
        grouped = direction(replayed.get("grouped_hours"), i)
        if old != current and "unknown" not in (old, current):
            conflicts.append(i)
        agreed = gap <= similar_decision.MAX_GAP_DAYS and old == grouped == current != "unknown"
        hours.append({"direction": old if agreed else "unknown",
                      "median_mwh": replayed["hours"][i]["median_mwh"] if agreed else None})
    count = sum(h["direction"] != "unknown" for h in hours)
    return {"hours": hours, "conflict_hours": conflicts, "supported_hours": count,
            "message": f"{count} 个小时方向得到共同支持，{len(conflicts)} 个小时历史回放与近期负荷对照冲突"}



def _impact(signal, choice, local, history):
    if not local["adjusted"] or not signal["hours"]:
        return None
    u, = local["adjusted"]
    row = local["users"][u]
    equal = similar_marginal._curve(choice["predictions"][u])
    refs = choice["reference_dates"]
    single = refs[0 if row["direction"] == 1 else 1]
    alternatives = {"tilt": similar_marginal._curve(local["predictions"][u]),
                    "single": history[u][single]["amounts"]}
    # Unknown hours remain unbounded in sign. Their maximum possible loss change is |delta|.
    rest = [Decimal(h["median_mwh"]) if h["direction"] != "unknown" else None for h in signal["hours"]]
    result = {}
    for key, curve in alternatives.items():
        move = similar_marginal._diff(curve, equal)
        unknown = sum(abs(v) for i, v in enumerate(move) if rest[i] is None)
        known_move = [v if rest[i] is not None else Decimal(0) for i, v in enumerate(move)]
        changes = []
        for check in row["checks"]:
            actual = history[u][date.fromisoformat(check["day"])]["amounts"]
            effect = similar_benefit.effects(similar_marginal._diff(equal, actual),
                                             [x if x is not None else 0 for x in rest], known_move)
            changes.append(Decimal(effect["portfolio_mwh"]))
        lower, upper = min(changes)-unknown, max(changes)+unknown
        result[key] = {"lower_mwh": str(lower), "upper_mwh": str(upper), "unknown_bound_mwh": str(unknown),
                       "signal": "helps" if upper < 0 else "hurts" if lower > 0 else "unknown"}
    return result


def evaluate(pack, history, valid, quarantine, calendar, replay):
    origin, local = pack["origin"], pack["local_distortion"]
    choice = pack["results"]["similar"]
    cutoff = datetime.fromisoformat(origin["cutoff"]).astimezone(LOCAL)
    end, day = similar_decision.load_end(pack), date.fromisoformat(origin["day"])
    lead = day-cutoff.date()
    lag = (cutoff.date()-end).days
    excluded = set(local["users"]) | set(choice["sample_fallbacks"])
    base = {u: y for u, y in choice["predictions"].items() if u not in excluded}
    prior, recent, log, references = {}, {}, [], {}
    for i in range(LOOKBACK):
        if len(prior) >= MAX_DAYS:
            break
        d = end-i*DAY
        if calendar.get(d) != origin["target_kind"]:
            continue
        past_cutoff = datetime.combine(d-lead, cutoff.timetz())
        record = {"day": str(d), "cutoff": past_cutoff.isoformat()}
        log.append(record)
        if d in quarantine or d in choice["reference_dates"]:
            record["skip"] = "quarantined" if d in quarantine else "current_reference"
            continue
        actual = {u: history[u][d]["amounts"] for u in base if d in valid[u]
                  and history[u][d].get("source_record_status", "VALID") == "VALID"
                  and not history[u][d].get("sample_changes")}
        if not actual or len(actual) < similar_decision.MIN_SHARE*len(base):
            record["skip"] = "thin_actuals"
            continue
        if len(recent) < MAX_DAYS:
            recent[str(d)] = {u: (base[u], y) for u, y in actual.items()}
        try:
            old = replay(d, past_cutoff)
        except (NoReceipt, SettlementRevisionNotFound):
            record["skip"] = "no_receipt"
            continue
        except SettlementSemanticsUnavailable:
            record["skip"] = "unconfirmed_semantics"
            continue
        except NoRosterBaseline:
            record["skip"] = "no_roster"
            continue
        except similar_decision.NoReference:
            record["skip"] = "no_reference"
            continue
        stamp = old["origin"]
        if (old["market"] != pack["market"] or old["portfolio"] != pack["portfolio"]
                or old["version"] != pack["version"] or stamp["day"] != str(d)
                or datetime.fromisoformat(stamp["cutoff"]) != past_cutoff or not past_cutoff < cutoff
                or stamp["target_kind"] != origin["target_kind"]
                or date.fromisoformat(stamp["last"]) >= past_cutoff.date()):
            raise ValueError("偏差回放的市场、名单归属、版本、时点或日型不符")
        old_lag = (past_cutoff.date()-similar_decision.load_end(old)).days
        record.update(lag=old_lag, revision=stamp["input_revision"], roster_version=stamp["roster_version"])
        if abs(old_lag-lag) > 1:
            record["skip"] = "lag_mismatch"
            continue
        picked = old["results"]["similar"]
        pairs = {u: (picked["predictions"][u], y) for u, y in actual.items()
                 if u in picked["predictions"] and u not in picked["sample_fallbacks"]}
        if len(pairs) < similar_decision.MIN_SHARE*len(base):
            record["skip"] = "thin_pairs"
            continue
        record["reference_dates"] = references[str(d)] = list(map(str, picked["reference_dates"]))
        prior[str(d)] = pairs
    with localcontext() as ctx:
        ctx.prec = 60
        replayed = summarize(base, prior, references)
        proxy = summarize(base, recent)
        combined = consensus(replayed, proxy, (day-end).days)
        for signal in (replayed, proxy, combined):
            signal["impact"] = _impact(signal, choice, local, history)
    return {"version": VERSION, "lead_days": lead.days, "settlement_lag_days": lag,
            "excluded_accounts": sorted(local["users"]), "remaining_users": len(base),
            "history": log, "replayed": replayed, "recent_comparison": proxy, "consensus": combined}
