"""Check each date against independent historical neighbours before selecting or filling."""

from math import fsum

from . import similar_consistency
from . import similar_decision as decision
from .load_patterns import DAY

VERSION = "portfolio_representative_v1"
LOCAL_VERSION = "portfolio_local_distortion_v2"
NEIGHBOURS = 3
MIN_SUPPORT = 2


def refusal(records, members, account_review):
    if account_review:
        return "account_shift", "组合曲线有历史佐证，但大户用电规模发生变化，优先核对所列用户"
    if not records:
        return "weather_missing", "没有气象资料齐备的同日型，核实预报和历史气温"
    recent = [r for r in records if r["days_before_last"] <= decision.AGE_SCALE]
    if not recent:
        return "expired", "可评分日期全部过旧，核对近期结算到件和覆盖"
    close = [r for r in recent if r["thermal"] <= decision.MAX_THERMAL]
    if not close:
        return "weather_gap", "近期没有气温接近的同日型，人工评估天气变化对负荷的影响"
    if all(len(r["peers"]) < MIN_SUPPORT for r in close):
        return "sparse", "同日型近似天气样本不足，不能判断负荷是否典型，核对近期排产和休息安排"
    if all(sum(p["users"] >= decision.MIN_SHARE*members and p["mass_share"] >= decision.MIN_SHARE
               and p["shape_gap"] is not None for p in r["peers"]) < MIN_SUPPORT for r in close):
        return "incomparable", "共同完整曲线不足，核实缺量和全零用户"
    return "disagreement", "近似天气下负荷缺乏一致性，核对大户开停工和分时突变"


def _remaining(a, b, excluded, history, valid, masses):
    # Diagnostic only. The production roster, weather weights and predicted sums stay intact.
    rest = {u: days for u, days in valid.items() if u not in excluded}
    pair, = similar_consistency.comparisons([a, b], history, rest, {u: masses[u] for u in rest})
    check = similar_consistency.assess(pair, len(rest), decision.MIN_SHARE, decision.MAX_DIVERGENCE)
    return {k: check[k] for k in ("users", "mass_share", "level_gap", "hourly_gap", "shape_gap", "status", "reasons")}


def screen(audit, end, history, valid, masses, observed, distance, quarantine, *, local_distortion=False):
    ranking = decision.ordered(audit["candidates"])
    recent = [r for r in ranking if (end-r["day"]).days <= decision.AGE_SCALE]
    pairs = {}

    def weather_gap(a, b):
        def gap(offset):
            return fsum(w*distance(observed[c][a-offset], observed[c][b-offset])
                        for c, w in audit["weights"].items())

        return decision.thermal(gap(0*DAY), gap(DAY) if audit["lag"] else None)

    def compare(a, b):
        # Only symmetric metrics are shared across directions.
        key = tuple(sorted((a["day"], b["day"])))
        if key not in pairs:
            pair, = similar_consistency.comparisons([a, b], history, valid, masses)
            check = similar_consistency.assess(pair, len(valid), decision.MIN_SHARE, decision.MAX_DIVERGENCE)
            pairs[key] = {k: check[k] for k in ("users", "mass_share", "level_gap", "shape_gap", "hourly_gap",
                                               "scale_shift_users", "status", "reasons")}
            # Same users and curves. Test only whether the account warning was decisive.
            if check["scale_shift_users"]:
                portfolio = similar_consistency.assess({**pair, "top_changes": []}, len(valid),
                                                       decision.MIN_SHARE, decision.MAX_DIVERGENCE)
                if portfolio["status"] == "ready":
                    pairs[key]["account_only"] = True
                    if local_distortion:
                        remaining = _remaining(a, b, set(check["scale_shift_users"]), history, valid, masses)
                        pairs[key]["remaining"] = remaining
                        pairs[key]["isolated"] = remaining["status"] == "ready"
        return {"day": b["day"], **pairs[key]}

    def neighbours(row):
        # Choose neighbours without seeing their load differences. Do not search past failures.
        pool = [(weather_gap(row["day"], p["day"]), p) for p in recent if p["day"] != row["day"]]
        pool.sort(key=lambda item: (item[0], item[1]["age"]))
        return [{"thermal": gap, **compare(row, p)} for gap, p in pool[:NEIGHBOURS]
                if gap <= decision.MAX_THERMAL]

    eligible, records, rejected, account_review = [], [], {}, []
    for row in ranking:
        d = row["day"]
        thermal = decision.thermal(row["today"], row["previous"])
        record = {"day": d, "score": row["score"], "thermal": thermal, "days_before_last": (end-d).days,
                  "peers": [], "support": 0}
        records.append(record)
        reasons, isolated = [], set()
        if record["days_before_last"] > decision.AGE_SCALE:
            reasons.append(f"早于最新实绩超过 {decision.AGE_SCALE} 天")
        if thermal > decision.MAX_THERMAL:
            reasons.append(f"与目标日气温距离超过 {decision.MAX_THERMAL}")
        if not reasons:
            peers = record["peers"] = neighbours(row)
            support = record["support"] = sum(p["status"] == "ready" for p in peers)
            flagged = [p for p in peers if p.get("account_only")]
            if support < MIN_SUPPORT <= support+len(flagged):
                account_review.append({"day": d, "portfolio_support": support+len(flagged),
                                       "users": sorted({u for p in flagged for u in p["scale_shift_users"]})})
                passed = [p for p in flagged if p.get("isolated")]
                if support+len(passed) >= MIN_SUPPORT:
                    isolated.update(u for p in passed for u in p["scale_shift_users"])
                elif local_distortion:
                    reasons.append("剔除争议户后，其余用户的负荷一致性证据不足")
                else:
                    reasons.append("组合负荷有佐证，但大户用电规模变化，须核实后再选")
            elif len(peers) < MIN_SUPPORT:
                reasons.append("近期相似天气的独立对照日不足")
            elif support < MIN_SUPPORT:
                reasons.append(f"{len(peers)} 个对照日中仅 {support} 个通过负荷一致性检查")
            if not reasons and eligible:
                check = record["vs_anchor"] = compare(row, eligible[0])
                if check.get("isolated"):
                    isolated.update(check["scale_shift_users"])
                elif check["status"] != "ready":
                    reasons.append("与通过筛选的首选日负荷不一致，禁止混用")
        if isolated and not reasons:
            record["isolated_users"] = sorted(isolated)
        record["reasons"] = reasons
        if reasons:
            rejected[d] = "，".join(reasons)
        else:
            eligible.append(row)

    rows = []
    for row in audit["candidates"]:
        if row["day"] in rejected:
            row = {k: v for k, v in row.items() if k != "score"}
            row["reason"] = rejected[row["day"]]
        rows.append(row)
    report = {"version": VERSION, "original_dates": audit["choices"]["similar"],
              "account_review": account_review,
              "eligible_dates": [r["day"] for r in eligible], "checks": records,
              "max_days_before_last": decision.AGE_SCALE, "max_thermal": decision.MAX_THERMAL,
              "max_peers": NEIGHBOURS, "min_support": MIN_SUPPORT}
    if local_distortion:
        report["version"] = LOCAL_VERSION
    filtered = {**audit, "candidates": rows, "choices": {}}
    if not eligible:
        report["failure_kind"], detail = refusal(records, len(valid), account_review)
        if local_distortion and account_review:
            report["failure_kind"] = "unresolved"
            detail = "争议户与其他用户的影响无法可靠分离，核实组合负荷变化"
        reason = "暂停自动选日，"+detail
        error = decision.NoReference("no_representative", reason,
                                     decision.explain_rows(filtered, len(valid)), quarantine)
        error.decision.update(representativeness=report, action="manual_review")
        raise error
    # Keep the unfiltered recent day as an external control for detecting drift.
    filtered["choices"] = {"recent": audit["choices"]["recent"], "similar": decision.selected(eligible),
                           "temperature": [min(eligible, key=lambda r: (r["today"], r["age"]))["day"]]}
    return filtered, report
