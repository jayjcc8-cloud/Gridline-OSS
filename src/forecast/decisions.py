"""Versioned trader decisions on immutable candidate curves."""

from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
import json
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb

from ..migrations import ensure
from .inputs import record as record_inputs
from ..local_db import read_connection
from .storage import table_exists
from ..markets.registry import official_semantics, registered, require_enabled
from . import candidates
from ..amounts import exact_sum, input_mwh
from .reference_weather import draft_weather


class Conflict(ValueError):
    """The viewed revision or the submitted operation no longer matches."""

    def __init__(self, message, **changes):
        super().__init__(message)
        self.detail = {"message": message, **changes}


class ConfirmationExpired(Conflict):
    """The delivery window opened before the new decision could be recorded."""


def _scope(candidate):
    eligible = candidate["scope"] == "roster" and candidate.get("adoptable") is True
    intervals = candidate["hours"]
    # A historical reconstruction cannot become an official day-ahead decision.
    official = (eligible and intervals
                and datetime.fromisoformat(candidate["generated_at"])
                < datetime.fromisoformat(intervals[0]["interval_start"]))
    return (candidate["market"], candidate["portfolio"], candidate["delivery_date"],
            "official" if official else "trial")


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"请填写{label}")
    return value.strip()


def _items(items):
    if not isinstance(items, list) or not items:
        raise ValueError("请选择需要修改的用户或组合时段")
    normalized = []
    keys = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("调整项必须包含类型、时段和电量")
        kind = item.get("kind")
        if kind not in ("estimate", "user_target", "group_delta"):
            raise ValueError("不支持此调整类型")
        hour = item.get("hour")
        if type(hour) is not int:
            raise ValueError("时段编号应为整数")
        item_out = {"kind": kind, "hour": hour, "value": input_mwh(item.get("value"))}
        if kind == "group_delta":
            if item.get("user_code") is not None:
                raise ValueError("组合调整应留空用户")
            owner = _text(item.get("adjustment_key") or "default", "组合调整标识")
            item_out["adjustment_key"] = owner
        else:
            owner = _text(item.get("user_code"), "用户编码")
            item_out["user_code"] = owner
        key = (kind, owner, hour)
        if key in keys:
            raise ValueError("同一笔操作中包含重复的用户或组合调整时段")
        keys.add(key)
        normalized.append(item_out)
    return normalized


def _projection(conn, candidate, edits, current):
    hours = candidate["hours"]
    indexes = {h["hour"]: index for index, h in enumerate(hours)}
    count = len(hours)
    meter = candidate["input"]["meter_scope"]
    users = {}
    for row in candidate["users"]:
        users[row["user_code"]] = {
            **row, "estimate_allowed": row["meter_scope"] == meter,
            "estimates": [None] * count, "targets": [None] * count, "final": row["values"].copy(),
        }
    initial = (candidate.get("params") or {}).get("shutdown_users")
    if initial:
        edits = [{"revision": 0, "actor": "交易员", "source": "生成候选时手工标记",
                  "reason": "交付日停产", "edited_at": candidate["generated_at"], "items": [],
                  "shutdown": {"user_codes": initial, "stopped": True}}, *edits]
    stopped = {}
    saved_weather = None
    group = defaultdict(dict)
    for change in edits:
        shutdown = change.get("shutdown")
        if shutdown:
            saved_weather = change.get("reference_weather")
            for code in shutdown["user_codes"]:
                if candidate["scope"] != "roster" or code not in users or not users[code]["estimate_allowed"]:
                    raise ValueError("该户不在可调整的交付日代理名单中")
                if shutdown["stopped"]:
                    stopped[code] = {k: change[k] for k in ("revision", "reason", "source")}
                else:
                    stopped.pop(code, None)
        for item in change["items"]:
            hour = item["hour"]
            if hour not in indexes:
                raise ValueError("所选时段不在该候选的交付区间")
            index = indexes[hour]
            value = item["value"]
            kind = item["kind"]
            if kind == "group_delta":
                group[hour][item["adjustment_key"]] = value
                continue
            row = users.get(item["user_code"])
            if row is None or not row["estimate_allowed"]:
                raise ValueError("该用户未在冻结范围内，或其计量归属仍待核实")
            if item["user_code"] in stopped:
                raise ValueError("该户已标记交付日停产，请先恢复该户预测再调整时段")
            if kind == "estimate":
                if row["values"][index] is not None:
                    raise ValueError("该户段已有模型值，请使用用户调整")
                row["estimates"][index] = value
                if row["targets"][index] is None:
                    row["final"][index] = value
            else:
                if row["final"][index] is None:
                    raise ValueError("该户段缺少起始量，请先确认有依据的补估")
                row["targets"][index] = row["final"][index] = value
    # Apply the day decision after replaying the underlying hourly edits, so restoring a
    # user brings back the exact pre-stop targets, estimates and unresolved gaps.
    for code, decision in stopped.items():
        row = users[code]
        row["shutdown"] = decision
        for index, value in enumerate(row["final"]):
            row["estimates" if value is None else "targets"][index] = "0"
            row["final"][index] = "0"
    projected = []
    for index, h in enumerate(hours):
        model = [row["values"][index] for row in users.values()]
        estimates = [row["estimates"][index] for row in users.values()]
        final = [row["final"][index] for row in users.values()]
        missing = final.count(None)
        subtotal, modeled = exact_sum(final), exact_sum(model)
        estimated = exact_sum(estimates) or "0"
        start = exact_sum([modeled, estimated])
        delta = exact_sum([subtotal, Decimal(start).copy_negate()]) if subtotal is not None else None
        group_delta = exact_sum(group[h["hour"]].values()) or "0"
        adopted = exact_sum([subtotal, group_delta]) if users and not missing else None
        projected.append({
            **h, "model_mwh": modeled if users and None not in model else None,
            "model_subtotal_mwh": modeled, "model_count": len(model) - model.count(None),
            "estimated_count": len(estimates) - estimates.count(None), "estimate_mwh": estimated,
            "user_delta_mwh": delta, "user_mwh": subtotal, "group_delta_mwh": group_delta,
            "adopted_mwh": adopted, "missing": missing,
        })
    adopted = [h["adopted_mwh"] for h in projected]
    weather = saved_weather or draft_weather(conn, candidate, stopped)
    public_edits = [{k: v for k, v in change.items() if k != "reference_weather"} for change in edits]
    return {
        **candidate, "mode": _scope(candidate)[3], "revision": edits[-1]["revision"] if edits else 0,
        "current_adoption_id": current, "users": list(users.values()), "hours": projected, "adjustments": public_edits,
        **({"reference_weather": weather} if weather else {}),
        "user_subtotal_mwh": exact_sum(h["user_mwh"] for h in projected),
        "missing_cells": sum(h["missing"] for h in projected),
        "total_mwh": exact_sum(adopted) if None not in adopted else None,
    }


def _current_id(conn, scope):
    row = conn.execute("""
        SELECT adoption_id FROM forecast.adoptions
        WHERE market=%s AND portfolio=%s AND delivery_date=%s AND mode=%s
        ORDER BY sequence DESC LIMIT 1
    """, scope).fetchone()
    return row[0] if row else None


def current_adoption(dsn, market, portfolio, delivery_date, mode):
    with read_connection(dsn) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        if table_exists(conn, "adoptions"):
            current = _current_id(conn, (market, portfolio, delivery_date, mode))
            if current:
                return current
    label = "正式采用" if mode == "official" else "试算采用"
    raise candidates.VersionNotFound(f"{market} / {portfolio} 在 {delivery_date} 没有{label}记录")


def lock_scope(conn, scope):
    scope_key = json.dumps(scope, ensure_ascii=False)
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (scope_key,))


@contextmanager
def _session(dsn, candidate_id):
    # Candidates are immutable. All operations that modify a draft or switch the
    # current adoption for its market, group, day and mode share a transaction lock.
    candidate = candidates.read(dsn, candidate_id)
    scope = _scope(candidate)
    with psycopg.connect(dsn) as conn:
        ensure(conn, "forecast.adoptions")
        ensure(conn, "forecast.input_receipts")
        lock_scope(conn, scope)
        yield conn, candidate, _current_id(conn, scope)


def _edits(conn, candidate_id):
    rows = conn.execute("""
        SELECT revision, request_id, edited_at, command FROM forecast.adjustments
        WHERE candidate_id=%s ORDER BY revision
    """, (candidate_id,)).fetchall()
    return [{**cmd, "revision": rev, "request_id": req, "edited_at": at.astimezone(timezone.utc).isoformat()}
            for rev, req, at, cmd in rows]


def _check_revision(edits, expected, current):
    revision = edits[-1]["revision"] if edits else 0
    if type(expected) is not int or expected < 0:
        raise ValueError("需要打开草稿时看到的调整修订号")
    if revision != expected:
        raise Conflict(f"草稿已更新至修订 {revision}，请刷新并核对变更再提交",
                       current_revision=revision, current_adoption_id=current,
                       changes=[edit for edit in edits if edit["revision"] > expected])
    return revision


def draft(dsn, candidate_id, *, workflow=False):
    with read_connection(dsn) as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if not table_exists(conn, "candidates"):
            raise candidates.VersionNotFound("候选预测版本不存在")
        candidate = candidates.read_in_snapshot(conn, candidate_id)
        scope = _scope(candidate)
        exists = table_exists(conn, "adoptions")
        edits = _edits(conn, candidate_id) if exists else []
        if workflow:
            adoptions = _adoptions(conn, *scope) if exists else []
            current = adoptions[0]["adoption_id"] if adoptions else None
            return {**_projection(conn, candidate, edits, current), "workflow": {
                "generations": candidates.generation_history(conn, candidate_id), "adoptions": adoptions}}
        return _projection(conn, candidate, edits, _current_id(conn, scope) if exists else None)


def edit(dsn, candidate_id, *, expected_revision, request_id, actor, reason, source, items):
    request_id = _text(request_id, "操作标识")
    command = {
        "expected_revision": expected_revision, "actor": _text(actor, "操作人"),
        "reason": _text(reason, "调整理由"), "source": _text(source, "依据来源"),
        "items": _items(items),
    }
    return _save_edit(dsn, candidate_id, expected_revision, request_id, command)


def set_shutdown(dsn, candidate_id, *, expected_revision, request_id, actor, user_codes, stopped):
    if not isinstance(user_codes, list) or not user_codes or type(stopped) is not bool:
        raise ValueError("请选择停产或恢复预测的用户")
    codes = sorted({_text(code, "用户编码") for code in user_codes})
    command = {"expected_revision": expected_revision, "actor": _text(actor, "操作人"), "items": [],
               "reason": "交付日停产" if stopped else "恢复交付日预测", "source": "交易员手工判断",
               "shutdown": {"user_codes": codes, "stopped": stopped}}
    return _save_edit(dsn, candidate_id, expected_revision, _text(request_id, "操作标识"), command)


def _save_edit(dsn, candidate_id, expected_revision, request_id, command):
    with _session(dsn, candidate_id) as (conn, candidate, current):
        edits = _edits(conn, candidate_id)
        prior = conn.execute("""
            SELECT revision, current_at_edit, command FROM forecast.adjustments
            WHERE candidate_id=%s AND request_id=%s
        """, (candidate_id, request_id)).fetchone()
        if prior:
            if {k: v for k, v in prior[2].items() if k != "reference_weather"} != command:
                raise Conflict("此操作标识已用于不同内容")
            return _projection(conn, candidate, edits[:prior[0]], prior[1])
        revision = _check_revision(edits, expected_revision, current) + 1
        when = conn.execute("SELECT clock_timestamp()").fetchone()[0].astimezone(timezone.utc)
        edits.append({**command, "revision": revision, "request_id": request_id, "edited_at": when.isoformat()})
        state = _projection(conn, candidate, edits, current)
        if command.get("shutdown") and state.get("reference_weather"):
            command = {**command, "reference_weather": state["reference_weather"]}
        conn.execute("""
            INSERT INTO forecast.adjustments (candidate_id, revision, request_id, edited_at, command, current_at_edit)
            VALUES (%s,%s,%s,%s,%s,%s)
        """, (candidate_id, revision, request_id, when, Jsonb(command), current))
        inputs = dict(command, request_id=request_id, current_at_edit=current)
        record_inputs(conn, "adjustment", candidate_id, inputs, revision)
        return state


def _confirmation_time(conn):
    return conn.execute("SELECT clock_timestamp()").fetchone()[0].astimezone(timezone.utc)


def delivery_started(state, when):
    return bool(state["hours"]) and when >= datetime.fromisoformat(state["hours"][0]["interval_start"])


def confirmation_issues(state, when):
    messages = []
    if not state["users"] or not state["hours"]:
        messages.append("没有可供确认的用户或交付时段")
    if state["missing_cells"]:
        messages.append(f"仍有 {state['missing_cells']} 个未解释户段，请先补齐依据")
    if any(not row["estimate_allowed"] for row in state["users"]):
        messages.append("名单中存在待核实的计量范围")
    if state["mode"] == "official":
        if delivery_started(state, when):
            messages.append("交付已开始，正式日前采用已截止")
        if not official_semantics(state["market"], state["input"]):
            messages.append(f"此候选冻结的{registered(state['market']).name}结算口径尚未全部确认，请重新生成试算候选")
    return messages


def trial_reasons(state):
    if state["mode"] != "trial":
        return []
    reasons = []
    if state["scope"] != "roster":
        reasons.append("未使用交付日代理名单")
    if state.get("method") == candidates.SIMILAR_METHOD:
        reasons.append("相似日分时加权当前仅用于试算")
    if state.get("purpose") == "historical_replay":
        reasons.append("同星期回放仅用于试算")
    if state["hours"] and datetime.fromisoformat(state["generated_at"]) >= datetime.fromisoformat(
            state["hours"][0]["interval_start"]):
        reasons.append("候选生成时交付已开始")
    if not official_semantics(state["market"], state["input"]):
        reasons.append(f"{registered(state['market']).name}结算单位、时段、时区或到件时间尚未全部核定")
    if (state.get("params") or {}).get("weight_basis") in ("published_city_consumption", "roster_city_actuals"):
        reasons.append("本版气象权重仅用于试算")
    if not state["users"] or any(not u["estimate_allowed"] for u in state["users"]):
        reasons.append("交付日名单为空或计量范围待核实")
    return reasons or ["冻结的候选未满足正式采用条件，请复核选样方法与资料"]


def confirm(dsn, candidate_id, *, expected_revision, expected_current, request_id, actor,
            require_before_delivery=False):
    request_id = _text(request_id, "操作标识")
    actor = _text(actor, "确认人")
    command = {"expected_revision": expected_revision, "expected_current": expected_current, "actor": actor}
    with _session(dsn, candidate_id) as (conn, candidate, current):
        old = conn.execute("""
            SELECT command, snapshot FROM forecast.adoptions WHERE candidate_id=%s AND request_id=%s
        """, (candidate_id, request_id)).fetchone()
        if old:
            if old[0] != command:
                raise Conflict("此确认标识已用于不同内容")
            return old[1]
        edits = _edits(conn, candidate_id)
        _check_revision(edits, expected_revision, current)
        state = _projection(conn, candidate, edits, current)
        if current != expected_current:
            winner = conn.execute("""
                SELECT snapshot->'hours' FROM forecast.adoptions WHERE adoption_id=%s
            """, (current,)).fetchone()
            selected = {h["interval_start"]: h["adopted_mwh"] for h in winner[0]} if winner else {}
            changes = [{"interval_start": h["interval_start"], "proposed_mwh": h["adopted_mwh"],
                        "current_mwh": selected.get(h["interval_start"])}
                       for h in state["hours"] if selected.get(h["interval_start"]) != h["adopted_mwh"]]
            raise Conflict(f"当前采用已变更为 {current}，请刷新并核对差异",
                           current_adoption_id=current, current_revision=expected_revision, changes=changes)
        when = _confirmation_time(conn)
        # Enforce the caller's window on new writes only. A committed command keeps its original receipt.
        if require_before_delivery and delivery_started(state, when):
            raise ConfirmationExpired("交付已开始，本次确认已截止")
        issues = confirmation_issues(state, when)
        if issues:
            raise ValueError(issues[0])
        adoption_id = ("TR_" if state["mode"] == "trial" else "AD_") + uuid4().hex
        state.update(adoption_id=adoption_id, current_adoption_id=adoption_id, actor=actor,
                     confirmed_at=when.isoformat(),
                     request_id=request_id, previous_adoption_id=current)
        conn.execute("""
            INSERT INTO forecast.adoptions
                (adoption_id, candidate_id, market, portfolio, delivery_date, mode, request_id, command, snapshot)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """, (adoption_id, candidate_id, *_scope(candidate), request_id, Jsonb(command), Jsonb(state)))
        record_inputs(conn, "adoption", adoption_id, state)
        return state


def by_request(dsn, candidate_id, request_id):
    """Find a committed command even when a later adoption is current."""
    with read_connection(dsn) as conn:
        if table_exists(conn, "adoptions"):
            row = conn.execute("""
                SELECT snapshot FROM forecast.adoptions WHERE candidate_id=%s AND request_id=%s
            """, (candidate_id, request_id)).fetchone()
            if row:
                return row[0]


def read_adoption(dsn, adoption_id):
    with read_connection(dsn) as conn:
        exists = table_exists(conn, "adoptions")
        if exists:
            found = conn.execute("SELECT snapshot FROM forecast.adoptions WHERE adoption_id=%s", (adoption_id,)).fetchone()
            if found:
                require_enabled(found[0]["market"])
                return found[0]
    raise candidates.VersionNotFound("采用版本不存在")


def list_adoptions(dsn, market, portfolio=None, delivery_date=None, mode=None):
    with read_connection(dsn) as conn:
        if not table_exists(conn, "adoptions"):
            return []
        return _adoptions(conn, market, portfolio, delivery_date, mode)


def _adoptions(conn, market, portfolio, delivery_date, mode):
    rows = conn.execute("""
        SELECT adoption_id, candidate_id, revision, mode, actor, confirmed_at, total_mwh,
               row_number() OVER (PARTITION BY portfolio, delivery_date, mode ORDER BY sequence DESC) = 1
        FROM forecast.adoptions
        CROSS JOIN LATERAL jsonb_to_record(snapshot) AS receipt(
            revision jsonb, actor text, confirmed_at text, total_mwh text)
        WHERE market=%(market)s AND (%(portfolio)s::text IS NULL OR portfolio=%(portfolio)s)
          AND (%(day)s::date IS NULL OR delivery_date=%(day)s)
          AND (%(mode)s::text IS NULL OR mode=%(mode)s)
        ORDER BY sequence DESC
    """, {"market": market, "portfolio": portfolio, "day": delivery_date, "mode": mode}).fetchall()
    keys = ("adoption_id", "candidate_id", "revision", "mode", "actor", "confirmed_at", "total_mwh", "is_current")
    return [dict(zip(keys, row, strict=True)) for row in rows]


def history(dsn, candidate_id):
    return list_adoptions(dsn, *_scope(candidates.read(dsn, candidate_id)))


def recent_adoptions(conn, market):
    if not conn.execute("SELECT to_regclass('forecast.adoptions') AS relation").fetchone()["relation"]:
        return []
    return conn.execute("""
        SELECT portfolio, delivery_date, mode, adoption_id, candidate_id, snapshot->>'confirmed_at' AS confirmed_at,
        snapshot->>'actor' AS actor
        FROM forecast.adoptions WHERE market=%s ORDER BY sequence DESC LIMIT 50
    """, (market,)).fetchall()
