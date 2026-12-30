"""Inspect delivery membership and approve evidence packets without changing frozen versions."""

import itertools
from collections import defaultdict
from datetime import date, datetime
from hashlib import sha256

import psycopg

from ..markets import LOCAL, meter_scope
from ..markets.registry import require_enabled
from ..versions import fingerprint
from . import rosters
from .scope import relation_active, sample_scope_issues


class PreviewChanged(ValueError):
    pass


def _at(conn, market, portfolio, day, cutoff, batches):
    try:
        return rosters._resolve_known(conn, market, portfolio, day, cutoff, batches, persist=False)
    except rosters.NoRosterBaseline:
        return None


def _rows(roster):
    result = defaultdict(list)
    if roster:
        for row in roster["relations"]:
            if not relation_active(row, roster["delivery_date"]):
                continue
            result[row["user_code"]].append(
                {
                    key: row[key]
                    for key in ("relation_id", "scope", "valid_from", "valid_to", "version", "batch_id")
                }
            )
    return result


def compare(before, after, market):
    left, right = _rows(before), _rows(after)
    issues = sample_scope_issues(after, meter_scope(market)) if after else {}
    changes = []
    for code in sorted(left.keys() | right.keys()):
        status = (
            "added"
            if code not in left
            else "removed"
            if code not in right
            else "changed"
            if left[code] != right[code]
            else "same"
        )
        changes.append(
            {
                "user_code": code,
                "status": status,
                "before": left.get(code, []),
                "after": right.get(code, []),
                "issue": issues.get(code),
            }
        )
    return {
        "before": len(left) if before else None,
        "after": len(right) if after else None,
        "issues": len(issues),
        "rows": changes,
    }


def overview(conn, market, portfolio, day, target, cutoff):
    try:
        batches = rosters._known_batches(conn, market, portfolio, max(day, target), cutoff)
    except rosters.NoRosterBaseline:
        batches = []
    before, after = (_at(conn, market, portfolio, d, cutoff, batches) for d in (day, target))
    return {
        **compare(before, after, market),
        "day": day,
        "target": target,
        "cutoff": cutoff,
        "sources": after["sources"] if after else [],
        "baseline": after["baseline_id"] if after else None,
    }


def _prospective(doc, digest, batches, target):
    base = doc.get("baseline_id", doc["batch_id"])
    if doc["kind"] == "change" and not any(b["kind"] == "baseline" and b["batch_id"] == base for b in batches):
        raise ValueError("找不到变更引用的全量名单，请先导入对应基准")
    versions = {}
    for batch in batches:
        if batch["baseline_id"] == base:
            for row in batch["document"]["records"]:
                key = row["relation_id"]
                versions[key] = max(row["version"], versions.get(key, 0))
    seen = set()
    for row in doc["records"]:
        key = row["relation_id"]
        if key in seen or row["version"] <= versions.get(key, 0):
            raise ValueError(f"关系 {key} 重复或修订号未递增，请检查原件")
        seen.add(key)
    added = {
        "document": doc,
        "baseline_id": base,
        "kind": doc["kind"],
        "batch_id": doc["batch_id"],
        "baseline_date": date.fromisoformat(doc["baseline_date"]) if doc["kind"] == "baseline" else None,
        "normalized_source_sha256": digest,
    }
    if added["baseline_date"] and added["baseline_date"] > target:
        raise ValueError("请把核对日调整到新基准日或之后")
    return sorted([*batches, added], key=lambda b: b["batch_id"])


def _check_intervals(batches, baseline_id, market):
    """Check the whole effective span, including changes after the preview date."""
    selected = [b for b in batches if b["baseline_id"] == baseline_id]
    start = next(b["baseline_date"] for b in selected if b["kind"] == "baseline")
    later = [b["baseline_date"] for b in batches if b["kind"] == "baseline" and b["baseline_date"] > start]
    stop = min(later).isoformat() if later else None
    expected = meter_scope(market)
    intervals = defaultdict(list)
    for relation, heads in rosters.latest_relations(selected):
        if len(heads) != 1:
            raise ValueError(f"关系 {relation} 有多个最新版本，请先核定")
        row = heads[0]
        first = max(row["valid_from"], start.isoformat())
        end = row["valid_to"]
        if row["cancelled"] or (stop and first >= stop) or (end and end <= first):
            continue
        if row["scope"] != expected:
            raise ValueError(f"关系 {relation} 在 {first} 的计量范围与市场不一致")
        intervals[row["user_code"]].append((first, end))
    for code, spans in intervals.items():
        spans.sort(key=lambda span: span[0])
        for previous, current in itertools.pairwise(spans):
            if previous[1] is None or current[0] < previous[1]:
                raise ValueError(f"用户 {code} 在 {current[0]} 存在重叠的代理关系，请核对起止日")


def import_packet(dsn, market, portfolio, target, packet, *, expected=None):
    """Only confirmation writes. The digest pins the exact file, target date and all prior batches."""
    if not isinstance(target, date):
        raise ValueError("请指定名单核对日")
    return _apply(dsn, packet.encode("utf-8"), market, portfolio, target, expected)


def load_initial(dsn, path):
    """Load retained packets without inventing a preview day or bypassing interval checks."""
    return _apply(dsn, path.read_bytes(), None, None, None, None)


def _apply(dsn, raw, market, portfolio, target, expected):
    initial = target is None
    if len(raw) > 5_000_000:
        raise ValueError("名单 JSON 文件不得超过 5 MB")
    doc = rosters._document(raw)
    if initial:
        market, portfolio = doc["market"], doc["portfolio"]
        require_enabled(market)
    if market != doc["market"] or portfolio != doc["portfolio"]:
        raise ValueError("文件市场或代理组与页面不一致")
    if datetime.fromisoformat(doc["known_at"]) > datetime.now(LOCAL):
        raise ValueError("获知时间不能在未来")
    digest = sha256(raw).hexdigest()
    with psycopg.connect(dsn) as conn:
        if initial or expected is not None:
            rosters.lock_batches(conn)
        else:
            conn.execute("SET TRANSACTION READ ONLY")
        now = datetime.now(LOCAL)
        try:
            batches = rosters._known_batches(conn, market, portfolio, date.max, now)
        except rosters.NoRosterBaseline:
            batches = []
        existing = next((b for b in batches if b["batch_id"] == doc["batch_id"]), None)
        if existing:
            if existing["document"] != doc:
                raise PreviewChanged("批次已有不同内容，请使用新批次号重新核对")
            return {"status": "unchanged", "batch_id": doc["batch_id"], "records": len(doc["records"])}
        if initial:
            proposed = _prospective(doc, digest, batches, date.max)
            _check_intervals(proposed, doc.get("baseline_id", doc["batch_id"]), market)
            return rosters.save_batch(conn, doc, raw)
        token = fingerprint([digest, target.isoformat(), [b["normalized_source_sha256"] for b in batches]])
        if expected is not None and expected != token:
            raise PreviewChanged("名单或文件已变化，请重新预览")
        proposed = _prospective(doc, digest, batches, target)
        before, after = (_at(conn, market, portfolio, target, now, state) for state in (batches, proposed))
        if not after or doc["batch_id"] not in {s["batch_id"] for s in after["sources"]}:
            raise ValueError("核对日未使用此基准，请改选该批次适用的日期")
        result = compare(before, after, market)
        if not result["issues"]:
            _check_intervals(proposed, after["baseline_id"], market)
        if expected is None:
            return {
                **result,
                "token": token,
                "status": "preview",
                "batch_id": doc["batch_id"],
                "records": len(doc["records"]),
                "evidence": doc["evidence"],
                "known_at": doc["known_at"],
            }
        if result["issues"]:
            raise ValueError("请先解决核对日名单的计量冲突或范围不匹配")
        return rosters.save_batch(conn, doc, raw)
