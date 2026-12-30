"""Versioned portfolio relationships from evidence-backed normalized source packets."""

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .scope import member_scope_issue as member_scope_issue, relation_active
from ..versions import fingerprint as _fingerprint
from ..markets.registry import market_weather_weights, settlement_schema
from ..migrations import ensure


HAINAN_MONTH_MEMBERS = "hainan_month_members"


class NoRosterBaseline(ValueError):
    """No baseline covers the requested date at this knowledge cutoff."""


def _text(obj, field):
    value = obj.get(field)
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"{field} 需要填写非空文本，首尾不能有空格")
    return value


def _cutoff(value):
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("获知时间及资料截止时间需要明确时区")
    return value.astimezone(timezone.utc).isoformat()


def _unique_fields(pairs):
    values = {}
    for name, value in pairs:
        if name in values:
            raise ValueError(f"名单 JSON 字段重复，请核对 {name}")
        values[name] = value
    return values


def _document(raw):
    try:
        doc = json.loads(raw, object_pairs_hook=_unique_fields)
        normalized = json.dumps(doc, ensure_ascii=False, allow_nan=False).encode()
    except (RecursionError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("请上传有效的 UTF-8 名单 JSON 文件") from error
    if b"\\u0000" in normalized:
        raise ValueError("名单内容包含空字符，请核对原件")
    if not isinstance(doc, dict):
        raise ValueError("名单资料需要 JSON 对象")
    for field in ("market", "portfolio", "batch_id", "kind", "evidence", "known_at_evidence"):
        _text(doc, field)
    settlement_schema(doc["market"])
    doc["known_at"] = _cutoff(datetime.fromisoformat(_text(doc, "known_at")))
    if doc["kind"] == "baseline":
        if "baseline_id" in doc:
            raise ValueError("全量基准使用自己的 batch_id；baseline_id 用于指定变更对应的基准")
        doc["baseline_date"] = date.fromisoformat(_text(doc, "baseline_date")).isoformat()
    elif doc["kind"] == "change":
        _text(doc, "baseline_id")
        if "baseline_date" in doc or doc["baseline_id"] == doc["batch_id"]:
            raise ValueError("变更必须引用独立全量基准的 batch_id")
    else:
        raise ValueError("kind 应为 baseline 或 change")
    records = doc.get("records")
    if not isinstance(records, list):
        raise ValueError("records 需要包含关系记录的数组，已确认空基准可给空数组")
    if doc.get("source") == HAINAN_MONTH_MEMBERS:
        month = _text(doc, "month")
        members = doc.get("members")
        if (doc["market"] != "hainan" or doc["kind"] != "change" or records
                or date.fromisoformat(month + "-01").isoformat() != month + "-01"
                or not isinstance(members, list) or not members
                or not all(isinstance(u, str) and u.strip() == u and u for u in members)
                or len(set(members)) != len(members)):
            raise ValueError("海南月度名单须提供月份和不重复的用户编码，不得改写合同关系")
    for row in records:
        if not isinstance(row, dict):
            raise ValueError("每条关系需要 JSON 对象")
        for field in ("relation_id", "user_code", "scope", "source_row"):
            _text(row, field)
        if "weather_city_id" in row or "weather_city_evidence" in row:
            if _text(row, "weather_city_id") not in market_weather_weights(doc["market"]).METER_CITIES:
                raise ValueError("广东计量用电城市请使用 GD_ 加六位地市代码")
            _text(row, "weather_city_evidence")
        if type(row.get("version")) is not int or row["version"] < 1:
            raise ValueError("关系 version 需要正整数")
        row["valid_from"] = date.fromisoformat(_text(row, "valid_from")).isoformat()
        if row.get("valid_to") is not None:
            row["valid_to"] = date.fromisoformat(_text(row, "valid_to")).isoformat()
            if row["valid_to"] <= row["valid_from"]:
                raise ValueError("valid_to 是首个无效日，应晚于 valid_from")
        row.setdefault("valid_to", None)
        if type(row.setdefault("cancelled", False)) is not bool:
            raise ValueError("cancelled 需要布尔值")
    return doc


def import_roster(dsn: str, path: Path) -> dict:
    raw = Path(path).read_bytes()
    doc = _document(raw)
    with psycopg.connect(dsn) as conn:
        lock_batches(conn)
        return save_batch(conn, doc, raw)


def lock_batches(conn):
    # Concurrent roster confirmations must serialize the preview check and insert.
    conn.execute("SELECT pg_advisory_xact_lock(hashtext('portfolio.roster_batches'))")
    ensure(conn, "portfolio.roster_batches")


def save_batch(conn, doc, raw):
    key = (doc["market"], doc["portfolio"], doc["batch_id"])
    saved = conn.execute("""
        INSERT INTO portfolio.roster_batches
            (market, portfolio, batch_id, kind, baseline_id, baseline_date, known_at,
             normalized_source_sha256, document)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT DO NOTHING RETURNING batch_id
    """, (*key, doc["kind"], doc.get("baseline_id", doc["batch_id"]),
          doc.get("baseline_date"), doc["known_at"], hashlib.sha256(raw).hexdigest(),
          Jsonb(doc))).fetchone()
    if not saved:
        previous = conn.execute("""
            SELECT document FROM portfolio.roster_batches
            WHERE market=%s AND portfolio=%s AND batch_id=%s
        """, key).fetchone()[0]
        if previous != doc:
            raise ValueError("这份名单批次号已有不同内容；勘误需要新批次及关系修订版本")
    return {"batch_id": doc["batch_id"], "kind": doc["kind"], "records": len(doc["records"]),
            "status": "imported" if saved else "unchanged"}


def latest_relations(batches):
    histories = defaultdict(list)
    for batch in batches:
        for row in batch["document"]["records"]:
            histories[row["relation_id"]].append({**row, "batch_id": batch["batch_id"]})
    for relation_id, changes in sorted(histories.items()):
        latest = max(row["version"] for row in changes)
        yield relation_id, [row for row in changes if row["version"] == latest]


def _freeze(batches, delivery_day):
    by_user = defaultdict(list)
    conflicts = {}
    active_relations = []
    # Apply the latest approved scope only to active relations in that delivery month.
    approvals = [b["document"] for b in batches if b["document"].get("source") == HAINAN_MONTH_MEMBERS]
    allowed = None
    if approvals:
        latest = max(d["known_at"] for d in approvals)
        current = [d for d in approvals if d["known_at"] == latest]
        if len(current) != 1:
            raise ValueError("同月同一获知时间有多份海南名单，请核定后重新登记")
        allowed = set(current[0]["members"])
    for relation_id, heads in latest_relations(batches):
        active = [row for row in heads if relation_active(row, delivery_day)]
        if not active or (allowed is not None and all(r["user_code"] not in allowed for r in active)):
            continue
        states = {(r["user_code"], r["scope"], r["valid_from"], r["valid_to"], r["cancelled"])
                  for r in heads}
        if len(states) > 1:
            for row in active:
                conflicts[row["user_code"]] = f"关系 {relation_id} 同一修订有不同内容"
        active_relations.extend(heads)
        for user, scope in {(r["user_code"], r["scope"]) for r in active}:
            by_user[user].append(scope)
    scopes, meter_owners = {}, defaultdict(list)
    for user, assigned in sorted(by_user.items()):
        if len(set(assigned)) != len(assigned) or ("settlement_user" in assigned and len(assigned) > 1):
            conflicts[user] = "同一户存在可能重复计量的代理关系"
        if len(set(assigned)) == 1:
            scopes[user] = assigned[0]
        for scope in set(assigned):
            if scope.startswith("meter:"):
                meter_owners[scope].append(user)
    for meter, owners in meter_owners.items():
        if len(owners) > 1:
            for user in owners:
                conflicts[user] = f"计量点 {meter} 同时归属多个用户"
    for user in conflicts:
        scopes.pop(user, None)
    return {
        "members": sorted(by_user), "scopes": scopes, "conflicts": conflicts,
        "metering_scopes": {user: sorted(set(items)) for user, items in by_user.items()},
        "relations": active_relations,
    }


def known_portfolios(conn, market, delivery_date, cutoff):
    with conn.cursor(row_factory=dict_row) as cur:
        if cur.execute("SELECT to_regclass('portfolio.roster_batches') AS id").fetchone()["id"] is None:
            return []
        rows = cur.execute("""
            SELECT DISTINCT portfolio FROM portfolio.roster_batches
            WHERE market=%s AND kind='baseline' AND baseline_date<=%s AND known_at<=%s
            ORDER BY portfolio
        """, (market, delivery_date, _cutoff(cutoff))).fetchall()
    return [row["portfolio"] for row in rows]


def _known_batches(conn, market, portfolio, last_date, cutoff):
    as_of = _cutoff(cutoff)
    with conn.cursor(row_factory=dict_row) as cur:
        ready = cur.execute("SELECT to_regclass('portfolio.roster_batches') AS table_id").fetchone()
        if ready["table_id"] is None:
            raise NoRosterBaseline("尚未收到可追溯的全量代理名单")
        batches = cur.execute("""
            SELECT batch_id, kind, baseline_id, baseline_date, document, normalized_source_sha256
            FROM portfolio.roster_batches WHERE market=%s AND portfolio=%s AND known_at<=%s
            AND (kind='change' OR baseline_date<=%s)
            ORDER BY batch_id COLLATE "C"
        """, (market, portfolio, as_of, last_date)).fetchall()
    return batches


def _resolve_known(conn, market, portfolio, delivery_date, cutoff, batches, *, persist=True):
    as_of = _cutoff(cutoff)
    baselines = [b for b in batches if b["kind"] == "baseline" and b["baseline_date"] <= delivery_date]
    if not baselines:
        raise NoRosterBaseline("资料截止时缺少覆盖该交付日的全量代理名单")
    latest = max(b["baseline_date"] for b in baselines)
    eligible = [b["batch_id"] for b in baselines if b["baseline_date"] == latest]
    if len(eligible) != 1:
        raise ValueError(f"同一基准日有多份全量名单，须核定关系后再冻结：{', '.join(eligible)}")
    base_id, = eligible
    selected = [b for b in batches if b["baseline_id"] == base_id
                and (b["document"].get("source") != HAINAN_MONTH_MEMBERS
                     or b["document"]["month"] == delivery_date.isoformat()[:7])]
    evidence = [{"batch_id": b["batch_id"], "kind": b["kind"],
                 "normalized_source_sha256": b["normalized_source_sha256"],
                 **{field: b["document"][field] for field in ("known_at", "known_at_evidence", "evidence")}}
                for b in selected]
    frozen = {"market": market, "portfolio": portfolio, "delivery_date": delivery_date.isoformat(),
              "cutoff": as_of, "baseline_id": base_id, "baseline_date": latest.isoformat(),
              "sources": evidence, **_freeze(selected, delivery_date.isoformat())}
    version = "roster_" + _fingerprint(frozen)
    frozen["roster_version"] = version
    if persist:
        conn.execute("""
            INSERT INTO portfolio.roster_versions (roster_version, frozen)
            VALUES (%s,%s) ON CONFLICT DO NOTHING
        """, (version, Jsonb(frozen)))
    return frozen


def resolve(conn, market: str, portfolio: str, delivery_date: date, cutoff: datetime, *, persist=True) -> dict:
    """Freeze the full baseline and its amendments known at cutoff."""
    batches = _known_batches(conn, market, portfolio, delivery_date, cutoff)
    return _resolve_known(conn, market, portfolio, delivery_date, cutoff, batches, persist=persist)


def delivery_roster(conn, market, portfolio, delivery_date, cutoff, roster_version, *, persist=False):
    """Only an explicit frozen version may replay a roster received after the cutoff."""
    if roster_version is None:
        return resolve(conn, market, portfolio.strip(), delivery_date, cutoff, persist=persist)
    roster = read_version(conn, roster_version)
    if (roster["market"], roster["portfolio"], roster["delivery_date"]) != (
            market, portfolio.strip(), delivery_date.isoformat()):
        raise ValueError("名单版本与所选市场、组合或交付日不一致")
    return roster


def latest_knowledge_cutoff(conn, market: str, portfolio: str) -> datetime:
    """Time at which every registered batch for a portfolio is known.

    A late roster can still describe who was active on an earlier delivery day.
    Correction replays resolve at this stable time instead of pretending the
    roster was known before it arrived.
    """
    with conn.cursor(row_factory=dict_row) as cur:
        if cur.execute("SELECT to_regclass('portfolio.roster_batches') AS id").fetchone()["id"] is None:
            raise NoRosterBaseline("尚未收到可追溯的全量代理名单")
        row = cur.execute("""
            SELECT max(known_at) AS known_at FROM portfolio.roster_batches
            WHERE market=%s AND portfolio=%s
        """, (market, portfolio)).fetchone()
    if row is None or row["known_at"] is None:
        raise NoRosterBaseline("尚未收到可追溯的全量代理名单")
    return row["known_at"]


def resolve_latest(conn, market: str, portfolio: str, delivery_date: date, *, persist=True) -> dict:
    """Resolve the membership of a delivery day from every registered batch.

    Use only for a retrospective correction: the returned roster records when its
    sources became known, so the caller can show that a late roster was applied to
    an earlier prediction cutoff.
    """
    cutoff = latest_knowledge_cutoff(conn, market, portfolio)
    return resolve(conn, market, portfolio, delivery_date, cutoff, persist=persist)


def resolve_span(conn, market, portfolio, start_date, end_date, cutoff, *, persist=True):
    """Membership only changes at known baseline or relationship effective boundaries."""
    batches = _known_batches(conn, market, portfolio, end_date, cutoff)
    baselines = [b["baseline_date"] for b in batches if b["kind"] == "baseline"]
    if not baselines:
        raise NoRosterBaseline("资料截止时缺少覆盖该期间的全量代理名单")
    boundaries = {start_date, *baselines}
    for batch in batches:
        if batch["document"].get("source") == HAINAN_MONTH_MEMBERS:
            first = date.fromisoformat(batch["document"]["month"] + "-01")
            boundaries.update((first, (first + timedelta(days=31)).replace(day=1)))
        for row in batch["document"]["records"]:
            boundaries.add(date.fromisoformat(row["valid_from"]))
            if row["valid_to"]:
                boundaries.add(date.fromisoformat(row["valid_to"]))
    return {
        day: _resolve_known(conn, market, portfolio, day, cutoff, batches, persist=persist)
        if day >= min(baselines) else None
        for day in sorted(boundaries) if start_date <= day <= end_date
    }


def read_version(conn, roster_version: str) -> dict:
    with conn.cursor(row_factory=dict_row) as cur:
        ready = cur.execute("SELECT to_regclass('portfolio.roster_versions') AS table_id").fetchone()
        if ready["table_id"] is None:
            raise ValueError("名单版本不存在")
        row = cur.execute("SELECT frozen FROM portfolio.roster_versions WHERE roster_version=%s",
                          (roster_version,)).fetchone()
    if row is None:
        raise ValueError("名单版本不存在")
    return row["frozen"]


def recent_imports(conn, market):
    if not conn.execute("SELECT to_regclass('portfolio.roster_batches') AS relation").fetchone()["relation"]:
        return []
    return conn.execute("""
        SELECT portfolio, batch_id, kind, known_at, imported_at, jsonb_array_length(document->'records') AS records
        FROM portfolio.roster_batches WHERE market=%s ORDER BY imported_at DESC LIMIT 50
    """, (market,)).fetchall()


def roster_days(conn, market, portfolio, start_date, end_date, cutoff):
    """Expand membership boundaries, without treating a boundary ID as another day's frozen ID."""
    try:
        changes = resolve_span(conn, market, portfolio, start_date, end_date, cutoff, persist=False)
    except NoRosterBaseline:
        changes = {}
    roster = None
    for offset in range((end_date - start_date).days + 1):
        day = start_date + timedelta(days=offset)
        roster = changes.get(day, roster)
        yield day, roster
