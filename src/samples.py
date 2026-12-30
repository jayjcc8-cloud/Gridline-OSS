"""Read versioned user-day electricity observations without a model or a forecast run."""

from base64 import urlsafe_b64encode
from bisect import bisect_right
from datetime import date, datetime, timedelta, timezone
import json

from .markets import HOURS, LOCAL, cutoff_source, market_store
from .markets.history import curve_issue
from .markets.projections import projection
from .portfolio.scope import sample_scope_issues
from .portfolio import rosters
from .versions import decode_cursor, fingerprint
from .sample_processing import changes, overlay


def _encode_cursor(version, last):
    raw = json.dumps([version, last[0].isoformat(), last[1]], separators=(",", ":")).encode()
    return urlsafe_b64encode(raw).decode()


def _resume(cursor, start, end):
    if cursor is None:
        return None, None
    try:
        pinned, day, code = decode_cursor(cursor)
        last = date.fromisoformat(day)
        if not start <= last <= end:
            raise ValueError
    except (ValueError, TypeError, UnicodeError) as error:
        raise ValueError("翻页标记与本次样本范围或版本不符，请从第一页重新读取") from error
    return pinned, (last, code)


def _grid(start, end, codes, after, limit):
    """Next page of requested user-days, including days with no source record."""
    if not codes:
        return []
    day, pos = (start, 0) if after is None else (after[0], bisect_right(codes, after[1]))
    keys = []
    while day <= end and len(keys) < limit:
        take = limit - len(keys)
        keys.extend((day, code) for code in codes[pos:pos + take])
        if day == end:
            break
        day += timedelta(days=1)
        pos = 0
    return keys


def observation(key, fact, issue, hours=None, *, legacy=False):
    day, code = key
    hours = hours or HOURS
    source_status = fact["record_status"] if fact else None
    values = fact["amounts"] if fact and fact["amounts"] is not None else []
    if issue:
        values = []
    series = [format(v, "f") if v is not None and v.is_finite() else None for v in values]
    if len(series) != len(hours):
        series = [None] * len(hours)
    if issue:
        status = "scope_conflict"
    elif fact is None:
        status = "missing"
    elif source_status == "PARTIAL" and not legacy:
        status = "partial"
    elif source_status != "VALID":
        status = "invalid"
    elif None in series:
        status = "partial"
    else:
        status = "complete"
    return {"date": day.isoformat(), "user_code": code, "record_status": source_status,
            "status": status, "scope_issue": issue, "values": series}


def _quality(fact, scope_issue, periods):
    if scope_issue or curve_issue(fact, periods):
        return "exceptions"
    return "corrected" if fact.get("sample_changes") else "original"


def coverage_by_day(store, conn, revision, start, end, codes, issues, edits):
    """Aggregate raw coverage in SQL. Only edited days need hourly curves."""
    eligible = [code for code in codes if code not in issues] if issues else codes
    rows = store.reference_day_counts(conn, revision, start, end, "infinity", eligible,
                                      include_received=codes is None)
    counts = {}
    for row in rows:
        original = row["covered_users"]
        expected = len(codes) if codes is not None else row["received_users"]
        counts[row["reading_date"]] = dict(original=original, corrected=0, exceptions=expected - original)
    affected = {}
    for edit in edits:
        if edit["value"] is not None:
            affected.setdefault(edit["day"], []).append(edit)
    for day, trace in affected.items():
        facts = store._user_days(conn, day, revision, user_codes=eligible)
        entry = dict(original=0, corrected=0, exceptions=0)
        for fact in overlay(facts, trace):
            entry[_quality(fact, None, len(store.HOURS))] += 1
        if codes is not None:
            entry["exceptions"] += len(codes) - len(facts)
        counts[day] = entry
    return counts


def load_sample_page(dsn, *, market, scope, start_date, end_date, cutoff, user_code=None,
                     portfolio=None, roster_date=None, limit=100, cursor=None, expected_version=None, processed=False,
                     coverage=False, quality=None, roster_version=None, expected_snapshot=None):
    """One row per user and local reading day. The cursor pins the entire request."""
    store = market_store(market)
    if cutoff.utcoffset() is None or cutoff > datetime.now(timezone.utc):
        raise ValueError("资料截止须含时区且已经到达")
    if start_date > end_date or end_date >= cutoff.astimezone(LOCAL).date():
        raise ValueError("日期范围应在资料截止前完整结束，起始日不得晚于结束日")
    if not 1 <= limit <= 1000:
        raise ValueError("每页可取 1 至 1000 个户日")
    if scope not in {"observed", "user", "roster"}:
        raise ValueError("请选择到件范围、指定用户或有效名单")
    if (scope == "user") != bool(user_code and user_code.strip()):
        raise ValueError("指定用户范围需要一个用户编号")
    if scope == "roster":
        if roster_date is None or not (portfolio and portfolio.strip()):
            raise ValueError("按名单取样需要代理组合和名单生效日期")
    elif roster_date is not None or portfolio is not None or roster_version is not None:
        raise ValueError("代理组合和名单日期仅适用于名单范围")

    if (coverage or quality) and not processed:
        raise ValueError("可用性统计仅适用于处理后样本")
    if coverage and (end_date - start_date).days >= 366:
        raise ValueError("每次可查看最多 366 天的样本覆盖")
    if quality and (start_date != end_date or quality not in {"original", "corrected", "exceptions"}):
        raise ValueError("请选定一天和有效的样本分类")

    with store._read(dsn) as conn:
        source = cutoff_source(market, conn, cutoff)
        if expected_snapshot is not None and source["snapshot_id"] != expected_snapshot:
            raise ValueError("样本来源与预测冻结的结算快照不一致")
        group = None
        if roster_version:
            group = rosters.read_version(conn, roster_version)
            if (group["market"], group["portfolio"], group["delivery_date"], datetime.fromisoformat(group["cutoff"])) != (
                    market, portfolio.strip(), roster_date.isoformat(), cutoff):
                raise ValueError("冻结的名单版本与当前市场、组合、名单日期或资料截止不符")
        elif scope == "roster":
            group = rosters.resolve(conn, market, portfolio, roster_date, cutoff, persist=False)
        params = {"market": market, "scope": scope, "start_date": start_date.isoformat(),
                  "end_date": end_date.isoformat(), "cutoff": cutoff.astimezone(timezone.utc).isoformat(),
                  "user_code": user_code, "portfolio": portfolio,
                  "roster_date": roster_date.isoformat() if roster_date else None,
                  "roster_version": group["roster_version"] if group else None}
        pinned, after = _resume(cursor, start_date, end_date)
        identity = [params, source["snapshot_id"], source["revision"], source["semantics_id"], source["semantics_version"]]
        codes = sorted(group["members"]) if scope == "roster" else [user_code] if scope == "user" else None
        issues = sample_scope_issues(group, source["meter_scope"]) if group else {}
        edits = []
        if processed:
            edits = changes(conn, market, source["revision"], start_date, end_date, cutoff, codes)
            identity.append(["processed", [str(edit["id"]) for edit in edits]])
        if quality:
            identity.append(["quality", quality])
        def sample_version(recipe):
            return "LS_" + fingerprint([recipe, *identity], compact=False)

        version = sample_version("load_samples_v2")
        requested = expected_version if expected_version is not None else pinned
        legacy = requested is not None and requested != version and requested == sample_version("load_samples_v1")
        if legacy:
            version = requested
        if expected_version is not None and version != expected_version:
            raise ValueError("当前能解析的样本版本与指定版本不同，请核对资料后重新取样")
        if pinned is not None and pinned != version:
            raise ValueError("翻页标记与本次样本范围或版本不符，请从第一页重新读取")
        if coverage:
            counts = projection(conn, ("sample_coverage", version), lambda: coverage_by_day(
                store, conn, source["revision"], start_date, end_date, codes, issues, edits))
            empty = dict(original=0, corrected=0, exceptions=len(codes or ()))
            days = [{"date": d.isoformat(), **counts.get(d, empty)}
                    for d in (start_date + timedelta(days=i) for i in range((end_date - start_date).days + 1))]
            return {**params, "sample_version": version, "source": source, "days": days}
        if quality:
            day_facts = store._user_days(conn, end_date, source["revision"], user_codes=codes)
            day_rows = {r["user_code"]: r for r in overlay(day_facts, edits)}
            matches = [code for code in (codes if codes is not None else sorted(day_rows))
                       if (after is None or code > after[1])
                       and _quality(day_rows.get(code), issues.get(code), len(store.HOURS)) == quality]
            keys = [(end_date, code) for code in matches[:limit+1]]
            lookup = {key: day_rows.get(key[1]) for key in keys}
        elif scope == "observed":
            facts = store._user_days(conn, end_date, source["revision"], start_date=start_date, after=after, limit=limit+1)
            keys = [(r["reading_date"], r["user_code"]) for r in facts]
        else:
            keys = _grid(start_date, end_date, codes, after, limit+1)
            facts = store._user_days(conn, keys[-1][0], source["revision"], start_date=keys[0][0],
                                     user_codes=sorted({code for _, code in keys})) if keys else []
        if not quality:
            lookup = {(r["reading_date"], r["user_code"]): r for r in overlay(facts, edits)}
        rows = []
        for key in keys[:limit]:
            fact = lookup.get(key)
            row = observation(key, fact, issues.get(key[1]), store.HOURS, legacy=legacy)
            if fact and fact.get("sample_changes") and not row["scope_issue"]:
                row.update(sample_changes=fact["sample_changes"], source_record_status=fact["source_record_status"])
            rows.append(row)
    return {**params, "sample_version": version, "source": source, "hours": store.HOURS,
            "rows": rows, **({"processed": True} if processed else {}),
            "next_cursor": _encode_cursor(version, keys[limit-1]) if len(keys) > limit else None}


def iter_sample_pages(dsn, **query):
    """Iterate observations with bounded memory, preserving the first page's source version."""
    while True:
        page = load_sample_page(dsn, **query)
        yield page
        if page["next_cursor"] is None:
            return
        query.update(cursor=page["next_cursor"], expected_version=page["sample_version"])
