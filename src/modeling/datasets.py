"""Build and read point-in-time day-ahead training and evaluation datasets."""

from base64 import urlsafe_b64encode
from datetime import date, datetime, time, timedelta, timezone
from decimal import Context, Decimal, localcontext
import json

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from ..migrations import ensure
from ..sample_processing import changes, overlay
from ..versions import decode_cursor, fingerprint as _digest
from .settlement_clock import received_source
from ..markets.registry import require_enabled
from ..markets import LOCAL, begin_snapshot, market_store
from ..local_db import read_snapshot
from ..markets.history import observed_users
from ..portfolio.scope import sample_scope_issues
from ..portfolio import rosters
from ..samples import observation


RECIPE_VERSION = "gd_day_ahead_hourly_v2"
RECIPE_VERSIONS = {"guangdong": RECIPE_VERSION, "hainan": "hn_day_ahead_hourly_v3"}
WEEK_LAGS = (7, 14, 21, 28)


def day_ahead_origin(day):
    return datetime.combine(day - timedelta(days=1), time(10), LOCAL)


def _source(conn, cutoff, market="guangdong"):
    source = received_source(market, conn, cutoff)
    first, last = source["date_from"], source["date_to"]
    return {**source, "market": market,
            "date_from": first.isoformat() if hasattr(first, "isoformat") else first,
            "date_to": last.isoformat() if hasattr(last, "isoformat") else last}


def _scope(market, scope, portfolio):
    market_store(market)
    if scope not in {"observed", "roster"}:
        raise ValueError("请选择历史到件用户或已导入的代理名单")
    if scope == "roster" and not (portfolio and portfolio.strip()):
        raise ValueError("按代理名单构建时须指定组合")
    if scope == "observed" and portfolio is not None:
        raise ValueError("历史到件范围不使用代理组合")
    return {"market": market, "scope": scope, "portfolio": portfolio.strip() if portfolio else None}


def _request(market, scope, portfolio, start, end, backtest, cutoff):
    selection = _scope(market, scope, portfolio)
    if not start < backtest <= end:
        raise ValueError("回测起始日须晚于首个训练交付日，且在所选范围内")
    if start.toordinal() <= 29:
        raise ValueError("首个交付日前须有可表示的历史窗口")
    if cutoff.utcoffset() is None or cutoff > datetime.now(timezone.utc):
        raise ValueError("标签截止时刻须带时区且已经到达")
    if end >= cutoff.astimezone(LOCAL).date():
        raise ValueError("最后一个交付日须在标签截止时刻前完整结束")
    return {"recipe_version": RECIPE_VERSIONS[market], **selection,
            "start_date": start.isoformat(), "end_date": end.isoformat(), "backtest_start": backtest.isoformat(),
            "label_cutoff": cutoff.astimezone(LOCAL).isoformat()}


def _known_users(conn, origin, source, market="guangdong"):
    last = origin.date() - timedelta(days=1)
    return observed_users(conn, market, last - timedelta(days=27), last, source["revision"])


def _curve(day, code, fact, issue, *, ended=True):
    if not ended:
        return {"status": "not_ended", "values": [None] * 24}
    raw = observation((day, code), fact, issue)
    if raw["status"] in {"complete", "partial"}:
        return {"status": "valid", "values": raw["values"]}
    return {"status": raw["status"], "values": [None] * 24}


def _day_plan(conn, spec, day, split, label_cutoff, label_source):
    origin = day_ahead_origin(day)
    try:
        source = _source(conn, origin, spec["market"])
        group = rosters.resolve(conn, spec["market"], spec["portfolio"], day, origin,
                                persist=False) if spec["scope"] == "roster" else None
    except ValueError as error:
        raise ValueError(f"交付日 {day} 在日前截止 {origin.isoformat()} 无法取样：{error}") from error
    if group is None:
        users = _known_users(conn, origin, source, spec["market"])
        issues = {}
    else:
        users = group["members"]
        issues = sample_scope_issues(group, source["meter_scope"])
    entry = {"date": day.isoformat(), "split": split, "label_cutoff": label_cutoff.isoformat(), "label_source": label_source,
             "feature_cutoff": origin.isoformat(), "feature_source": source,
             "roster_version": group["roster_version"] if group else None, "users": len(users),
             "membership_sha256": _digest(sorted(users)), "rows": len(users) * 24}
    eligible = [day - timedelta(days=lag) for lag in WEEK_LAGS if day - timedelta(days=lag) < origin.date()]
    if eligible and users:
        edits = changes(conn, spec["market"], source["revision"], min(eligible), max(eligible), origin,
                        sorted(users), eligible)
        active = [str(edit["id"]) for edit in edits if edit["value"] is not None]
        if active:
            entry["sample_changes"] = active
    if group:
        entry["roster_sources"] = group["sources"]
        entry["roster_baseline_id"] = group["baseline_id"]
    return entry, sorted(users), issues


def _facts(conn, day, revision, codes=None, market="guangdong"):
    rows = market_store(market)._user_days(conn, day, revision, user_codes=codes)
    return {r["user_code"]: r for r in rows}


def _reference_facts(conn, day, entry, codes):
    market = entry["feature_source"].get("market", "guangdong")
    cutoff_day = datetime.fromisoformat(entry["feature_cutoff"]).date()
    days = [day - timedelta(days=lag) for lag in WEEK_LAGS]
    eligible = [ref for ref in days if ref < cutoff_day]
    facts = {ref: {} for ref in days}
    if eligible and codes:
        rows = market_store(market)._user_days(conn, max(eligible), entry["feature_source"]["revision"],
                                               start_date=min(eligible), dates=eligible, user_codes=codes)
        if entry.get("sample_changes"):
            edits = changes(conn, market, entry["feature_source"]["revision"], min(eligible), max(eligible),
                            datetime.fromisoformat(entry["feature_cutoff"]), codes, eligible)
            rows = overlay(rows, edits)
        for row in rows:
            facts[row["reading_date"]][row["user_code"]] = row
    return [(ref, ref < cutoff_day, facts[ref]) for ref in days]


def _features(references):
    means, counts = [], []
    with localcontext(Context(prec=34)):
        for hourly_values in zip(*(ref["values"] for ref in references), strict=True):
            values = [v for v in hourly_values if v is not None]
            counts.append(len(values))
            means.append(format(sum(map(Decimal, values)) / len(values), "f") if values else None)
    return means, counts


def _user_input(code, issue, references):
    curves = [{"date": ref.isoformat(), **_curve(ref, code, facts.get(code), issue, ended=ended)}
              for ref, ended, facts in references]
    means, counts = _features(curves)
    return {"scope_issue": issue, "references": curves, "means": means, "counts": counts}


def _store_day(conn, dataset_id, day, entry, users, issues):
    references = _reference_facts(conn, day, entry, users)
    ended = day < datetime.fromisoformat(entry["label_cutoff"]).date()
    label_market = entry["label_source"].get("market", "guangdong")
    label_facts = _facts(conn, day, entry["label_source"]["revision"], users, label_market) if ended and users else {}
    entry.update(feature_rows=0, labeled_rows=0, usable_rows=0)
    with conn.cursor().copy("COPY modeling.user_days (dataset_id,delivery_date,user_code,split,data) FROM STDIN") as writer:
        for code in users:
            issue = issues.get(code)
            payload = _user_input(code, issue, references)
            label = _curve(day, code, label_facts.get(code), issue, ended=ended)
            counts = payload["counts"]
            entry["feature_rows"] += sum(n > 0 for n in counts)
            entry["labeled_rows"] += sum(v is not None for v in label["values"])
            entry["usable_rows"] += sum(v is not None and n > 0 for v, n in zip(label["values"], counts, strict=True))
            payload["label"] = label
            writer.write_row((dataset_id, day, code, entry["split"], Jsonb(payload)))


def _ready(conn):
    return conn.execute("SELECT to_regclass('modeling.datasets') AS relation").fetchone()["relation"] is not None


def generate(dsn, *, scope, start_date, end_date, backtest_start, label_cutoff, market="guangdong", portfolio=None):
    """Commit a complete immutable version. Concurrent identical requests share one published dataset."""
    spec = _request(market, scope, portfolio, start_date, end_date, backtest_start, label_cutoff)
    fit_cutoff = day_ahead_origin(backtest_start)
    final_cutoff = label_cutoff.astimezone(LOCAL)
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as conn:
        with conn.transaction():
            ensure(conn, "modeling.datasets")
        # Acquire before starting the repeatable-read snapshot so a waiting retry sees the committed version.
        # The dedicated connection releases this session lock on every exit, including rollback.
        conn.execute("SELECT pg_advisory_lock(hashtextextended(%s,0))", ("modeling:" + _digest(spec),))
        with conn.transaction():
            begin_snapshot(conn, market)
            train_source = _source(conn, fit_cutoff, market)
            test_source = _source(conn, final_cutoff, market)
            plans = []
            for offset in range((end_date - start_date).days + 1):
                day = start_date + timedelta(days=offset)
                if day < backtest_start:
                    plan = _day_plan(conn, spec, day, "train", fit_cutoff, train_source)
                else:
                    plan = _day_plan(conn, spec, day, "backtest", final_cutoff, test_source)
                plans.append((day, *plan))
            days = [entry for _, entry, _, _ in plans]
            dataset_id = "DS_" + _digest([spec, days])
            existing = conn.execute("SELECT manifest FROM modeling.datasets WHERE dataset_id=%s",
                                    (dataset_id,)).fetchone()
            if existing:
                return existing["manifest"]
            born = conn.execute("INSERT INTO modeling.datasets (dataset_id,manifest) VALUES (%s,'{}') RETURNING generated_at",
                                (dataset_id,)).fetchone()["generated_at"]
            all_users = set()
            for day, entry, users, issues in plans:
                _store_day(conn, dataset_id, day, entry, users, issues)
                all_users.update(users)
            summary = {key: sum(day[key] for day in days) for key in ("rows", "labeled_rows", "feature_rows", "usable_rows")}
            for split in ("train", "backtest"):
                for key in ("rows", "labeled_rows", "usable_rows"):
                    summary[f"{split}_{key}"] = sum(day[key] for day in days if day["split"] == split)
            manifest = {**spec, "dataset_id": dataset_id, "generated_at": born.isoformat(),
                        "summary": {**summary, "users": len(all_users)}, "days": days}
            conn.execute("UPDATE modeling.datasets SET manifest=%s WHERE dataset_id=%s", (Jsonb(manifest), dataset_id))
            return manifest


def list_datasets(dsn, *, market=None):
    with read_snapshot(dsn, "modeling") as conn:
        if not _ready(conn):
            return []
        return [r["manifest"] for r in conn.execute(
            """SELECT manifest FROM modeling.datasets
               WHERE (%s::text IS NULL OR manifest->>'market' = %s)
               ORDER BY generated_at DESC, dataset_id""", (market, market)).fetchall()]


def _require(conn, dataset_id):
    record = conn.execute("SELECT manifest FROM modeling.datasets WHERE dataset_id=%s",
                          (dataset_id,)).fetchone() if _ready(conn) else None
    if record is None:
        raise LookupError("建模数据集版本不存在")
    require_enabled(record["manifest"]["market"])
    return record["manifest"]


def read_dataset(dsn, dataset_id):
    with read_snapshot(dsn, "modeling") as conn:
        return _require(conn, dataset_id)


def _point(curve, hour):
    value = curve["values"][hour]
    status = "missing" if value is None and curve["status"] == "valid" else curve["status"]
    return status, value


def _hour_row(stored, hour):
    data, day = stored["data"], stored["delivery_date"]
    refs = []
    for curve in data["references"]:
        status, value = _point(curve, hour)
        refs.append({"date": curve["date"], "status": status, "value_mwh": value})
    label_status, target = _point(data["label"], hour)
    return {"date": day.isoformat(), "user_code": stored["user_code"], "hour": hour, "weekday": day.isoweekday(),
            "lag7_mwh": refs[0]["value_mwh"] if refs else None,
            "mean4_mwh": data["means"][hour] if data["means"] else None,
            "reference_count": data["counts"][hour] if data["counts"] else None,
            "split": stored["split"], "references": refs, "label_mwh": target,
            "label_status": label_status, "scope_issue": data["scope_issue"]}


def _position(cursor, filter_key):
    if cursor is None:
        return None
    try:
        key, day, code, hour = decode_cursor(cursor)
        if key != filter_key or type(hour) is not int or not 0 <= hour < 24:
            raise ValueError
        return date.fromisoformat(day), code, hour
    except (ValueError, TypeError, UnicodeError) as error:
        raise ValueError("分页游标与所选数据集或筛选条件不符，请从第一页重新读取") from error


def _next_cursor(key, row):
    return urlsafe_b64encode(json.dumps([key, row["date"], row["user_code"], row["hour"]]).encode()).decode()


def rows_page(dsn, dataset_id, *, delivery_date=None, user_code=None, hour=None, split=None, limit=50, cursor=None):
    if not 1 <= limit <= 1000 or (hour is not None and not 0 <= hour < 24):
        raise ValueError("每页可读 1 至 1000 行，小时范围为 0 至 23")
    if split not in {None, "train", "backtest"}:
        raise ValueError("数据分段应为 train 或 backtest")
    row_date = delivery_date.isoformat() if delivery_date else None
    key = _digest([dataset_id, row_date, user_code, hour, split])
    after = _position(cursor, key)
    # Query each frozen 24-hour user-day only once. Include the partly consumed user-day at a page boundary.
    max_days = (limit + 1 if hour is not None else (limit + 24) // 24) + 1
    params = {"id": dataset_id, "day": delivery_date, "user": user_code, "split": split,
              "after_day": after[0] if after else None, "after_code": after[1] if after else None, "limit": max_days}
    with read_snapshot(dsn, "modeling") as conn:
        if not _ready(conn):
            raise LookupError("建模数据集版本不存在")
        records = conn.execute("""
            SELECT delivery_date, user_code, split, data FROM modeling.user_days
            WHERE dataset_id=%(id)s AND (%(day)s::date IS NULL OR delivery_date=%(day)s)
              AND (%(user)s::text IS NULL OR user_code=%(user)s)
              AND (%(split)s::text IS NULL OR split=%(split)s)
              AND (%(after_day)s::date IS NULL OR (delivery_date,user_code)>=(%(after_day)s::date,%(after_code)s::text))
            ORDER BY delivery_date,user_code LIMIT %(limit)s
        """, params).fetchall()
        if not records:
            _require(conn, dataset_id)
    rows = []
    for stored in records:
        for h in range(24) if hour is None else (hour,):
            if after and (stored["delivery_date"], stored["user_code"], h) <= after:
                continue
            if len(rows) == limit:
                return {"dataset_id": dataset_id, "rows": rows, "next_cursor": _next_cursor(key, rows[-1])}
            rows.append(_hour_row(stored, h))
    return {"dataset_id": dataset_id, "rows": rows, "next_cursor": None}


def iter_rows(dsn, dataset_id, **filters):
    """Stream the same persisted hourly rows and evidence available through the trader's workbench."""
    filters.setdefault("limit", 1000)
    while True:
        page = rows_page(dsn, dataset_id, **filters)
        yield from page["rows"]
        if page["next_cursor"] is None:
            return
        filters["cursor"] = page["next_cursor"]
