"""Project verified Hainan retail receipts into the existing, as-of roster journal."""

from collections import Counter, defaultdict
from datetime import date, timedelta
from hashlib import sha256
import json

import psycopg
from psycopg.rows import dict_row

from ..markets import LOCAL
from ..markets.hainan import profile_roster, store
from ..upstream.datasets import CONTRACT_YEARS
from ..versions import fingerprint
from . import hainan_identity as identity, management, rosters


# December is a separately reconciled portfolio. Its contracts are not its roster.
START = date(2027, 1, 1)
PREVIOUS_YEAR = f"retail_contracts_{START.year - 1}"
BASE = profile_roster.CONTRACT_BASE
PORTFOLIO = profile_roster.PORTFOLIO
SOURCE = "hainan_retail_contracts_v1"
_RELEASED = {"已解除", "已解约", "已终止", "解除生效", "解除成功"}
_PENDING = {"解除中", "待解除", "待确认", "待审核", "审核中", "申请中", "已申请", "待审批"}
_INACTIVE = {"已撤销", "已作废", "已取消"}
_REASONS = {
    "contract_receipts_unverified": "两年合同快照未通过完整性核验",
    "manual_baseline": "同日已有人工名单",
    "foreign_relation": "合同名单中有其他来源或冲突的关系",
    "active_contract_missing": "履约中合同缺行",
    "invalid_term": "合同日期异常",
    "overlap": "合同时段重叠",
    "release_date_missing": "缺解除生效日",
    "release_date_invalid": "解除生效日异常",
    "release_unverified": "解除状态待核",
    "release_pending": "解除申请未确认",
    "linked_change": "同一合同换户待核",
    "identity_unverified": "合同主体衔接待核",
    "unconfirmed": "合同未确认",
}


def _held(reason):
    return dict(status="held", reason=reason, warning=f"海南预测名单暂未更新，{_REASONS[reason]}。")


def _snapshots(conn, now):
    """A batch is authoritative only if its whole current projection matches its receipt."""
    with conn.cursor(row_factory=dict_row) as cur:
        rows = cur.execute("""
            WITH current_contracts AS (
                SELECT product_year, batch_id, count(*) AS n,
                       bool_and(payload @> jsonb_build_object(
                           'contract_no',contract_no,'user_code',user_code,'user_name',user_name,
                           'status',status,'start_date',start_date,'end_date',end_date)) AS consistent,
                       jsonb_agg(payload ORDER BY contract_no COLLATE "C") AS records
                FROM upstream_data.retail_contracts GROUP BY product_year, batch_id
            )
            SELECT c.*, b.dataset, b.fetched_at, b.row_count, b.content_sha256,
                   c.records = b.payload AS matches
            FROM current_contracts c JOIN upstream_data.sync_batches b ON b.id = c.batch_id
            ORDER BY c.product_year, c.batch_id
        """).fetchall()
    if len(rows) != len(CONTRACT_YEARS) or {r["dataset"] for r in rows} != CONTRACT_YEARS.keys():
        return None
    for r in rows:
        if (r["product_year"] != CONTRACT_YEARS[r["dataset"]] or not r["consistent"] or not r["matches"]
                or r["n"] != r["row_count"] or r["fetched_at"] > now
                or fingerprint(dict(schema=1, dataset=r["dataset"], rows=r["records"])) != r["content_sha256"]):
            return None
    sellers = {item.get("seller") for r in rows for item in r["records"]}
    return rows if len(sellers) == 1 and all(sellers) else None


def _term(item, *, first=START):
    """Contract end is inclusive. 解除生效日期 is the first unserved day."""
    try:
        start = date.fromisoformat(item["start_date"])
        end = date.fromisoformat(item["end_date"]) + timedelta(days=1)
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError("invalid_term") from exc
    status, release = item["status"], item.get("release_status")
    if end <= start:
        raise ValueError("invalid_term")
    if end <= first or status in _INACTIVE:
        return None
    if status not in {"已确认", "已变更", "已生效"} | _RELEASED:
        raise ValueError("unconfirmed")
    effective = item.get("release_date")
    if status in _RELEASED or release in _RELEASED | {"已确认", "已生效"} or (effective and not release):
        if not effective:
            raise ValueError("release_date_missing")
        try:
            end = min(end, date.fromisoformat(effective))
        except (TypeError, ValueError) as exc:
            raise ValueError("release_date_invalid") from exc
    elif release and release not in _PENDING | {"未解除", "未申请", "已驳回", "已撤回", "已拒绝"}:
        raise ValueError("release_unverified")
    return (str(start), str(end)) if end > max(first, start) else None


def _profiles(conn, now):
    try:
        dec = rosters.resolve(conn, "hainan", PORTFOLIO, START - timedelta(days=1), now, persist=False)
    except rosters.NoRosterBaseline:
        return {}
    return profile_roster.active_profiles(dec)


def _profile(item, profile):
    name = item["user_name"]
    if name not in profile.get("source_names", ()):
        return {"source_names": [name]}
    fields = ("source_names", "city", "city_id", "industry", "account_cities")
    return {k: profile[k] for k in fields if k in profile}


def _year_end(records):
    """Check expired rows from the previous year, including terms ending before December 31."""
    result = {}
    for item in records:
        code = item["user_code"]
        try:
            term = _term(item, first=START.replace(year=START.year-1))
        except ValueError:
            result[code] = None
        else:
            if term and term[1] <= str(START):
                result[code] = item if code not in result else None
    return result


def _covered_renewal(dates, items, previous, originals):
    """A second annual contract adds no load days to an unchanged, verified carryover."""
    if len(dates) != 2 or not originals:
        return None
    for (start, stop, key), (other_start, other_stop, other) in (dates, dates[::-1]):
        old = previous.get(key)
        if (old and not old["cancelled"] and not old["profile"].get("history_review")
                and originals.get(key) == items[key] and old["valid_to"] == stop
                and key == identity.relation_id(PREVIOUS_YEAR, items[key])
                and other == identity.relation_id(f"retail_contracts_{START.year}", items[other])
                and other not in previous and start <= other_start and other_stop <= stop
                and identity.same_load_customer(items[key], items[other])):
            return other
    return None


def _records(snapshots, previous, profiles, today, *, originals=None, year_end=()):
    """Project a receipt. Without pinned originals a changed old row cannot establish continuity."""
    desired, issues, seen = {}, {}, set()
    items, prior_year = {}, _year_end(year_end)
    pending, warnings = {}, {}
    linked = defaultdict(set)
    for batch in snapshots:
        if batch["dataset"] == PREVIOUS_YEAR:
            for code, item in _year_end(batch["records"]).items():
                if code not in prior_year:
                    prior_year[code] = item
                elif not identity.same_year_end(prior_year[code], item):
                    prior_year[code] = None
        for item in batch["records"]:
            # A contract can be amended in place or replaced by a new number.
            # Do not export contract numbers, credit identifiers or prices to roster snapshots.
            key = identity.relation_id(batch["dataset"], item)
            seen.add(key)
            code = item["user_code"]
            old = previous.get(key)
            if old and not old["cancelled"] and old["user_code"] != code:
                linked[code].add(old["user_code"])
                linked[old["user_code"]].add(code)
            try:
                term = _term(item)
            except ValueError as exc:
                # A pending renewal must not hide a confirmed change to the old
                # contract. Keep an existing relation if its own status is unclear.
                if str(exc) == "unconfirmed" and key not in previous:
                    pending[code] = "unconfirmed"
                else:
                    issues[code] = str(exc)
                continue
            if not term:
                continue
            if item.get("release_status") in _PENDING and item["status"] not in _RELEASED:
                warnings[code] = "release_pending"
            items[key] = item
            desired[key] = dict(
                relation_id=key, user_code=code, scope=store.METER_SCOPE,
                source_row=identity.source_row(batch["dataset"], item),
                valid_from=term[0], valid_to=term[1], cancelled=False,
                profile=_profile(item, profiles.get(code, {})),
            )

    spans = defaultdict(list)
    for key, row in desired.items():
        spans[row["user_code"]].append((max(str(START), row["valid_from"]), row["valid_to"], key))
    ignored = set()
    for code, dates in spans.items():
        dates.sort()
        if any(a[1] > b[0] for a, b in zip(dates, dates[1:])):
            duplicate = _covered_renewal(dates, items, previous, originals)
            if duplicate and code not in pending and code not in linked and code not in issues:
                ignored.add(duplicate)
                warnings[code] = "overlap_counted_once"
            else:
                issues[code] = "overlap"

    for key, old in previous.items():
        if key in desired or old["cancelled"]:
            continue
        code = old["user_code"]
        if key not in seen and code in pending and code not in spans:
            issues.setdefault(code, "unconfirmed")
            continue
        # A withdrawn future commitment can disappear from a complete export. For a
        # running contract, absence alone is not evidence of a dated termination.
        first, stop = max(str(START), old["valid_from"]), old["valid_to"]
        if key not in seen and first <= today:
            # A new number can supersede the old term only in its own window.
            # An expired fragment cannot terminate service or veto a later renewal.
            replacements = []
            for start, end, other in spans.get(code, ()):
                if end <= first or start > stop:
                    continue
                if end <= today and end < stop:
                    ignored.add(other)
                    warnings[code] = "active_contract_missing" if today < stop else "overlap"
                else:
                    replacements.append(start)
            if not replacements:
                if today < stop:
                    warnings[code] = "active_contract_missing"
                continue
            replacement = min(replacements)
            if first < replacement:
                desired[key] = {**old, "valid_to": replacement}
                continue
        desired[key] = {**old, "cancelled": True}

    review = identity.project(desired, spans, items, previous, originals or {}, prior_year, ignored)
    if originals is not None:
        # Only the receipt transaction can reject a proposal against an approved journal.
        for code, held in review.items():
            (issues if held else warnings).setdefault(code, "identity_unverified")

    # Reassigning one contract number is atomic across its former and new owners.
    # Otherwise a pending correction can either drop the old user or introduce
    # an overlap when another confirmed contract arrives in the same receipt.
    blocked = list(issues)
    while blocked:
        for other in linked.get(blocked.pop(), ()):
            if other not in issues:
                issues[other] = "linked_change"
                blocked.append(other)

    changes = []
    for key, row in sorted(desired.items()):
        old = previous.get(key, {})
        if key in ignored or row["user_code"] in issues or old.get("user_code") in issues:
            continue
        if any(old.get(k) != v for k, v in row.items() if k != "version"):
            changes.append({**row, "version": old.get("version", 0) + 1})
    return changes, pending | warnings | issues


def synchronize(conn):
    """Run on the local business writer only, in the caller's receipt transaction."""
    conn.execute("SELECT pg_advisory_xact_lock(hashtext('upstream_data.sync'))")
    rosters.lock_batches(conn)
    with conn.cursor(row_factory=dict_row) as cur:
        now = cur.execute("SELECT clock_timestamp() AS stamp").fetchone()["stamp"]
    snapshots = _snapshots(conn, now)
    if not snapshots:
        return _held("contract_receipts_unverified")
    batches = rosters._known_batches(conn, "hainan", PORTFOLIO, date.max, now)
    if any(b["baseline_date"] == START and (b["batch_id"] != BASE or b["document"].get("source") != SOURCE)
           for b in batches):
        return _held("manual_baseline")
    selected = [b for b in batches if b["baseline_id"] == BASE
                and b["document"].get("source") != rosters.HAINAN_MONTH_MEMBERS]
    if any(b["document"].get("source") != SOURCE for b in selected):
        return _held("foreign_relation")
    previous = {}
    for key, heads in rosters.latest_relations(selected):
        if len(heads) != 1 or not key.startswith("HN-R-"):
            return _held("foreign_relation")
        previous[key] = {k: v for k, v in heads[0].items() if k != "batch_id"}
    originals, year_end = identity.originals(conn, selected, previous, PREVIOUS_YEAR)
    records, issues = _records(snapshots, previous, _profiles(conn, now), str(now.astimezone(LOCAL).date()),
                               originals=originals, year_end=year_end)
    counted_once = sum(reason == "overlap_counted_once" for reason in issues.values())
    issues = {code: reason for code, reason in issues.items() if reason != "overlap_counted_once"}
    receipts = {r["dataset"]: {"id": r["batch_id"], "sha256": r["content_sha256"]} for r in snapshots}
    summary = {"receipts": {k: v["id"] for k, v in receipts.items()}, "issues": dict(Counter(issues.values()))}
    if issues:
        detail = "、".join(f"{_REASONS[k]} {n} 户" for k, n in sorted(summary["issues"].items()))
        summary["warning"] = f"海南预测名单有 {len(issues)} 户待核（{detail}）。"
    if counted_once:
        summary["overlap_counted_once"] = counted_once
        summary["warning"] = summary.get("warning", "") + f"海南 {counted_once} 户跨年合同重叠，负荷预测每户只计一次。"
    if not records:
        if not selected:
            summary["warning"] = "海南预测名单尚无可登记的合同。" + summary.get("warning", "")
        return dict(summary, status="unchanged" if selected else "held", records=0)
    evidence = "、".join(f"{key} #{v['id']}" for key, v in receipts.items())
    raw = json.dumps({
        "market": "hainan", "portfolio": PORTFOLIO, "source": SOURCE,
        **({"kind": "change", "baseline_id": BASE, "batch_id": BASE + "-" + fingerprint(records)}
           if selected else {"kind": "baseline", "baseline_date": str(START), "batch_id": BASE}),
        "known_at": now.isoformat(), "known_at_evidence": "本机核对完整上游合同快照并登记预测关系的时间",
        "evidence": f"海南零售合同 {evidence}。合同结束日含当日，解除生效日起退出。待核 {len(issues)} 户。",
        "contract_receipts": receipts, "held_users": issues, "records": records,
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    doc = rosters._document(raw)
    prospective = management._prospective(doc, sha256(raw).hexdigest(), batches, START)
    management._check_intervals(prospective, BASE, "hainan")
    return {**summary, **rosters.save_batch(conn, doc, raw)}


def refresh(dsn):
    with psycopg.connect(dsn) as conn:
        return synchronize(conn)


def after_download(dsn, results):
    """Direct workbench downloads commit each workbook separately. Read the pair once."""
    if any(r["dataset"] in CONTRACT_YEARS and r["status"] in {"created", "updated", "unchanged"}
           for r in results):
        return refresh(dsn)
