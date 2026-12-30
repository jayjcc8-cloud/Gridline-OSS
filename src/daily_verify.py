"""Read back a Hainan daily delivery against the requested versions, independently of its generator.

Verification is local. It neither confirms recipient delivery nor promotes a forecast to an adoption.
"""

import csv
import json
from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP, localcontext
from fractions import Fraction
from itertools import groupby, islice
from operator import itemgetter
from pathlib import Path

import psycopg

from . import daily_archive, daily_csv_verify, daily_forward, daily_review_verify
from .daily_archive import DeliveryError
from .daily_errors import preserve_transient
from .daily_receipt import valid_rolling_period
from .forecast import schedule
from .local_db import ROOT, read_snapshot
from .markets import LOCAL, weather_archive
from .markets.day_types import known_day_type
from .markets.hainan import january, store, weather_weights, workbook
from .modeling.forward_archive import Scope
from .portfolio import rosters
from .versions import fingerprint, load_frozen


class _Mismatch(ValueError):
    """Only constant, non-customer-specific failures may be returned to the operator."""


def _check(ok, reason):
    if not ok:
        raise _Mismatch(reason)


def _fields(item, **expected):
    for key, value in expected.items():
        _check(key in item and item[key] == value, f"{key} 与目标或原件不符")


def _stamp(value):
    stamp = datetime.fromisoformat(str(value))
    _check(stamp.utcoffset() is not None, "资料截止时间未指定时区")
    return stamp


def _num(value):
    if value is None:
        return None
    number = Decimal(str(value))
    _check(number.is_finite(), "含非有限电量")
    return number


def _sum(values):
    known = [v for v in values if v is not None]
    if not known:
        return None
    with localcontext() as ctx:
        ctx.prec = max(v.adjusted() for v in known) - min(v.as_tuple().exponent for v in known) + len(str(len(known))) + 2
        return sum(known)


def _users(rows):
    mapping = {row["user_code"]: row for row in rows}
    _check(mapping and len(mapping) == len(rows), "用户名单为空或有重复")
    return mapping


def _hours(rows):
    _check([h["hour"] for h in rows] == list(range(24)), "时段不完整或错序")
    return rows


def _json(path):
    def unique(pairs):
        mapping = dict(pairs)
        _check(len(mapping) == len(pairs), "交付 JSON 有重复字段")
        return mapping

    return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique)


def _one(conn, sql, *args):
    row = conn.execute(sql, args).fetchone()
    _check(row is not None, "缺少对应的冻结记录")
    return row


def _membership(conn, data, portfolio, day):
    _fields(data, market="hainan", portfolio=portfolio, delivery_date=day, scope="roster", unit="MWh")
    roster = _one(conn, "SELECT frozen FROM portfolio.roster_versions WHERE roster_version=%s",
                  data["roster_version"])["frozen"]
    _fields(roster, market="hainan", portfolio=portfolio, delivery_date=day, roster_version=data["roster_version"])
    _check(_stamp(roster["cutoff"]) == _stamp(data["cutoff"]) or data.get("roster_evidence", {}).get("retrospective"),
           "名单与候选资料截止不同")
    return _forecast_members(data["users"], roster)


def _forecast_members(rows, roster):
    users = _users(rows)
    _check(sorted(users) == sorted(roster["members"]), "候选与冻结用户名单不符")
    for code, user in users.items():
        _fields(user, meter_scope=roster["scopes"].get(code))
    return users


def _generation(conn, portfolio, day, cutoff, candidate_id, *, latest):
    actor, request = schedule.daily_request(portfolio, date.fromisoformat(str(day)), _stamp(cutoff), latest=latest)
    row = _one(conn, "SELECT actor, candidate_id FROM forecast.generations WHERE request_id=%s", request)
    _check(row["actor"] == actor and row["candidate_id"] == candidate_id,
           "日前候选与该盘滚动生成记录不符" if latest else "日前候选与该盘定时生成记录不符")


def _receipt(conn, day, batch_id, cutoff=None):
    """Audit a pinned ledger receipt, including its separately collected hourly control totals."""
    row = _one(conn, """
        SELECT b.fetched_at, b.row_count, b.checks, b.payload, b.content_sha256,
               p.fetched_at AS summary_time,
               (SELECT jsonb_agg(x->'hours') FROM jsonb_array_elements(p.payload) x
                WHERE x->>'date'=b.date_from::text) AS summary_hours
        FROM upstream_data.sync_batches b
        JOIN upstream_data.sync_batches p ON p.id=(b.checks->>'summary_batch_id')::bigint
                                        AND p.dataset='customer_hourly'
        WHERE b.dataset='user_hourly' AND b.id=%s AND b.date_from=%s AND b.date_to=%s
    """, batch_id, day, day)
    if cutoff is not None:
        _check(day < cutoff.astimezone(LOCAL).date() and row["fetched_at"] <= cutoff, "台账日期或到件晚于预测资料截止")
    _check(row["summary_time"] <= row["fetched_at"] and len(row["summary_hours"] or []) == 1, "台账汇总批次不符")
    payload = row["payload"]
    _fields(row["checks"], unit="MWh")
    _check(len(_users(payload)) == row["row_count"] and fingerprint(
        {"schema": 1, "dataset": "user_hourly", "rows": payload}) == row["content_sha256"], "台账行数或内容摘要不符")
    curves = []
    for user in payload:
        hours = list(map(_num, user["hours"]))
        _check(user["user_code"] and len(hours) == 24 and all(v is not None and v >= 0 for v in hours)
               and _sum(hours) == _num(user["total"]), "台账户号、分时或日量不符")
        curves.append(hours)
    totals = [_sum(values) for values in zip(*curves, strict=True)]
    _check(totals == list(map(_num, row["summary_hours"][0])) and _sum(totals) == _num(row["checks"]["total_mwh"]),
           "台账逐户与独立汇总批次不符")
    return row


def _january_reference(model, cutoff):
    """Verify the frozen figures without depending on the private monthly file still being online."""
    release = (model.get("similar_days") or {}).get("january_reference")
    users = [u for u in model.get("users", ()) if "january_reference" in u]
    if release is None:
        _check(not users, "逐户月度数据缺少版本")
        return
    day = date.fromisoformat(model["delivery_date"])
    _check((day.year, day.month) == (2027, 1) and release["version"] == january.RELEASE,
           "月度参考的交付月或版本不符")
    prior = release.get("prior_january")
    n_prior = sum("prior_hours" in u["january_reference"] for u in users)
    sources = [] if release.get("unavailable") else [release]
    if n_prior or prior is not None:
        _check(isinstance(prior, dict) and prior.get("version") == january.PRIOR and not prior.get("unavailable")
               and 0 < n_prior == prior.get("count"), "同期台账参考版本或户数不符")
        sources.append(prior)
    for source in sources:
        digest = source["source_sha256"]
        _check(len(digest) == 64 and set(digest) <= set("0123456789abcdef")
               and _stamp(source["source_cutoff"]) <= _stamp(source["known_at"]) <= cutoff,
               "月度参考原件摘要或可用时间不符")
    counts = Counter(u["january_reference"]["mode"] for u in users)
    _check(counts == {k: v for k, v in release["counts"].items() if k != "invalid"}
           and not (release.get("unavailable") and users), "月度参考户数不符")
    for u in users:
        ref = u["january_reference"]
        _check(not u["gap"] and not u.get("zeroed") and ref["basis"], "缺口或按零户混入月度参考")
        if "prior_hours" in ref:
            selected, hours = january.prior_curve(ref["prior_hours"], day, cutoff)
            _check(ref["mode"] == "monthly" and selected == ref["prior_hours"] and hours == ref["monthly_hours"],
                   "同期台账逐时复算不符")
        if ref["mode"] == "monthly":
            _check(not u["reference_dates"] and ref["reason"], "月度缺样户混入实绩选日")
        else:
            _check(january.new_year(day, model["day_type"]) and u["reference_dates"],
                   "元旦比例缺少普通周末样本或超出适用日期")
        _check(january.calculate(ref, ref.get("ordinary_hours", [])) == u["values"], "逐户月度参考分时复算不符")


def _inputs(conn, model, checked):
    cutoff = _stamp(model["cutoff"])
    _january_reference(model, cutoff)
    origin = (model.get("reference_source") or {}).get("origin")
    if not origin:
        return
    _fields(origin, day=model["delivery_date"], input_revision=model["settlement_revision"],
            roster_version=model["roster_version"], snapshot_id=model["input"]["snapshot_id"])
    _check(_stamp(origin["cutoff"]) == cutoff and _stamp(model["input"]["available_at"]) <= cutoff,
           "预测输入版本或资料截止不符")
    for day, batch in origin.get("user_hourly_batches", {}).items():
        key = day, batch, cutoff
        if key not in checked:
            _receipt(conn, date.fromisoformat(day), batch, cutoff)
            checked.add(key)


def _prediction(conn, portfolio, day, candidate_id, adoption_id, cutoff=None):
    if adoption_id is not None:
        row = _one(conn, """SELECT snapshot, mode, candidate_id FROM forecast.adoptions
                            WHERE adoption_id=%s AND market='hainan' AND portfolio=%s AND delivery_date=%s""",
                   adoption_id, portfolio, day)
        prefix = {"trial": "TR_", "official": "AD_"}.get(row["mode"])
        _check(prefix and adoption_id.startswith(prefix), "采用编号与确认模式不符")
        _check(candidate_id is None or candidate_id == row["candidate_id"], "采用与候选版本不一致")
        candidate_id = row["candidate_id"]
    record = _one(conn, "SELECT payload, generated_at FROM forecast.candidates WHERE candidate_id=%s", candidate_id)
    candidate = {**record["payload"], "candidate_id": candidate_id, "generated_at": record["generated_at"].isoformat()}
    _check(candidate.get("purpose") != "historical_replay", "历史回放不可作为日前预测或复盘来源")
    _check(_stamp(candidate["cutoff"]).astimezone(LOCAL).date() < date.fromisoformat(day),
           "预测资料截止必须早于本地交割日")
    if cutoff is not None:
        _check(_stamp(candidate["cutoff"]) == _stamp(cutoff), "日前截止时间不符")
    _membership(conn, candidate, portfolio, day)
    _inputs(conn, candidate, set())
    for i, h in enumerate(_hours(candidate["hours"])):
        start = datetime.fromisoformat(day).replace(tzinfo=LOCAL, hour=i)
        _fields(h, interval_start=start.isoformat(), interval_end=(start + timedelta(hours=1)).isoformat())
    if adoption_id is None:
        _check(not candidate.get("adoption_id") and not candidate.get("mode"), "候选混入采用状态")
        return candidate
    saved = row["snapshot"]
    _check(saved.get("purpose") != "historical_replay", "历史回放不可作为采用来源")
    _fields(saved, adoption_id=adoption_id, candidate_id=candidate_id, mode=row["mode"],
            roster_version=candidate["roster_version"], cutoff=candidate["cutoff"])
    _check(row["mode"] == "trial" or (row["mode"] == "official" and candidate["adoptable"]),
           "正式采用资格不符")
    _membership(conn, saved, portfolio, day)
    _day_ahead(saved, saved)
    return saved


def _model(users, key="values"):
    curves = [[_num(v) for v in user[key]] for user in users]
    _check(curves and all(len(c) == 24 for c in curves), "逐户时段数量不符")
    return [(_sum(column), len(column) - column.count(None)) for column in zip(*curves, strict=True)]


def _day_ahead(data, source):
    _check(data == source, "日前数据与指定冻结版本不符")
    model = _model(data["users"])
    adopted = bool(source.get("adoption_id"))
    final = _model(data["users"], "final") if adopted else None
    missing = 0
    totals = []
    for i, hour in enumerate(_hours(data["hours"])):
        subtotal, count = model[i]
        full = subtotal if count == len(data["users"]) else None
        if adopted:
            _check(final[i][1] == len(data["users"]), "采用版本有未解释户段")
            amount = final[i][0] + _num(hour["group_delta_mwh"])
            _check(amount == _num(hour["adopted_mwh"]), "分户调整与组合采用量不符")
            totals.append(amount)
        else:
            missing += len(data["users"]) - count
            _check(count == hour["covered"] and subtotal == _num(hour["observed_mwh"])
                   and full == _num(hour["total_mwh"]), "日前覆盖或时段加总不符")
            totals.append(subtotal)
    _check(_num(data["total_mwh"]) == (None if missing else _sum(totals)), "日前总量不符")
    return {"users": len(data["users"]), "missing_cells": missing, "mode": data.get("mode", "candidate"),
            "trial": data.get("mode") == "trial" or not store.official_semantics(data.get("input", {}))}


def _period(conn, data, portfolio, period_id, start, end, cutoff):
    record = _one(conn, "SELECT header, calendar, evidence, generated_at FROM forecast.periods WHERE period_id=%s",
                  period_id)
    header, evidence = record["header"], record["evidence"]
    # This is the historical archive contract, independent of the current model default.
    _fields(header, horizon="multi_day", market="hainan", portfolio=portfolio, scope="roster", unit="MWh",
            start_date=start, end_date=end, method="reference_pool_v1")
    _check(_stamp(header["cutoff"]) == _stamp(cutoff), "多日资料截止不符")
    _fields(data, period_id=period_id, **header, **{k: v for k, v in record["calendar"].items() if k != "days"})
    _check(_stamp(data["generated_at"]) == record["generated_at"], "多日版本生成时间不符")
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    dates = [(first + timedelta(days=i)).isoformat() for i in range((last - first).days + 1)]
    _check(dates and [d["date"] for d in data["days"]] == dates, "多日交割日期错漏")
    checked = set()
    missing = cells = 0
    for day, frozen in zip(data["days"], record["calendar"]["days"], strict=True):
        _fields(day, **frozen)
        stamp = day["date"]
        model = evidence["daily"][stamp]
        _fields(model, roster_version=day["roster_version"], cutoff=header["cutoff"])
        _fields(day, period_id=period_id, settlement_revision=header["settlement_revision"],
                reference_window_dates=model["reference_window_dates"])
        expected = _membership(conn, model, portfolio, stamp)
        _inputs(conn, model, checked)
        if release := (model.get("similar_days") or {}).get("january_reference"):
            _fields(day, january_reference=release, calendar_basis=model["calendar_basis"])
        batches = (model.get("reference_source") or {}).get("origin", {}).get("user_hourly_batches", {})
        _check(day.get("user_hourly_batches", {}) == batches, "多日逐日台账输入批次不符")
        actual = _users(day["users"])
        _check(actual.keys() == expected.keys(), "多日逐户范围不符")
        changes = evidence.get("adjustments", {}).get(stamp, {})
        _check(changes.keys() <= expected.keys(), "多日调整包含冻结名单以外的用户")
        curves = []
        for code, user in actual.items():
            frozen_user = expected[code]
            if code in changes:
                change = changes[code]
                basis = {key: change[key] for key in ("actor", "reason", "source")}
                frozen_user = dict(frozen_user, final=change["values"], adjustment=basis)
            _check(user == frozen_user, "多日逐户预测、调整或按零依据与冻结证据不符")
            curves.append({"values": frozen_user.get("final", frozen_user["values"])})
        columns = _model(curves)
        covered = sum(None not in u["values"] for u in curves)
        _fields(day, members=len(actual), covered=covered)
        for hour, (subtotal, count) in zip(_hours(day["hours"]), columns, strict=True):
            cells += len(actual)
            missing += len(actual) - count
            _check(_num(hour["observed_mwh"]) == subtotal
                   and _num(hour["total_mwh"]) == (subtotal if covered == len(actual) else None),
                   "多日小计、总量或缺失口径不符")
        total = _sum(v for v, _ in columns)
        _check(_num(day["observed_mwh"]) == total and _num(day["total_mwh"]) == (
            total if covered == len(actual) else None), "多日分日加总不符")
    return {"days": len(dates), "cells": cells, "missing_cells": missing,
            "trial": not store.official_semantics(header["input"])}


def _meters(conn, days, revision, *, scope=None, users=None):
    """Regroup the effective meter rows in Python. Never patch a missing meter with zero."""
    rows = conn.execute("""
        SELECT reading_date, user_code, account, meter, amounts, daily_amount, source_row, f.sha256,
               m.source_file, m.status, m.settlement_batch, f.archive_path, f.primary_sheet
        FROM hn_settlement.meter_day_versions m JOIN hn_settlement.archive_files f ON f.revision=m.first_revision
        WHERE reading_date=ANY(%s) AND first_revision<=%s AND (next_revision IS NULL OR next_revision>%s)
              AND (%s::text[] IS NULL OR user_code=ANY(%s::text[]))
        ORDER BY reading_date, user_code COLLATE "C"
    """, (days, revision, revision, users, users))
    facts = {day: {} for day in days}
    points, exceptions = [], {}
    for (day, code), group in groupby(rows, key=lambda r: (r["reading_date"], r["user_code"])):
        meters = list(group)
        _check(len({(r["account"], r["meter"]) for r in meters}) == len(meters), "同一计量点多份生效记录")
        if scope is not None and code in scope:
            points.extend(meters)
            for r in meters:
                known = [v for v in r["amounts"] if v is not None and v.is_finite()]
                flags = set()
                if len(known) < 24:
                    flags.add("missing_hours")
                daily = r["daily_amount"]
                if daily is None or not daily.is_finite() or (len(known) == 24 and _sum(known) != daily):
                    flags.add("daily_check")
                if any(v < 0 for v in known):
                    flags.add("negative")
                if flags:
                    exceptions[code, r["sha256"], r["source_row"]] = flags
        values = [_sum(col) if all(v is not None and v.is_finite() for v in col) else None
                  for col in zip(*(r["amounts"] for r in meters), strict=True)]
        complete = all(r["daily_amount"] is not None and r["daily_amount"].is_finite() for r in meters)
        facts[day][code] = (values, complete and None not in values)
    return facts, points, exceptions


def _originals(day, points, source_root=None):
    """Match only active, in-scope meter rows to the retained, digest-checked XLS/XLSX originals."""
    archive = store.ARCHIVE if source_root is None else source_root / "private-data/hainan/settlements"
    files = []
    by_digest = itemgetter("sha256")
    for digest, group in groupby(sorted(points, key=by_digest), key=by_digest):
        selected = list(group)
        item = selected[0]
        expected = {r["source_row"]: r for r in selected}
        _check(len(expected) == len(selected) and all(
            r["source_file"] == r["archive_path"] == item["archive_path"]
            and r["primary_sheet"] == item["primary_sheet"] for r in selected), "结算原件身份或行号重复")
        counts = Counter()
        try:
            content, suffix = store._workbook_bytes(archive, item)
            for line in workbook.readings(content, suffix, item["primary_sheet"], day=day, decimal=True):
                saved = expected.pop(line["source_row"], None)
                if saved is None:
                    continue
                _check(saved["reading_date"] == day == line["reading_date"] and
                       all(saved[k] == line[k].strip() for k in ("user_code", "account", "meter", "status"))
                       and saved["settlement_batch"] == (line["batch"].strip() or None),
                       "结算原件日期、计量身份、批次或确认状态不符")
                _check(saved["daily_amount"] == line["daily_raw"] and len(line["hours"]) == 24
                       and saved["amounts"] == line["hours"], "结算原件日量或 24 段电量不符")
                counts[line["status"].strip()] += 1
        except _Mismatch:
            raise
        except (OSError, ValueError, EOFError, KeyError) as exc:
            preserve_transient(exc)
            raise _Mismatch("结算原件缺失、指纹不符或工作表无法读取") from None
        _check(not expected, "结算原件找不到指定日期的计量行")
        files.append(dict(sha256=digest, received_points=len(selected), confirmed_points=counts["已确认"],
                          unconfirmed_points=counts["未确认"],
                          unknown_points=len(selected)-counts["已确认"]-counts["未确认"]))
    return files


def _settlement(conn, directory, roster, cutoff, revision, source_root=None):
    day = date.fromisoformat(roster["delivery_date"])
    snapshot = store._snapshot(conn, revision)
    eligible = {code for code in roster["members"] if roster["scopes"].get(code) == snapshot["meter_scope"]
                and code not in roster["conflicts"]}
    facts, points, issues = _meters(conn, [day], revision, scope=eligible)
    rows = facts[day]
    curves, states = {}, {}
    for code in roster["members"]:
        if code not in eligible:
            status = "scope"
        elif code not in rows:
            status = "absent"
        else:
            values, complete = rows[code]
            status = ("complete" if any(values) else "zero") if complete else "partial"
        curves[code] = [None] * 24 if status in ("absent", "scope") else rows[code][0]
        states[code] = status
    counts = Counter(states.values())
    valid = counts["complete"] + counts["zero"]
    status = "complete" if valid == len(curves) else "partial" if rows else "no_data"
    metadata = {k: snapshot[k] for k in ("meter_scope", "snapshot_id", "unit", "availability_basis", "available_at",
                                         "source_timezone_status", "interval_status", "availability_status", "unit_status",
                                         "semantics_id", "display_timezone", "interval_semantics")}
    arrival, anomalies = (_json(directory / name) for name in ("arrival.json", "anomalies.json"))
    known = max((_stamp(s["known_at"]) for s in roster["sources"]), default=None)
    for data in (arrival, anomalies):
        _fields(data, market="hainan", portfolio=roster["portfolio"], delivery_date=day.isoformat(),
                roster_version=roster["roster_version"], settlement_revision=revision, source="settlement",
                trial=not store.official_semantics(snapshot), roster_retrospective=known > _stamp(cutoff) if known else None,
                roster_known_at=known.isoformat() if known else None, day_type=known_day_type(day, _stamp(snapshot["available_at"])),
                **metadata)
        _check(_stamp(data["cutoff"]) == _stamp(cutoff) and _stamp(data["roster_cutoff"]) == _stamp(roster["cutoff"]),
               "实绩名单截止不符")
        _fields(data["summary"], status=status)
        _check(_users(data["users"]).keys() == curves.keys(), "实绩名单有缺漏或范围外成员")
    meter = arrival["meter_checks"]
    sources = _originals(day, points, source_root)
    _fields(meter, received_points=len(points), flagged_points=len(issues), sources=sources)
    _check(len(meter["exceptions"]) == len(issues)
           and {(r["user_code"], r["source_sha256"], r["source_row"]): set(r["flags"])
                for r in meter["exceptions"]} == issues, "计量点日总、缺小时或负值异常不符")
    outside = sorted(rows.keys() - curves.keys())
    _fields(arrival, excluded=outside)
    for code, user in _users(arrival["users"]).items():
        _fields(user, meter_scope=roster["scopes"].get(code), status=states[code],
                missing_hours=[i for i, v in enumerate(curves[code]) if v is None])
        _check(list(map(_num, user["values"])) == curves[code], "实绩逐户值与计量点重算不符")
    for h, col in zip(_hours(arrival["hours"]), zip(*curves.values(), strict=True), strict=True):
        _check(h["users"] == len(col) - col.count(None) and _num(h["mwh"]) == _sum(col),
               "实绩分时户数或电量不符")
    summary = arrival["summary"]
    missing = sum(c.count(None) for c in curves.values())
    _fields(summary, expected_users=len(curves), received_users=len(curves)-counts["scope"]-counts["absent"],
            missing_users=len(curves.keys() - rows.keys()), scope_users=counts["scope"], complete_users=valid,
            zero_users=counts["zero"], missing_hours=missing, excluded_users=len(outside))
    total = _sum(v for c in curves.values() for v in c)
    _check(_num(summary["observed_mwh"]) == total and _num(summary["total_mwh"]) == (total if status == "complete" else None),
           "实绩已覆盖小计与全盘总量不符")
    _ledger(conn, arrival["ledger"], day, curves, states)
    confirmations = {k: sum(s[k] for s in sources) for k in ("confirmed_points", "unconfirmed_points", "unknown_points")}
    checks = {"arrival.json": {"users": len(curves), "missing_cells": missing, "complete_users": valid,
                               "original_files": len(sources), **confirmations,
                               "incomplete_users": len(curves)-valid, "flagged_points": len(issues),
                               "trial": arrival["trial"], "ledger_status": arrival["ledger"]["status"]}}
    checks["anomalies.json"] = _anomalies(conn, anomalies, day, snapshot, curves, states, source_root)
    daily_csv_verify.verify_view(directory, "arrival.csv", arrival)
    daily_csv_verify.verify_view(directory, "anomalies.csv", anomalies)
    return checks, snapshot, curves, states


def _ledger(conn, ledger, day, curves, states):
    # Verify against the archived batch, not the changing active projection.
    if ledger["status"] in ("no_data", "unavailable", "inconsistent"):
        _check("batch_id" not in ledger, "台账无资料状态与批次冲突")
        return
    row = _receipt(conn, day, ledger["batch_id"])
    batch = _users(row["payload"])
    eligible = sorted(k for k in curves.keys() & batch.keys() if states[k] in ("complete", "zero"))
    differences = []
    for code in eligible:
        hours = [h for h, (x, y) in enumerate(zip(curves[code], batch[code]["hours"], strict=True)) if x != _num(y)]
        if hours:
            differences.append({"user_code": code, "hours": hours})
    _fields(ledger, content_sha256=row["content_sha256"], fetched_at=row["fetched_at"].isoformat(),
            status="compared" if eligible else "no_common_users", compared_users=len(eligible),
            received_users=len(curves.keys() & batch.keys()), missing=sorted(curves.keys()-batch.keys()),
            excluded_users=len(batch.keys()-curves.keys()), different_users=len(differences),
            different_hours=sum(len(d["hours"]) for d in differences), differences=differences)


def _references(conn, day, snapshot, states):
    """Find the three newest complete days per eligible customer without consulting emitted dates."""
    cutoff = _stamp(snapshot["available_at"])
    kind = known_day_type(day, cutoff)
    previous = (day - timedelta(days=n) for n in range(1, (day - date.fromisoformat(snapshot["date_from"])).days + 1))
    dates = (d for d in previous if kind and known_day_type(d, cutoff) == kind)
    selected = {code: {} for code in states}
    pending = {code for code, state in states.items() if state != "scope"}
    while pending and (window := list(islice(dates, 3))):
        facts = _meters(conn, window, snapshot["revision"], users=sorted(pending))[0]
        for d in window:
            for code, (values, complete) in facts[d].items():
                if complete and code in pending:
                    selected[code][d.isoformat()] = values
                    if len(selected[code]) == 3:
                        pending.remove(code)
    return selected


def _peak(values):
    return max(((i, v) for i, v in enumerate(values) if v), key=lambda pair: pair[1].copy_abs(), default=(None, None))


def _shape(curve, refs):
    # Normalize the reference as exact fractions. Equal proportions must survive decimal rounding.
    common = [i for i, v in enumerate(curve) if v is not None]
    empty = [None]*24
    if len(common) < 2 or len(refs) != 3 or any(v[i] < 0 for v in (curve, *refs.values()) for i in common):
        return empty, None
    base = {i: sum(Fraction(values[i]) for values in refs.values()) for i in common}
    measured, reference = sum(Fraction(curve[i]) for i in common), sum(base.values())
    if not measured or not reference:
        return empty, None
    changes = [None]*24
    for i in common:
        diff = Fraction(curve[i]) - measured * base[i] / reference
        changes[i] = Decimal(diff.numerator) / diff.denominator
    return changes, _sum(v.copy_abs() for v in changes if v is not None)/2


def _focus(focus, users):
    def leaders(values):
        return sorted([k for k, v in values.items() if v], key=lambda k: (values[k].copy_abs().copy_negate(), k))[:3]

    daily = {code: _num(u["difference_mwh"]) for code, u in users.items() if u["difference_mwh"] is not None}
    hourly = [{k: _num(users[k]["hours"][i]["difference_mwh"]) for k in daily} for i in range(24)]
    hour, amount = _peak(_sum(col.values()) for col in hourly)
    _fields(focus, compared_users=len(daily), daily=leaders(daily), peak_hour=hour,
            shape=leaders({k: _num(u["shape_mwh"]) for k, u in users.items()}),
            peak_users=leaders(hourly[hour]) if hour is not None else [])
    _check(_num(focus["difference_mwh"]) == _sum(daily.values()) and _num(focus["peak_difference_mwh"]) == amount,
           "共同完整户日差额或最大小时差额不符")


def _recent(conn, data, day, revision, users, states):
    days = [day - timedelta(days=i) for i in (3, 2, 1)]
    _fields(data, recent_dates=[d.isoformat() for d in days])
    latest = _meters(conn, days, revision, users=[k for k in users if states[k] != "scope"])[0]
    for code, user in users.items():
        samples = [latest[d].get(code, ([], False)) for d in days]
        totals = [_sum(curve) if valid else None for curve, valid in samples]
        zero = None if None in totals else all(v == 0 for c, _ in samples for v in c)
        _check(list(map(_num, user["recent_mwh"])) == totals and user["recent_zero"] is zero,
               "近期三个连续结算日实绩或全零判断不符")


def _weather(data, users, source_root=None):
    """Read the observation batches and calculate the equal-city hourly series directly."""
    shown, focus = data["weather"], data["focus"]
    cutoff = _stamp(data["available_at"])
    refs = {d for key in ("daily", "shape", "peak_users") for k in focus[key] for d in users[k]["reference_dates"]}
    dates = [data["delivery_date"], *sorted(refs, reverse=True)]
    _check([r["date"] for r in shown["days"]] == dates and _stamp(shown["cutoff"]) == cutoff,
           "气象参考日期或实况截止错误")
    eligible = _stamp(weather_weights.WEIGHT_AVAILABLE_AT) <= cutoff
    _fields(shown, basis="equal_city_average" if eligible else None,
            weight_version=weather_weights.WEIGHT_VERSION if eligible else None)
    path = (ROOT if source_root is None else source_root) / "private-data/hainan/weather/database/weather_observations.csv.gz"
    cities = sorted(weather_weights.CITY_NAMES)
    days = set(map(date.fromisoformat, dates))
    batches = weather_archive.weather_batches(
        path, days, cutoff, cities, forecast=False, measurements=weather_archive.measurements,
        merge_conflicts=weather_archive.merge_measurements,
        day_cutoffs=dict.fromkeys(days, cutoff)) if eligible and path.is_file() else ()
    best = {}
    for stamp, source, cells in batches:
        day = stamp.isoformat()
        _check(_stamp(source["available_at"]) <= cutoff, "气象实况晚于结算资料可用时间")
        if day in best and best[day][0] == 2:
            continue
        fields = {name: [] for name, _, _ in weather_archive.FIELDS}
        with localcontext() as ctx:
            ctx.prec = 34
            for h in range(24):
                if all((city, h) in cells for city in cities):
                    for i, name in enumerate(fields):
                        column = [cells[city, h][i] for city in cities]
                        if None not in column:
                            fields[name].append(sum(column)/len(cities))
        lengths = list(map(len, fields.values()))
        rank = 2 if 24 in lengths else int(any(lengths))
        status = "available" if min(lengths) == 24 else "partial" if rank else "missing"
        if day not in best or rank > best[day][0]:
            best[day] = rank, source, status, fields["temperature_c"], fields["precipitation_mm"]
    for row in shown["days"]:
        _, source, status, temps, rain = best.get(row["date"], (0, {}, "missing", [], []))
        _fields(row, status=status, source_version=source.get("source_version"), available_at=source.get("available_at"))
        _check(_num(row["temperature_c"]) == (sum(temps)/24 if len(temps) == 24 else None)
               and _num(row["precipitation_mm"]) == (sum(rain) if len(rain) == 24 else None),
               "监测等权温度或降雨量不符")


def _anomalies(conn, data, day, snapshot, curves, states, source_root=None):
    _fields(data, reference_days=3)
    history = _references(conn, day, snapshot, states)
    users = _users(data["users"])
    for code, user in users.items():
        curve = curves[code]
        refs = history[code]
        _fields(user, status=states[code], reference_dates=list(refs), reference_count=len(refs),
                received_hours=24-curve.count(None))
        current = _sum(curve) if states[code] in ("complete", "zero") else None
        _check(_num(user["current_mwh"]) == current and _num(user["observed_mwh"]) == _sum(curve),
               "异常分析当前电量不符")
        flags = set()
        if states[code] in ("scope", "absent") and data["summary"]["status"] != "no_data":
            flags.add(states[code])
        if states[code] == "partial":
            flags.add("missing_hours" if None in curve else "daily_check")
        if all(v == 0 for v in curve):
            flags.add("zero")
        if any(v is not None and v < 0 for v in curve):
            flags.add("negative")
        changes = []
        shape, shifted = _shape(curve, refs)
        for i, row in enumerate(_hours(user["hours"])):
            _check(_num(row["current_mwh"]) == curve[i], "异常曲线时段错位")
            total = _sum(values[i] for values in refs.values()) if len(refs) == 3 else None
            mean = total / 3 if total is not None else None
            diff = (curve[i]*3 - total) / 3 if total is not None and curve[i] is not None else None
            _check(_num(row["reference_mwh"]) == mean and _num(row["difference_mwh"]) == diff, "逐时曲线差额不符")
            _check(_num(row["shape_difference_mwh"]) == shape[i], "逐时曲线形状差额不符")
            changes.append(diff)
        peak, amount = _peak(changes)
        shape_peak, shape_amount = _peak(shape)
        _fields(user, compared_hours=24-changes.count(None), peak_hour=peak, shape_peak_hour=shape_peak)
        _check(_num(user["hourly_absolute_difference_mwh"]) == _sum(v.copy_abs() for v in changes if v is not None)
               and _num(user["peak_difference_mwh"]) == amount and _num(user["shape_mwh"]) == shifted
               and _num(user["shape_peak_difference_mwh"]) == shape_amount, "曲线绝对差、形状或峰值不符")
        base = _sum(v for values in refs.values() for v in values) if len(refs) == 3 else None
        delta = current*3 - base if current is not None and base is not None else None
        rate = abs(delta)*100/abs(base) if delta is not None and base else None
        _check(_num(user["reference_mwh"]) == (base/3 if base is not None else None)
               and _num(user["difference_mwh"]) == (delta/3 if delta is not None else None)
               and _num(user["deviation_pct"]) == rate, "曲线日均差额或变化率不符")
        if delta is not None and base and abs(delta)*10 > abs(base):
            flags.add("high" if delta > 0 else "low")
        _check(set(user["flags"]) == flags, "曲线告警与原件计算结果不符")
    _focus(data["focus"], users)
    _recent(conn, data, day, snapshot["revision"], users, states)
    _weather(data, users, source_root)
    insufficient = sum(u["reference_count"] < 3 for u in data["users"])
    batch_missing = data["summary"]["status"] == "no_data"
    _fields(data["summary"], batch_missing=batch_missing, scope_users=sum(v == "scope" for v in states.values()),
            absent_users=0 if batch_missing else sum(v == "absent" for v in states.values()),
            flagged_users=sum(bool(u["flags"]) for u in data["users"]),
            compared_users=sum(u["compared_hours"] == 24 for u in data["users"]),
            insufficient_reference_users=insufficient)
    return {"users": len(curves), "insufficient_reference_users": insufficient}


def _cell(value):
    if value is None:
        return ""
    rounded = _num(value).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
    return "0.000" if not rounded else str(rounded)


def _row(rows, label, size=None):
    matches = [r for r in rows if r and r[0] == label and (size is None or len(r) == size)]
    _check(len(matches) == 1, f"日报缺少或重复 {label}")
    return matches[0]


def _input_notes(rows, source):
    labels = [r for r in rows if r and r[0] in ("预测输入台账", "平台逐户台账")]
    _check(labels == daily_csv_verify.ledger_notes(source), "台账输入日期、批次或使用口径不符")


def _report_text(value):
    """The two report CSVs escape even signed identifiers. Their amount cells stay numeric."""
    text = str(value)
    literal = text.startswith(("\t", "\n", "\r")) or text.lstrip().startswith(("=", "+", "-", "@"))
    return "'" + text if literal else text


def _reference_text(user):
    dates = "、".join(user["reference_dates"])
    if segments := user.get("reference_segments"):
        blocks = []
        for segment in segments:
            span = f"{segment['start_hour']:02d}:00–{segment['end_hour']:02d}:00"
            selected = "、".join(segment["reference_dates"]) or "无合格日"
            reason = f"（{segment['gap']}）" if segment.get("gap") else ""
            blocks.append(f"{span} {selected}{reason}")
        dates = "；".join(blocks)
    if ref := user.get("january_reference"):
        return (ref["basis"] + " · " + dates) if dates else ref["basis"]
    return f"按零预测（{user.get('zero_basis') or '交易员确认'}） {dates}" if user.get("zeroed") else dates


def _csv(path, source, *, actuals=None):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.reader(stream, strict=True))
    review = actuals is not None
    title = "复盘" if review else "预测"
    mode = source.get("mode")
    labels = {"official": {"正式采用"}, "trial": {"历史试算", "公开权重试算"},
              None: {"候选模型试算（未采用）" if review else "候选模型稿"}}
    _check(len(rows[0]) == 2 and rows[0][0] == title + "日报" and rows[0][1] in labels[mode], "日报类型或采用模式不符")
    _check(bool(_row(rows, title + "说明", 2)[1].strip()), "日报说明为空")
    meta = {"市场": "hainan", "组合": source["portfolio"], "交付日": source["delivery_date"],
            "单位": "MWh", "候选版本": source["candidate_id"], "冻结范围版本": source["roster_version"],
            "预测输入结算修订": source["settlement_revision"], "采用版本": source.get("adoption_id") or "",
            "确认人": source["actor"] if mode else "", "确认时间": source["confirmed_at"] if mode else "",
            "预测方法": source["method"], "资料截止时间" if mode and not review else "预测资料截止时间": source["cutoff"],
            "冻结户数" if mode and not review else "冻结用户数": len(source["users"])}
    if mode or review:
        meta["调整修订"] = source["revision"] if mode else ""
    if not mode or review:
        meta["预测输入结算快照"] = source["input"].get("snapshot_id") or ""
    if not mode and not review:
        meta["生成时间"] = source["generated_at"]
    for key in {"预测输入结算快照", "生成时间", "调整修订"} - meta.keys():
        _check(not any(r and r[0] == key for r in rows), f"日报存在非本版本的 {key}")
    for key, value in meta.items():
        # 交付日 and 调整修订 also label rows in the weather and adjustment tables.
        _check(_row(rows, key, 2) == [key, _report_text(value)], f"日报 {key} 不符")
    weather_index = rows.index(_row(rows, "天气日期"))
    _check(rows[weather_index + 1][0] == "交付日", "缺少交付日天气或缺项说明")
    if review:
        _review_tables(rows, source, *actuals)
    return rows


def _forecast_csv(path, source):
    rows = _csv(path, source)
    _input_notes(rows, source)
    adopted = bool(source.get("adoption_id"))
    header = ["时段起", "时段止"]
    if not adopted:
        header += ["应有户段", "模型覆盖户段", "模型缺口户段"]
    header += ["完整模型量", "模型已覆盖小计"]
    if adopted:
        header += ["补估量", "用户调整量", "分户调整后小计", "组合未分摊调整量"]
    header.append("采用量")
    _check(_row(rows, "时段起") == header, "预测日报时段表头不符")
    start = rows.index(header) + 1
    model = _model(source["users"])
    n = len(source["users"])
    missing = 0
    totals = []
    for i, h in enumerate(_hours(source["hours"])):
        subtotal, count = model[i]
        cells = [h["interval_start"], h["interval_end"]]
        if not adopted:
            cells.extend(map(str, [n, count, n-count]))
        values = [subtotal if count == n else None, subtotal]
        if adopted:
            values.extend(_num(h[k]) for k in ("estimate_mwh", "user_delta_mwh", "user_mwh", "group_delta_mwh"))
        values.append(_num(h.get("adopted_mwh")))
        missing += n-count
        totals.append(values)
        _check(rows[start+i] == [*cells, *map(_cell, values)], f"预测日报第 {i+1} 时段不符")
    sums = [_sum(col) for col in zip(*totals, strict=True)]
    if missing:
        sums[0] = None
    counts = [] if adopted else list(map(str, [24*n, 24*n-missing, missing]))
    _check(rows[start+24] == _row(rows, "全日合计") == ["全日合计", "", *counts, *map(_cell, sums)]
           and not rows[start+25], "预测日报全日合计或行数不符")
    counts = ["有模型的时段数", "已补估时段数"] if adopted else ["模型覆盖时段数"]
    roster_header = ["冻结用户", "计量范围", *counts, "合格参考日"]
    _check(_row(rows, "冻结用户") == roster_header, "预测日报冻结用户名单表头不符")
    roster_start = rows.index(roster_header) + 1
    expected = [[_report_text(u["user_code"]), _report_text(u["meter_scope"]), str(24-u["values"].count(None))]
                + ([str(24-u["estimates"].count(None))] if adopted else []) + [_reference_text(u)] for u in source["users"]]
    roster = rows[roster_start:roster_start+n]
    _check(sorted(roster) == sorted(expected) and not rows[roster_start+n], "预测日报冻结用户、覆盖时段或参考日不符")
    if adopted:
        edits = ["调整修订", "操作人", "操作时间", "用户或组合", "时段起", "调整方式", "本次输入量", "理由", "依据"]
        _check(rows[start+26] == edits == _row(rows, "调整修订", 9)
               and all(len(r) == 9 for r in rows[start+27:roster_start-2]) and not rows[roster_start-2],
               "预测日报调整明细表头或行数不符")
    else:
        gaps = [["模型缺口户号", "缺口时段起", "原因"]]
        for user in source["users"]:
            absent = [h["interval_start"] for h, v in zip(source["hours"], user["values"], strict=True) if v is None]
            if absent:
                gaps.append([_report_text(user["user_code"]), "、".join(absent), _report_text(user.get("gap") or "")])
        offset = roster_start+n+1
        _check(roster_start == start+27 and rows[offset:offset+len(gaps)] == gaps
               and not rows[offset+len(gaps)], "预测日报模型缺口或冻结用户行数不符")
    return {"mode": source.get("mode", "candidate"), "hours": 24, "model_missing_cells": missing}


def _review_members(rows, users, states, adopted):
    missing = sorted(code for code, status in states.items() if status in ("absent", "scope"))
    received = len(users)-len(missing)
    complete = all(v in ("complete", "zero") for v in states.values())
    label = "全部到件" if complete else "部分到件" if received else "暂无有效实绩"
    _check(_row(rows, "到件状态") == ["到件状态", label], "复盘到件状态不符")
    key = "final" if adopted else "values"
    predicted = sum(None not in u[key] for u in users.values())
    _check(_row(rows, "预计户数") == ["预计户数", str(len(users)), "有全天预测量户数", str(predicted),
                                    "本盘到件户数", str(received or ""), "两边均有户数", str(received or "")],
           "复盘预计或本盘到件户数不符")
    subtotal = _sum(_num(v) for code in missing for v in users[code][key]) if missing else Decimal(0)
    absent = [["仅预测名单", str(len(missing)), "已知电量（MWh）", _cell(subtotal)]]
    for code in missing:
        values = users[code][key]
        absent.append(["仅预测名单", _report_text(code), "有量时段", str(24-values.count(None)), "MWh",
                       _cell(_sum(map(_num, values)))])
    _check([r for r in rows if r[:1] == ["仅预测名单"]] == absent, "复盘仅预测名单或电量不符")


def _compare_ledger(row, label, expected):
    counts, amounts, rate = expected
    values = [*label, *map(str, counts), *map(_cell, amounts)]
    _check(row[:-1] == values and _num(row[-1] or None) == rate, "复盘可比户数、电量、改善量或偏差率不符")


def _review_tables(rows, source, curves, states):
    adopted = bool(source.get("adoption_id"))
    header = ["分时曲线（MWh）", *(f"{hour:02d}:00" for hour in range(24)), "口径或缺项", "全天"]
    _check(_row(rows, header[0]) == header, "复盘时段表头不符")
    first = rows.index(header) + 1
    labels = ["采用预测" if adopted else "原版模型预测", "结算实绩", "偏差（预测减实绩）"]
    if rows[first+3][:1] == ["暂计偏差（预测减已到实绩小计）"]:
        labels.extend(["暂计偏差（预测减已到实绩小计）", "暂计分时绝对偏差率（%）"])
    labels.extend(["分时结算有量户数", "分时绝对误差率（%）", "误差区间"])
    _check([r[0] for r in rows[first:first+len(labels)]] == labels
           and not any(r and r[0] == ("原版模型预测" if adopted else "采用预测") for r in rows),
           "复盘分时曲线行或采用口径不符")
    comparison = ["时段起", "时段止", "应到户段", "已到户段"]
    if adopted:
        comparison.extend(["分户可比户段", "模型可比户段", "已到账实绩小计", "全组实绩", "全组采用量", "全组采用偏差",
                           "组合未分摊调整量", "可比分户实绩", "可比分户调整后小计", "可比分户偏差", "模型可比实绩",
                           "可比模型量", "模型偏差", "模型可比户段的分户调整后小计", "分户调整绝对误差改善量",
                           "组合调整绝对误差改善量"])
    else:
        comparison.extend(["冻结范围实绩", "可比模型预测", "可比实绩", "模型偏差"])
    comparison.append("绝对误差率（%）")
    totals = ["时段起", "可比户", "排除户", "低估户", "低估合计", "高估户", "高估合计",
              "可比户人工改量", "分户净偏差", "未分摊组合调整", "同口径最终偏差"]
    contributors = ["时段起", "主要贡献户", "冻结模型", "分户预测", "结算实绩", "偏差", "参考日期"]
    edits = ["时段起", "调整对象", "类型", "调整值", "调整修订", "记录的理由", "依据来源"]
    gaps = ["时段起", "缺少有效实绩的冻结户号"]
    headers = [comparison, totals, contributors, edits, gaps]
    _check([r for r in rows if r[:1] == ["时段起"]] == headers, "复盘可比范围、归因或缺失户表头不符")
    start, summary, people, changes, missing = (rows.index(h) for h in headers)
    _check(summary == start+28 and people == summary+25 and not rows[start+26] and not rows[missing-1],
           "复盘时段明细行数不符")
    users = _users(source["users"])
    n = len(users)
    _review_members(rows, users, states, adopted)
    if not adopted:
        users = {k: u for k, u in users.items() if not u.get("gap") and None not in u["values"] and None not in curves[k]}
        _check(_row(rows, "固定可比户数") == ["固定可比户数", str(len(users)), "冻结户数", str(n)]
               and _row(rows, "固定可比户号") == ["固定可比户号", _report_text("、".join(sorted(users)))],
               "复盘固定可比名单不符")
    comparisons, attribution, ranked = daily_review_verify.expected_rows(source, users, curves)
    absent = []
    for i, hour in enumerate(source["hours"]):
        stamp = hour["interval_start"]
        codes = [u["user_code"] for u in source["users"] if curves[u["user_code"]][i] is None]
        if codes:
            absent.append([stamp, _report_text("、".join(codes))])
        _compare_ledger(rows[start+i+1], (stamp, hour["interval_end"]), comparisons[i])
        values = [str(v) if isinstance(v, int) else _cell(v) for v in attribution[i]]
        _check(rows[summary+i+1] == [stamp, *values], "复盘时段偏差归因户数或电量不符")
    _check(rows[start+25] == _row(rows, "全日合计"), "复盘全日合计错位")
    _compare_ledger(rows[start+25], ("全日合计", ""), comparisons[-1])
    _check(rows[missing+1:missing+1+len(absent)] == absent
           and rows[missing+1+len(absent)] == ["范围外到件户数", "0"], "复盘缺失户或范围不符")
    expected = [[stamp, _report_text(code), *map(_cell, amounts), refs] for stamp, code, amounts, refs in ranked]
    _check(rows[people+1:changes] == expected, "复盘主要贡献户排序、时段、电量或参考日期不符")
    _check(all(len(r) == len(edits) for r in rows[changes+1:missing-1])
           and (adopted or changes+2 == missing), "复盘调整行数不符")


def _review_csv(path, source, snapshot, curves, states):
    rows = _csv(path, source, actuals=(curves, states))
    _check(_row(rows, "业务盘") == ["业务盘", _report_text(source["portfolio"]), "实绩范围", "本盘冻结名单"],
           "复盘未按本盘冻结名单")
    for key, value in (("复盘结算修订", snapshot["revision"]), ("复盘结算快照", snapshot["snapshot_id"])):
        _check(_row(rows, key, 2)[1] == _report_text(value), f"{key} 不符")
    _check(_row(rows, "分时曲线（MWh）")[1:25] == [f"{i:02d}:00" for i in range(24)], "复盘时段错序")
    adopted = bool(source.get("adoption_id"))
    model = _model(source["users"])
    forecast = [_num(h["adopted_mwh"]) for h in source["hours"]] if adopted else [v for v, _ in model]
    counts, actual, errors, provisional = [], [], [], []
    n = len(curves)
    for i, col in enumerate(zip(*curves.values(), strict=True)):
        counts.append(n-col.count(None))
        measured = _sum(col)
        actual.append(measured)
        valid = adopted or model[i][1] == n
        diff = forecast[i]-measured if valid and measured is not None else None
        errors.append(diff if counts[-1] == n else None)
        provisional.append(diff if counts[-1] < n else None)
    full = all(status in ("zero", "complete") for status in states.values())
    model_full = adopted or all(count == n for _, count in model)
    # Settlement can be complete while the model has only a covered subtotal.
    notices = [row for row in rows if row[:1] == ["预测覆盖说明"]]
    expected = [] if model_full else [["预测覆盖说明", "预测缺户段仅展示已覆盖小计，缺项时段和全天不计算本盘偏差。"]]
    _check(notices == expected, "复盘预测覆盖说明与冻结户段不符")
    _check(_row(rows, "分时结算有量户数") == ["分时结算有量户数", *map(str, counts)], "复盘实绩户数不符")
    def compare(label, values, total):
        row = _row(rows, label, 27)
        _check(row[1:25] == list(map(_cell, values)) and row[-1] == _cell(total), f"复盘 {label} 不符")
    compare("采用预测" if adopted else "原版模型预测", forecast, _sum(forecast) if model_full else None)
    compare("结算实绩", actual, _sum(actual) if full else None)
    compare("偏差（预测减实绩）", errors, _sum(errors) if model_full and full else None)
    rates = [abs(e)*100/abs(a) if a and e is not None else None for a, e in zip(actual, errors, strict=True)]
    label = "暂计偏差（预测减已到实绩小计）"
    rate_label = "暂计分时绝对偏差率（%）"
    subtotal = _sum(forecast)-_sum(actual) if model_full and not full and None not in actual else None
    if any(v is not None for v in provisional) or subtotal is not None:
        compare(label, provisional, subtotal)
        pending = [abs(e)*100/abs(a) if a and e is not None else None for a, e in zip(actual, provisional, strict=True)]
        mixed = [v if v is not None else p for v, p in zip(rates, pending, strict=True)]
        overall = _sum(mixed)/24 if subtotal is not None and None not in mixed else None
        row = _row(rows, rate_label, 27)
        _check([_num(v or None) for v in row[1:25]] == pending and _num(row[-1] or None) == overall,
               "暂计分时或全天偏差率不符")
    else:
        _check(not any(r and r[0] in (label, rate_label) for r in rows), "无暂计依据却列出暂计偏差")
    row = _row(rows, "分时绝对误差率（%）", 27)
    mean = _sum(rates)/24 if None not in rates and full else None
    _check([_num(v or None) for v in row[1:25]] == rates and _num(row[-1] or None) == mean,
           "复盘逐时或全天平均绝对偏差率不符")
    return {"mode": source.get("mode", "candidate"), "hours": 24, "evaluable_hours": 24-errors.count(None),
            "missing_cells": 24*n-sum(counts), "model_missing_cells": sum(n-count for _, count in model),
            "trial": source.get("mode") == "trial" or not store.official_semantics(source.get("input", {}))}


def _algorithm_curve(batch, day):
    origin, curves = batch["origin"], batch["curves"]
    cutoff = _stamp(origin["cutoff"])
    _check(_stamp(batch["source"]["available_at"]) <= cutoff <= _stamp(batch["frozen_at"])
           and _stamp(batch["frozen_at"]).astimezone(LOCAL).date() < day, "前瞻资料时间或冻结时间越界")
    common = set.intersection(*(set(v) for v in curves.values()))
    method = daily_forward.method(batch)
    forecast = curves[method]
    _check(common and all(rows.keys() == forecast.keys() for key, rows in curves.items() if key != "manual"),
           "前瞻主方案与共同预测范围不一致")
    frozen = [_sum(map(_num, col)) for col in zip(*(forecast[u] for u in common), strict=True)]
    _check(len(frozen) == 24 and all(None not in seq for seq in forecast.values()), "前瞻缺少完整预测时段")
    expected = fingerprint([batch["portfolio"], origin, batch["kind"], batch["frozen_at"], method,
                            [format(v, "f") for v in frozen]])
    return "AF_hainan_" + expected, frozen


def _frozen_workbench(portfolio, day, identifier, revision, source_root=None, review_cutoff=None):
    """Live runs require today's primary batch. Recovery uses the archived primary's cutoff and ID."""
    root = (ROOT if source_root is None else source_root) / ".local/forecast-validation"
    scope = Scope("hainan", portfolio)
    pinned = _stamp(review_cutoff) if source_root is not None and review_cutoff is not None else None
    batches = []
    for folder in scope.folders(root, "batches"):
        for path in (folder / day.isoformat()).glob("*/forecast.json.gz"):
            batch = load_frozen(path)
            _fields(batch, market="hainan", portfolio=portfolio)
            _fields(batch["origin"], day=day.isoformat())
            if batch["kind"] == "daily" and (pinned is None or _stamp(batch["origin"]["cutoff"]) == pinned):
                batches.append(batch)
    _check(batches, "缺少本业务盘原始前瞻留样")
    if pinned is None:
        batches = [max(batches, key=lambda b: _stamp(b["origin"]["cutoff"]))]
    for batch in batches:
        expected, frozen = _algorithm_curve(batch, day)
        if identifier == expected:
            break
    else:
        raise _Mismatch("指定算法编号与当日主批冻结预测不符")
    batch_id = fingerprint([batch["origin"], "daily", batch["frozen_at"], list(batch["curves"])])
    scores = [scope.read_score(p, batch_id) for p in scope.scores(root, batch_id)]
    matches = [s for s in scores if s["revision"] == revision and not s.get("user_hourly_batch")]
    _check(matches, "指定修订无独立结算评分，不能以平台台账代替")
    return batch, frozen, matches[-1]


def _frozen_algorithm(portfolio, day, identifier, revision, source_root=None, review_cutoff=None):
    """Reproduce the selected ID from the immutable curves, without consulting the rolling report."""
    root = ROOT if source_root is None else source_root
    if not daily_forward.uses_noon(root, portfolio, day):
        return _frozen_workbench(portfolio, day, identifier, revision, source_root, review_cutoff)
    batch = daily_forward.noon_batch(root, day)
    expected, frozen = _algorithm_curve(batch, day)
    _check(expected == identifier and (review_cutoff is None or
           _stamp(review_cutoff) == _stamp(batch["origin"]["cutoff"])), "海南午间留样编号或截止不符")
    return batch, frozen, daily_forward.noon_score(root, batch, revision)


def _attribution(rows, forecast, actuals, selected, excluded):
    """Rank each user's signed daily net independently of their hourly high/low rankings."""
    totals_header = ["时段起", "可比户", "排除户", "低估户", "低估合计", "高估户", "高估合计",
                     "同户预测", "同户实绩", "同户偏差"]
    users_header = ["时段起", "主要贡献户", "方向", "预测电量", "实绩电量", "偏差"]
    _check([r for r in rows if r[:1] == ["时段起"]] == [totals_header, users_header], "同户归因表缺失或重复")
    first = rows.index(totals_header) + 1
    _check(rows.index(users_header) == first+25 and rows[first-2][:1] == ["时段偏差归因（MWh）"],
           "同户归因汇总行数不符")
    contributors = []
    for hour in range(25):
        label = f"{hour:02d}:00" if hour < 24 else "全天"
        amounts = {}
        for code in selected:
            pred = _num(forecast[code][hour]) if hour < 24 else _sum(map(_num, forecast[code]))
            actual = actuals[code][hour] if hour < 24 else _sum(actuals[code])
            amounts[code] = (pred, actual, pred-actual)
        summary = [label, str(len(selected)), str(excluded)]
        for sign, direction in ((-1, "低估"), (1, "高估")):
            cohort = [code for code, (_, _, error) in amounts.items() if error*sign > 0]
            cohort.sort(key=lambda code: (-abs(amounts[code][2]), code))
            summary.extend([str(len(cohort)), _cell(_sum(amounts[k][2] for k in cohort) or 0)])
            for code in cohort[:3]:
                contributors.append([label, _report_text(code), direction, *map(_cell, amounts[code])])
        summary.extend(_cell(_sum(column)) for column in zip(*amounts.values(), strict=True))
        _check(rows[first+hour] == summary, f"同户归因 {label} 户数或方向小计不符")
    _check(rows[rows.index(users_header)+1:] == contributors, "主要贡献户排序、归因方向或偏差不符")


def _algorithm_csv(path, identifier, batch, frozen, score, actuals, states):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.reader(stream, strict=True))
    method = daily_forward.method(batch)
    forecast = batch["curves"][method]
    origin = batch["origin"]
    common = set.intersection(*(set(v) for v in batch["curves"].values()))
    selected = {k for k in common if states[k] in ("complete", "zero")}
    missing = common - selected
    _check(selected and missing == set(score["issues"]) and score["covered"] == len(selected),
           "原始评分同户范围与指定修订计量记录不一致")
    status = "incomplete" if missing else "scored"
    _fields(score, status=status, frozen_at=batch["frozen_at"], origin=origin)
    label = "前瞻验证（未采用）"
    if method == daily_forward.NOON_METHOD:
        label = "海南午间 D+1 研究留样（未采用）"
        _check(rows[0][2] == "海南分层选日" and _row(rows, "评分来源") == ["评分来源", "结算原件"],
               "海南午间复盘算法或评分来源不符")
    _check(rows[0][:2] == ["复盘日报", label]
           and rows[0][3:] == ["hainan", _report_text(batch["portfolio"]), origin["day"], identifier], "前瞻复盘版本不符")
    meta = _row(rows, "资料截止")
    metadata = ["资料截止", "留样时间", "输入修订", "算法版本"]
    _check(len(meta) in (8, 10) and meta[::2] in (metadata, [*metadata, "机器学习分支"])
           and _stamp(meta[1]) == _stamp(origin["cutoff"]) and meta[3] == batch["frozen_at"]
           and meta[5] == str(origin["input_revision"]) and meta[7] == batch["methods"][method],
           "前瞻复盘批次资料不符")
    coverage = _row(rows, "交付名单")
    _check(coverage == ["交付名单", str(len(actuals)), "方法覆盖", str(len(forecast)), "同批可比户", str(len(common))],
           "前瞻覆盖户数不符")
    _check(_row(rows, "结算修订") == ["结算修订", str(score["revision"]), "复盘户数", str(len(selected)),
                                    "状态", "实绩不全" if missing else "已评分"],
           "前瞻复盘实绩口径错误")
    # A fully scored common cohort can still be smaller than the delivery roster.
    scope = "同户覆盖完整" if len(selected) == len(actuals) else "覆盖未齐"
    cohort = f"{len(common)} 户共同预测中仅按 {len(selected)} 户完整实绩"
    excluded = f"排除 {len(missing)} 户。"
    notices = (f"同户试算（{scope}），未采用。{cohort}计算偏差，{excluded}",
               f"同户试算，未采用。{cohort}，{excluded}")  # Earlier reports used counts alone.
    note = _row(rows, "复盘口径")
    _check(len(note) == 2 and note[1] in notices and _row(rows, "复盘分析", 2)[1].strip(),
           "未标明同户试算、覆盖缺口或复盘分析")
    header = _row(rows, "时段")
    _check(header == ["时段", "冻结预测 MWh", "同户预测 MWh", "同户实绩 MWh", "偏差 MWh", "偏差率 %"],
           "复盘预测、同户实绩或偏差列口径不符")
    start = rows.index(header) + 1
    scored = _hours(score["scores"][method]["hours"])
    rates, amounts = [], []
    for h in range(24):
        predicted = _sum(_num(forecast[u][h]) for u in selected)
        measured = _sum(actuals[u][h] for u in selected)
        error = predicted - measured
        rate = error*100/abs(measured) if measured else None
        values = [frozen[h], predicted, measured, error]
        _check([_num(scored[h][field]) for field in ("predicted_mwh", "actual_mwh", "error_mwh")] == values[1:],
               f"同户冻结评分第 {h+1} 时段与重新汇总不符")
        row = rows[start+h]
        _check(row[:5] == [f"{h:02d}:00", *map(_cell, values)] and len(row) == 6 and _num(row[5] or None) == rate,
               f"同户复盘第 {h+1} 时段预测、实绩、偏差或偏差率不符")
        rates.append(abs(rate) if rate is not None else None)
        amounts.append(values)
    totals = [_sum(col) for col in zip(*amounts, strict=True)]
    mean = _sum(rates) / 24 if None not in rates else None
    row = rows[start+24]
    _check(len(row) == 6 and row[:5] == ["全天", *map(_cell, totals)]
           and _num(row[-1] or None) == mean, "同户复盘全天合计或平均偏差率不符")
    gross = _sum(abs(v[2]) for v in amounts)
    wape = _sum(abs(v[3]) for v in amounts)*100/gross if gross else None
    metric = _row(rows, "全天偏差率取 24 段绝对偏差率均值")
    _check(rows[start+25] == metric and len(metric) == 3 and metric[1] == "组合 WAPE %"
           and _num(metric[2] or None) == wape and rows[start+26][:1] == ["复盘分析"], "复盘组合 WAPE 或时段行数不符")
    _attribution(rows, forecast, actuals, selected, len(missing))
    return {"mode": "algorithm_preview", "scope": "common", "common": len(common), "covered": len(selected),
            "model_missing_cells": (len(actuals)-len(common))*24,
            "missing_users": len(missing), "hours": 24, "error_mwh": _cell(totals[-1])}


def _algorithm_members(batch, roster):
    _fields(roster, roster_version=batch["origin"]["roster_version"])
    predicted = set(batch["curves"][daily_forward.method(batch)])
    _check(not predicted.intersection(batch["missing"]) and predicted.union(batch["missing"]) == set(roster["members"])
           and batch["members"] == len(roster["members"]), "前瞻冻结名单不符")


def _algorithm_score(score, snapshot, batch):
    _fields(score, snapshot_id=snapshot["snapshot_id"], kind=batch.get("kind", "daily"))
    _check(_stamp(snapshot["available_at"]) <= _stamp(score["as_of"]) <= _stamp(score["checked_at"]),
           "实绩可用时间与原始评分记录不符")


def _algorithm_review(conn, root, portfolio, review_date, algorithm_id, revision, review_cutoff, source_root=None):
    day = date.fromisoformat(str(review_date))
    batch, frozen, score = _frozen_algorithm(portfolio, day, algorithm_id, revision, source_root, review_cutoff)
    origin = batch["origin"]
    if review_cutoff is not None:
        _check(_stamp(origin["cutoff"]) == _stamp(review_cutoff), "算法复盘资料截止不符")
    for stamp, batch_id in origin.get("user_hourly_batches", {}).items():
        _receipt(conn, date.fromisoformat(stamp), batch_id, _stamp(origin["cutoff"]))
    roster = rosters.resolve(conn, "hainan", portfolio, day, _stamp(origin["cutoff"]), persist=False)
    _algorithm_members(batch, roster)
    checks, snapshot, curves, states = _settlement(conn, root, roster, origin["cutoff"], revision, source_root)
    _algorithm_score(score, snapshot, batch)
    checks["review.csv"] = _algorithm_csv(root / "review.csv", algorithm_id, batch, frozen, score, curves, states)
    return checks


def _files(root, unavailable):
    ahead = {"day_ahead.json", "forecast.csv"}
    optional = ahead | {"multi_day.json", "review.csv"}
    expected = optional | {"arrival.json", "anomalies.json"}
    missing = set(unavailable)
    _check(len(missing) == len(unavailable) and missing <= optional, "无效或重复的缺件声明")
    _check(not missing & ahead or ahead <= missing, "日前预测和预测日报须成对核验")
    names = {p.name for p in root.iterdir()}
    actual = names & expected
    _check(actual == expected - missing, "交付文件与缺件声明不符")
    views = {n.replace(".json", ".csv") for n in expected if n.endswith(".json")}
    if names & views:
        _check(names & views == {n.replace(".json", ".csv") for n in actual if n.endswith(".json")},
               "逐户明细表与主成果清单不符")
    _check(not root.is_symlink() and all((root / n).is_file() and not (root / n).is_symlink()
                                         for n in actual | (names & views)),
           "核验目录或文件类型异常")
    return missing


def _status(checks, missing):
    if missing:
        return "incomplete"
    indicators = ("trial", "missing_cells", "model_missing_cells", "missing_users", "incomplete_users",
                  "flagged_points", "unconfirmed_points", "unknown_points", "insufficient_reference_users")
    return "gaps" if any(row.get(key) for row in checks.values() for key in indicators) else "verified"


def verify(dsn, directory, *, portfolio, delivery_date, cutoff, period_id, period_start, period_end, period_cutoff,
           review_date, settlement_revision, candidate_id=None, review_candidate_id=None, review_adoption_id=None,
           market="hainan", adoption_id=None, review_algorithm_id=None, review_cutoff=None, unavailable=(),
           source_root=None, forecast_basis="scheduled_candidate"):
    """Check six files against externally selected targets. Never infer a version from the output directory."""
    checks = {}
    result = {"checks": checks, "status": "failed", "errors": [], "delivery": "unverified"}
    try:
        _check(market == "hainan", "仅支持海南业务盘核验")
        _check(forecast_basis in ("scheduled_candidate", "latest_candidate"), "未知的预测来源")
        latest = forecast_basis == "latest_candidate"
        if latest:
            start = date.fromisoformat(str(delivery_date))
            _check(candidate_id and not adoption_id and str(period_start) == str(start)
                   and valid_rolling_period(start, date.fromisoformat(str(period_end)))
                   and _stamp(cutoff) == _stamp(period_cutoff)
                   and _stamp(cutoff).astimezone(LOCAL).date() == start - timedelta(days=1),
                   "滚动版必须使用同一截止的日前候选和 2 至 7 天的多日区间")
        # During restore, originals, observations and scores must all come from the same recovery point.
        if source_root is not None:
            source_root = Path(source_root)
            _check(source_root.is_dir(), "恢复来源目录不存在")
        root = Path(directory)
        missing = _files(root, unavailable)
        versions = {"day_ahead.json": (candidate_id, adoption_id), "multi_day.json": (period_id,),
                    "review.csv": (review_algorithm_id, review_candidate_id, review_adoption_id)}
        for name, ids in versions.items():
            _check((name in missing) == all(v is None for v in ids), f"{name} 版本与缺件声明冲突")
        with read_snapshot(dsn, "hn_settlement") as conn:
            if "day_ahead.json" not in missing:
                if adoption_id is None:
                    _generation(conn, portfolio, delivery_date, cutoff, candidate_id, latest=latest)
                ahead = _prediction(conn, portfolio, str(delivery_date), candidate_id, adoption_id, cutoff)
                checks["day_ahead.json"] = _day_ahead(_json(root / "day_ahead.json"), ahead)
                daily_csv_verify.verify_view(root, "day_ahead.csv", ahead)
                checks["forecast.csv"] = _forecast_csv(root / "forecast.csv", ahead)
            if "multi_day.json" not in missing:
                period = _json(root / "multi_day.json")
                checks["multi_day.json"] = _period(conn, period, portfolio, period_id, str(period_start),
                                                   str(period_end), period_cutoff)
                daily_csv_verify.verify_view(root, "multi_day.csv", period)
            if "review.csv" in missing:
                day = date.fromisoformat(str(review_date))
                stamp = (_stamp(review_cutoff) if review_cutoff is not None else
                         datetime.combine(day - timedelta(days=1), _stamp(cutoff).astimezone(LOCAL).time(), LOCAL))
                _check(stamp.astimezone(LOCAL).date() < day, "复盘名单截止必须早于本地交割日")
                roster = rosters.resolve(conn, market, portfolio, day, stamp, persist=False)
                checks.update(_settlement(conn, root, roster, stamp, settlement_revision, source_root)[0])
            elif review_algorithm_id is not None:
                _check(review_adoption_id is None and review_candidate_id is None, "算法复盘不可混用候选或采用")
                checks.update(_algorithm_review(conn, root, portfolio, review_date, review_algorithm_id,
                                                settlement_revision, review_cutoff, source_root))
            else:
                past = _prediction(conn, portfolio, str(review_date), review_candidate_id, review_adoption_id,
                                   review_cutoff)
                roster = _one(conn, "SELECT frozen FROM portfolio.roster_versions WHERE roster_version=%s",
                              past["roster_version"])["frozen"]
                actuals, snapshot, curves, states = _settlement(
                    conn, root, roster, past["cutoff"], settlement_revision, source_root)
                checks.update(actuals)
                checks["review.csv"] = _review_csv(root / "review.csv", past, snapshot, curves, states)
        result["status"] = _status(checks, missing)
        if missing:
            result["unavailable"] = sorted(missing)
    except (_Mismatch, daily_csv_verify.TableMismatch) as exc:
        result["errors"].append(str(exc))
    except psycopg.Error as exc:
        preserve_transient(exc)
        result["errors"].append("只读验收快照不可用，检查连接、权限和数据版本")
    except (OSError, ValueError, ArithmeticError, TypeError, KeyError, IndexError, AttributeError, csv.Error) as exc:
        preserve_transient(exc)
        result["errors"].append("交付文件或来源记录缺失、字段格式异常，无法核验")
    return result


def recheck(dsn, directory, pilot_db=None, *, source_root=None):
    manifest = daily_archive.validate(directory, pilot_db)
    recorded = daily_archive.read(directory, "verification.json")
    current = verify(dsn, directory, source_root=source_root, **manifest["target"], unavailable=list(manifest["issues"]))
    if current["status"] != "failed" and current != recorded:
        raise DeliveryError("重新核验结果与归档记录不同，需逐项核对")
    return current
