"""Lock the evaluation cohort before any challenger is scored."""

from collections import Counter
from datetime import date, datetime, time
from decimal import Decimal

from ..amounts import exact_difference, exact_sum
from ..forecast import metrics
from ..forecast.reference_model import MANUAL_REFERENCE_METHOD
from ..markets import LOCAL, day_facts, market_store
from ..markets.history import curve_issue
from . import adaptive, pattern_inputs, preprocessing
from .load_patterns import DAY, VERSION


def _archive(conn, market, portfolio, start, end):
    if not conn.execute("SELECT to_regclass('forecast.candidates') AS name").fetchone()["name"]:
        return {}
    records = conn.execute("""
        SELECT DISTINCT ON (payload->>'delivery_date') candidate_id, generated_at, payload
        FROM forecast.candidates
        WHERE payload->>'market'=%s AND payload->>'portfolio'=%s
          AND payload->>'delivery_date' BETWEEN %s AND %s AND payload->>'scope'='roster'
          AND payload->>'method'=%s AND NOT (payload ? 'correction_of')
          AND payload #>> '{roster_evidence,retrospective}' IS DISTINCT FROM 'true'
          AND (generated_at AT TIME ZONE 'Asia/Shanghai')::date < (payload->>'delivery_date')::date
          AND (payload->>'cutoff')::timestamptz <= generated_at
        ORDER BY payload->>'delivery_date', generated_at DESC, candidate_id DESC
    """, (market, portfolio, start.isoformat(), end.isoformat(), MANUAL_REFERENCE_METHOD))
    return {date.fromisoformat(r["payload"]["delivery_date"]): r for r in records}


def _pair(market, day, candidate, trial, facts):
    manual, overrides = {}, set()
    if candidate:
        manual = {u["user_code"]: u for u in candidate["users"]}
        if (len(manual) != len(candidate["users"]) or len(manual) != candidate["coverage"]["members"]
                or manual.keys() != {r["user_code"] for r in trial["rows"]}):
            raise ValueError("原候选与冻结名单的用户不一致")
        params = candidate["params"]
        overrides = set(params.get("shutdown_users", ())) | set(params.get("zeroed_users", ()))
    paired, excluded = {}, {}
    for r in trial["rows"]:
        code = r["user_code"]
        original, actual, selected = manual.get(code), facts.get(code), r["selection"]
        if r["scope_issue"] or (original and original.get("meter_scope") != trial["meter_scope"]):
            excluded[code] = "scope"
        elif curve_issue(actual, 24):
            excluded[code] = "actual"
        elif preprocessing.export_error(market, day, actual["amounts"]):
            excluded[code] = "export"
        elif code in overrides or (original and original.get("zeroed")):
            excluded[code] = "override"
        elif original and (original["gap"] or len(original["values"]) != 24 or None in original["values"]):
            excluded[code] = "manual"
        elif "stages" not in selected:
            excluded[code] = "selection"
        else:
            paired[code] = {
                "actual": list(map(str, actual["amounts"])), **selected["stages"],
                **({"manual": original["values"]} if original else {}),
                "borrowed": selected["borrowed"], "shifted": bool(selected["shift"]),
                "adjusted": selected["weather"] == "applied",
            }
    return paired, excluded


def curve_scores(pairs, users, methods):
    def total(key):
        return [exact_sum(col) for col in zip(*(pairs[u][key] for u in users), strict=True)]

    actual = total("actual")
    curves = [metrics.paired_hours(actual, total(key)) for key in methods]
    gross = [exact_sum(exact_difference(Decimal(x), Decimal(y)).copy_abs()
                       for u in users for x, y in zip(pairs[u][key], pairs[u]["actual"], strict=True))
             for key in methods]
    return {
        "hours": curves, "absolute": [metrics.summarize(c)["absolute_mwh"] for c in curves],
        "gross": gross,
    }


def _score(pairs, users, methods):
    counts = {flag: sum(pairs[u][flag] for u in users) for flag in ("borrowed", "shifted", "adjusted")}
    return {**curve_scores(pairs, users, methods), **counts}


def summaries(rows, methods):
    scores = []
    for i, key in enumerate(methods):
        profile = metrics.profile([r["hours"][i] for r in rows])
        wins = sum(Decimal(r["absolute"][i]) < Decimal(r["absolute"][0]) for r in rows)
        ties = sum(Decimal(r["absolute"][i]) == Decimal(r["absolute"][0]) for r in rows)
        scores.append({"method": key, "profile": profile, "gross": exact_sum(r["gross"][i] for r in rows),
                       "wins": wins, "ties": ties})
    return scores


def collect(conn, market, portfolio, end, days, revision, *, mode="manual", freeze=False, example=False,
            processed=False, write_evidence=None, features=False):
    if end >= datetime.now(LOCAL).date() or (end - date.min).days < days or not 1 <= days <= 31:
        raise ValueError("回放须选择已结束的交付日，窗口为 1 至 31 天")
    if mode not in ("manual", "rolling"):
        raise ValueError("请选择手选原件回放或前日 21 时滚动回放")
    store = market_store(market)
    actual = store._snapshot(conn, revision)
    if actual["unit"] != "MWh" or actual["interval_semantics"] != "HOUR_STARTING":
        raise ValueError("实绩须为小时起始时段的 MWh 结算资料")
    archive = _archive(conn, market, portfolio, end - (days - 1) * DAY, end) if mode == "manual" else {}
    rows, daily, evidence, examples = [], {}, {}, {}
    gaps = []
    for offset in range(days):
        day = end - offset * DAY
        key = day.isoformat()
        row = {"day": key}
        rows.append(row)
        candidate = None
        cutoff = datetime.combine(day - DAY, time(21), LOCAL)
        if mode == "manual":
            if day not in archive:
                row["reason"] = "无交付前原始手选候选"
                continue
            record = archive[day]
            candidate = record["payload"]
            cutoff = datetime.fromisoformat(candidate["cutoff"])
            row.update(candidate_id=record["candidate_id"], generated_at=record["generated_at"],
                       manual_dates=candidate.get("shared_reference_dates", []))
        row["cutoff"] = cutoff.isoformat()
        try:
            trial = pattern_inputs.build(conn, market, portfolio, day, cutoff, frozen=candidate,
                                         replay=True, example=example, processed=processed, features=features)
            if trial["meter_scope"] != actual["meter_scope"] or (candidate and candidate["unit"] != "MWh"):
                raise ValueError("实际与预测计量口径不一致")
            facts = {f["user_code"]: f for f in day_facts(store, conn, day, revision)}
            pairs, excluded = _pair(market, day, candidate, trial, facts)
        except ValueError as error:
            row["reason"] = str(error)
            continue
        row.update(covered=len(pairs), members=len(trial["rows"]), excluded=dict(Counter(excluded.values())),
                   target_kind=trial["target_kind"], last=trial["end"], input_revision=trial["revision"],
                   snapshot_id=trial["snapshot_id"], roster_version=trial["roster_version"],
                   profile_release=trial["profile_release"], availability_basis=trial["availability_basis"])
        if freeze:
            evidence[key] = {"excluded": excluded, "users": {
                r["user_code"]: {**r["trace"], **{k: v for k, v in r["selection"].items() if k != "stages"}}
                for r in trial["rows"]}}
        if example and not processed:
            examples[key] = {r["user_code"]: r["example"]["stages"]["direct"]
                             for r in trial["rows"] if "stages" in r["example"]}
        if processed:
            predictions = {}
            for r in trial["rows"]:
                code = r["user_code"]
                if code not in pairs:
                    continue
                prepared = r["processed"]
                selected = prepared["selection"]
                if "stages" not in selected:
                    gaps.append((key, code))
                    continue
                predictions[code] = selected["stages"]["shift"]
                if write_evidence:
                    write_evidence(row, code, prepared)
            if freeze:
                examples[key] = predictions
            else:
                for code, prediction in predictions.items():
                    pairs[code]["processed"] = prediction
        if pairs:
            daily[key] = pairs
        else:
            row["reason"] = "没有预测和实绩均完整的用户" if facts else "所选修订未到件"
    common = sorted(set.intersection(*(set(p) for p in daily.values()))) if daily else []
    if any(code in common for _, code in gaps):
        raise ValueError("预处理后有固定户缺少参考日，不能在缩小的用户范围内比较")
    if not common:
        for row in rows:
            row.setdefault("reason", "可评日之间没有共同用户")
    return {
        "version": adaptive.VERSION, "profile_version": VERSION, "market": market, "portfolio": portfolio,
        "unit": "MWh", "mode": mode, "revision": revision, "label_snapshot": actual["snapshot_id"],
        "rows": rows, "common": common, "daily": daily, "evidence": evidence,
    }, examples


def report(data, methods):
    common, daily = data["common"], data["daily"]
    rows = [dict(r) for r in data["rows"]]
    scored = []
    for row in rows:
        if common and row["day"] in daily:
            row.update(_score(daily[row["day"]], common, methods))
            scored.append(row)
    clean = [r for r in scored if not r["excluded"].get("export")]
    return {
        "version": data["version"], "revision": data["revision"], "rows": rows, "eligible": len(scored),
        "common": len(common), "scores": summaries(scored, methods) if scored else [],
        "clean_days": len(clean),
        "clean_scores": summaries(clean, methods) if clean and len(clean) < len(scored) else [],
    }


def evaluate(conn, market, portfolio, end, days, revision, *, mode="manual", processed=False):
    data, _ = collect(conn, market, portfolio, end, days, revision, mode=mode, processed=processed)
    methods = ("manual", *adaptive.STAGES) if mode == "manual" else ("shift", "profile", "weather")
    if processed:
        return {**report(data, (*methods, "processed")), "preprocessing": preprocessing.VERSION}
    return report(data, methods)
