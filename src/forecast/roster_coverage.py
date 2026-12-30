"""Reconcile the selected settlement user-days with a frozen delivery roster."""

from ..markets.history import curve_issue
from ..portfolio.rosters import member_scope_issue


def reconcile(roster, days=(), history=None, *, revision=None, meter_scope=None, period_count=24):
    names = {}
    for relation in roster["relations"]:
        aliases = (relation.get("profile") or {}).get("source_names") or []
        if aliases:
            names[relation["user_code"]] = " / ".join(aliases)
    members = roster["members"]
    result = {key: roster[key] for key in ("market", "portfolio", "delivery_date", "cutoff", "baseline_id",
                                            "baseline_date", "roster_version")}
    result.update(members=members, names=names, settlement_revision=None, days=[], excluded={}, gaps={})
    if not days:
        return result
    result["settlement_revision"] = revision
    outside = history.keys() - set(members)
    result["excluded"] = {code: sorted(day.isoformat() for day in history[code]) for code in sorted(outside)}
    for day in days:
        covered = 0
        for code in members:
            reason = member_scope_issue(roster, code, meter_scope) or curve_issue(
                history.get(code, {}).get(day), period_count,
            )
            if reason:
                result["gaps"].setdefault(code, {})[day.isoformat()] = reason
            else:
                covered += 1
        result["days"].append({"date": day.isoformat(), "covered": covered, "missing": len(members) - covered,
                               "excluded": sum(day in history[code] for code in outside)})
    return result
