"""Check the historical load direction of a collective move without changing the forecast."""

from decimal import Decimal, localcontext
from math import fsum

from . import adaptive, similar_revision, synchrony

VERSION = "shared_thermal_response_v1"
MIN_PAIRS = 2
MIN_CHANGE_C = 1
MAX_MIDPOINT_GAP_C = 3


def _matches(row, x, y, sign):
    """Orient a historical pair from the reference climate toward the forecast climate."""
    reference = fsum(row["reference_c"])/len(row["reference_c"])
    target = row["target_c"]
    if sign*(target-reference) <= 0 or sign*(y-x) < MIN_CHANGE_C:
        return False
    return abs(x+y-reference-target) <= 2*MAX_MIDPOINT_GAP_C


def _select(pairs, block, moves, sign, history, valid, cities, observed):
    # Select dates and a fixed set of accounts before measuring any historical load changes.
    i = block["start"]//6
    candidates = []
    mass = sum(moves.values())

    def covered(users):
        return (len(users) >= synchrony.MIN_USERS and 3*len(users) >= 2*len(moves)
                and 3*sum(moves[u] for u in users) >= 2*mass)

    for a, b in pairs:
        for left, right in ((a, b), (b, a)):
            matches = set()
            for u in moves:
                row = block["users"][u]
                temps = observed.get(cities[u], {})
                if row["reason"] != "thermal" or left not in temps or right not in temps:
                    continue
                if not _matches(row, temps[left][i], temps[right][i], sign):
                    continue
                if all(d in valid[u] and history[u][d].get("source_record_status", "VALID") == "VALID"
                       and not history[u][d].get("sample_changes") and min(history[u][d]["amounts"]) >= 0
                       for d in (left, right)):
                    matches.add(u)
            if covered(matches):
                candidates.append((left, right, matches))
    core, used, selected = set(moves), set(), []
    # weekly_dates is chronological. Recent pairs take priority, with no recycled dates.
    for left, right, matches in reversed(candidates):
        if left in used or right in used or not covered(core & matches):
            continue
        core &= matches
        used.update((left, right))
        selected.append((left, right))
    return selected, sorted(core) if selected else []


def _evidence(pairs, block, moves, sign, history, valid, cities, observed):
    selected, core = _select(pairs, block, moves, sign, history, valid, cities, observed)
    sl = slice(block["start"], block["start"]+6)
    rows = []
    for a, b in selected:
        changes = [sum(history[u][b]["amounts"][sl])-sum(history[u][a]["amounts"][sl]) for u in core]
        total = sum(changes)
        # Removing the largest contributor in the net direction is the worst single omission.
        remaining = total-(max(changes) if total > 0 else min(changes) if total < 0 else 0)
        agree = sum(v*sign > 0 for v in changes)
        oppose = sum(v*sign < 0 for v in changes)
        result = "mixed"
        if remaining*sign > 0 and 2*agree > len(core):
            result = "supported"
        elif remaining*sign < 0 and 2*oppose > len(core):
            result = "adverse"
        rows.append({"from_day": str(a), "to_day": str(b), "agree": agree, "oppose": oppose,
                     "net_mwh": str(total), "without_largest_mwh": str(remaining), "result": result})
    verdict = "insufficient" if len(rows) < MIN_PAIRS else "mixed"
    if len(rows) >= MIN_PAIRS:
        for result in ("supported", "adverse"):
            if 4*sum(r["result"] == result for r in rows) >= 3*len(rows):
                verdict = result
    return {"status": verdict, "core_users": len(core), "core_move_mwh": str(sum(moves[u] for u in core)),
            "pairs": rows}


def evaluate(trial, history, valid, quarantine, calendar, cities, observed):
    grade = trial["graded"]
    report = {"version": VERSION, "status": grade["status"], "action": "manual_review", "blocks": [],
              "message": "历史温度与负荷方向核验，其他日型仅作旁证，不改变修正幅度和选日结果"}
    if grade["status"] != "trial":
        return {**report, "message": grade["message"]}
    excluded = set(trial["original_dates"]) | quarantine
    with localcontext() as ctx:
        ctx.prec = 60
        for block, step in zip(trial["blocks"], grade["blocks"], strict=True):
            if block["start"] != step["start"]:
                raise ValueError("集体响应核验与分级修正的时段不一致")
            changes = similar_revision._moves(block, step)
            vote = synchrony.vote(changes.values())
            row = {"start": block["start"], "vote": vote, "status": "not_collective"}
            report["blocks"].append(row)
            if not vote["vote"]:
                continue
            sign = 1 if Decimal(vote["net"]) > 0 else -1
            moves = {u: abs(v) for u, v in changes.items() if v*sign > 0}
            avoid = excluded | {d for r in block["users"].values() for d in r.get("days", [])}
            pool = {d: kind for d, kind in calendar.items() if d <= trial["last"] and d not in avoid}
            weeks = adaptive.weekly_dates(pool, calendar, pool)
            row.update(aligned_users=len(moves), aligned_move_mwh=str(sum(moves.values())))
            for key in ("same_kind", "other_kinds"):
                pairs = [(a, b) for a, b in weeks if (calendar[a] == grade["target_kind"]) == (key == "same_kind")]
                row[key] = _evidence(pairs, block, moves, sign, history, valid, cities, observed)
            row["status"] = row["same_kind"]["status"]
    return report
