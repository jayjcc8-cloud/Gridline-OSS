"""Generate the daily automatic day-ahead candidates from the planned cutoff."""

from datetime import date, datetime, time, timedelta, timezone
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from ...local_db import ROOT, local_connection
from ...markets import LOCAL
from ...markets.registry import ENABLED_MARKETS, registered, require_enabled
from ...runtime import check_write_paths, exclusive_lock
from .. import candidates


VERSION = "forecast_schedule_v1"
ACTOR = "forecast-schedule"
DEFAULT_CUTOFF = "11:00"
SETTINGS = Path(".local/forecast-schedule/settings.json")


def settings_path(root=ROOT):
    return Path(root) / SETTINGS


def _parse_cutoff(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
        raise ValueError("每日预测截止须使用 HH:MM 格式")
    return time.fromisoformat(value)


def validate_settings(document):
    if not isinstance(document, dict):
        raise ValueError("定时预测配置需要 JSON 对象")
    expected = {"version", "cutoff", "portfolios"}
    switches = ("sync_configured_only", "archive_hainan_daily")
    if not expected <= set(document) or set(document) - expected - {"cutoff_through", "guangdong_hour_blend_from", *switches}:
        raise ValueError("请核对定时预测的 version、cutoff、portfolios 及可选字段")
    if document["version"] != VERSION:
        raise ValueError("定时预测配置版本与当前实现不符")
    _parse_cutoff(document["cutoff"])
    configured = document["portfolios"]
    if not isinstance(configured, dict) or not configured:
        raise ValueError("定时预测至少需要配置一个市场")
    portfolios = {}
    for market in sorted(configured):
        spec = registered(market)
        require_enabled(market)
        if not spec.schema or not spec.forward:
            raise ValueError(f"{spec.name}未启用正式日前预测")
        values = configured[market]
        if not isinstance(values, list) or not values:
            raise ValueError(f"{spec.name}至少需要一个业务盘")
        names = []
        for value in values:
            if not isinstance(value, str) or not value or value != value.strip():
                raise ValueError(f"{spec.name}业务盘名称不能为空或带首尾空格")
            if value in names:
                raise ValueError(f"{spec.name}业务盘重复：{value}")
            names.append(value)
        portfolios[market] = names
    result = {"version": VERSION, "cutoff": document["cutoff"], "portfolios": portfolios}
    if "guangdong_hour_blend_from" in document:
        start = document["guangdong_hour_blend_from"]
        if not isinstance(start, str) or date.fromisoformat(start).isoformat() != start or start < "2026-12-30":
            raise ValueError("广东温区混合生效日须为 2026-12-30 起的 YYYY-MM-DD 日期")
        result["guangdong_hour_blend_from"] = start
    for key in switches:
        if key in document:
            if type(document[key]) is not bool:
                raise ValueError(f"定时预测 {key} 须为布尔值")
            result[key] = document[key]
    if result.get("archive_hainan_daily") and "海南零售" not in portfolios.get("hainan", ()):
        raise ValueError("自动归档需要启用海南零售定时预测")
    if "cutoff_through" in document:
        history = document["cutoff_through"]
        if not isinstance(history, dict):
            raise ValueError("历史截止须按最后适用业务日记录")
        for day, value in history.items():
            if not isinstance(day, str) or date.fromisoformat(day).isoformat() != day:
                raise ValueError("截止日期须使用 YYYY-MM-DD 格式")
            _parse_cutoff(value)
        result["cutoff_through"] = dict(sorted(history.items()))
    return result


def load_settings(root=ROOT):
    path = settings_path(root)
    if not path.is_file():
        raise FileNotFoundError("尚未启用定时预测，请先运行 scripts/forecast-schedule --enable")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError("定时预测配置不是有效 JSON") from exc
    return validate_settings(document)


def configured_settings(root=ROOT):
    if settings_path(root).is_file():
        return load_settings(root)
    return {}


def sync_markets(settings):
    # Forecasting a subset did not previously restrict settlement or weather publication.
    return tuple(settings["portfolios"] if settings.get("sync_configured_only") else ENABLED_MARKETS)


def _write_settings(root, document):
    path = settings_path(root)
    if path.is_symlink():
        raise ValueError("定时预测配置不能指向其他位置")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as staged:
        json.dump(document, staged, ensure_ascii=False, indent=2)
        staged.write("\n")
        staged_name = staged.name
    try:
        os.chmod(staged_name, 0o600)
        Path(staged_name).replace(path)
    except Exception:
        Path(staged_name).unlink(missing_ok=True)
        raise


def enable(root, portfolios, cutoff=DEFAULT_CUTOFF):
    document = validate_settings({"version": VERSION, "cutoff": cutoff, "portfolios": portfolios})
    path = settings_path(root)
    if path.exists():
        raise FileExistsError(f"定时预测已配置：{path}")
    _write_settings(root, document)
    return document


def cutoff_at(settings, business_day):
    """Inclusive last business dates preserve request IDs across schedule changes."""
    history = settings.get("cutoff_through", {})
    last = min((key for key in history if key >= business_day.isoformat()), default=None)
    value = history[last] if last is not None else settings["cutoff"]
    return datetime.combine(business_day, _parse_cutoff(value), LOCAL)


def delivery_cutoff(day, settings):
    return cutoff_at(settings, day - timedelta(days=1))


def planned_cutoff(day, settings, market, portfolio=None):
    """A market without a configured portfolio cannot inherit another market's clock."""
    enabled = settings.get("portfolios", {}).get(market, ())
    if enabled and (portfolio is None or portfolio in enabled):
        return delivery_cutoff(day, settings)
    return None


def set_cutoff(root, value, *, now=None):
    clock = _parse_cutoff(value)
    check_write_paths(root)
    path = settings_path(root)
    if not path.is_file() or path.resolve() != settings_path(Path(root).resolve()):
        raise ValueError("请先核对本机定时预测配置路径")
    with exclusive_lock(path.parent / ".lock"):
        settings = load_settings(root)
        now = now or datetime.now(LOCAL)
        if now.utcoffset() is None:
            raise ValueError("当前时间须带时区")
        today = now.astimezone(LOCAL).date()
        previous = cutoff_at(settings, today)
        if settings["cutoff"] == value:
            return settings
        history = settings.setdefault("cutoff_through", {})
        if any(key > today.isoformat() for key in history):
            raise ValueError("已有未来截止安排，请先核对")
        # Never move a slot once either clock has passed.
        if now >= min(previous, datetime.combine(today, clock, LOCAL)):
            history[today.isoformat()] = previous.strftime("%H:%M")
        else:
            yesterday = today - timedelta(days=1)
            old_clock = cutoff_at(settings, yesterday)
            history.pop(today.isoformat(), None)
            history[yesterday.isoformat()] = old_clock.strftime("%H:%M")
        updated = validate_settings(dict(settings, cutoff=value))
        _write_settings(root, updated)
        return updated


def due_slot(settings, now=None):
    settings = validate_settings(settings)
    now = now or datetime.now(LOCAL)
    if now.utcoffset() is None:
        raise ValueError("当前时间须带时区")
    local = now.astimezone(LOCAL)
    cutoff = cutoff_at(settings, local.date())
    if local < cutoff:
        return None
    return local.date() + timedelta(days=1), cutoff.astimezone(timezone.utc)


def request_id(market, portfolio, delivery_date, cutoff):
    stamp = cutoff.astimezone(timezone.utc).strftime("%Y%m%dT%H%MZ")
    return f"{VERSION}:{market}:{portfolio}:{delivery_date.isoformat()}:{stamp}:{candidates.SIMILAR_METHOD}"


def daily_request(portfolio, delivery_date, cutoff, *, latest, market="hainan"):
    """A manual run is tied to the exact sync check, even in the scheduled minute."""
    if not latest:
        return ACTOR, request_id(market, portfolio, delivery_date, cutoff)
    if market != "hainan":
        raise ValueError("滚动日清仅支持海南")
    stamp = cutoff.astimezone(timezone.utc).isoformat()
    return "gridline-daily-latest", f"daily_latest_v1:hainan:{portfolio}:{delivery_date}:{stamp}:{candidates.SIMILAR_METHOD}"


def candidate_request(market, portfolio, day, cutoff, *, latest=False):
    """Both writers bind the exact cutoff, algorithm and actor to the generation receipt."""
    actor, receipt = daily_request(portfolio, day, cutoff, latest=latest, market=market)
    return dict(market=market, portfolio=portfolio, delivery_date=day, cutoff=cutoff, scope="roster",
                method=candidates.SIMILAR_METHOD, actor=actor, request_id=receipt)


def saved_candidate(conn, portfolio, day, cutoff, *, latest, checked_at=None, market="hainan"):
    actor, request = daily_request(portfolio, day, cutoff, latest=latest, market=market)
    query = "SELECT candidate_id FROM forecast.generations WHERE request_id=%s AND actor=%s"
    params = (request, actor)
    if checked_at is not None:
        # A scheduled request may reuse a candidate created earlier by another caller.
        query += " AND created_at<=%s"
        params += (checked_at,)
    saved = conn.execute(query, params).fetchone()
    return saved["candidate_id"] if saved else None


def has_receipts(conn):
    return conn.execute("SELECT to_regclass('forecast.generations') IS NOT NULL AS present").fetchone()["present"]


def report_candidate(conn, root, market, day, portfolio):
    """A report may ask for the latest delivery. Never accept a later trial."""
    if not has_receipts(conn):
        raise LookupError("暂无定时预测回执")
    rows = conn.execute("""
        SELECT g.candidate_id, c.payload->>'delivery_date' AS day,
               c.payload->>'portfolio' AS portfolio, c.payload->>'cutoff' AS cutoff
        FROM forecast.generations g JOIN forecast.candidates c USING(candidate_id)
        WHERE g.actor=%s AND c.payload->>'market'=%s AND c.payload->>'unit'='MWh'
          AND (%s::date IS NULL OR c.payload->>'delivery_date'=%s)
          AND (%s::text IS NULL OR c.payload->>'portfolio'=%s)
        ORDER BY day DESC FETCH FIRST ROW WITH TIES
    """, (ACTOR, market, day, str(day), portfolio, portfolio)).fetchall()
    if not rows:
        raise LookupError(f"{day} 没有定时预测回执，无法与当天实绩配对" if day else "暂无定时预测回执")
    if len(rows) > 1:
        raise ValueError("定时预测不唯一，请核对业务盘和资料截止")
    row, = rows
    delivery = date.fromisoformat(row["day"])
    cutoff = datetime.fromisoformat(row["cutoff"])
    planned = planned_cutoff(delivery, configured_settings(root), market, row["portfolio"])
    if ((planned is not None and cutoff != planned)
            or saved_candidate(conn, row["portfolio"], delivery, cutoff, market=market, latest=False)
            != row["candidate_id"]):
        raise ValueError("定时回执与交付日或截止不一致")
    return candidates.read_in_snapshot(conn, row["candidate_id"])


def guangdong_period(conn, candidate_id):
    from psycopg.rows import tuple_row
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute("""SELECT period_id FROM forecast.periods
                       WHERE header->>'schedule_candidate_id'=%s AND NOT header ? 'parent_period_id'""",
                    (candidate_id,))
        rows = cur.fetchall()
    if len(rows) > 1:
        raise ValueError("广东同一日前版本对应多个定时区间，暂停生成")
    return rows[0][0] if rows else None


def linked_periods(conn, root, market, portfolio, start, end, cutoff, candidate):
    """Return only original periods. Callers choose how to present absence or ambiguity."""
    if market == "guangdong" and (end - start).days == 6:
        period = guangdong_period(conn, candidate)
        return [period] if period else []
    if market == "hainan":
        from ...daily_archive import scheduled_periods
        return scheduled_periods(root / ".local/daily", portfolio, start, end, cutoff, candidate)
    return []


def _idle(settings, now):
    clock = cutoff_at(settings, now.astimezone(LOCAL).date()).strftime("%H:%M")
    return {"status": "idle", "cutoff": clock, "delivery_date": None, "results": []}


def run_due(dsn, settings, *, now=None, exclude_markets=()):
    settings = validate_settings(settings)
    now = now or datetime.now(LOCAL)
    slot = due_slot(settings, now)
    if slot is None:
        return _idle(settings, now)
    delivery_date, cutoff = slot
    excluded = set(exclude_markets)
    results = []
    for market in sorted(settings["portfolios"]):
        for portfolio in settings["portfolios"][market]:
            item = {"market": market, "portfolio": portfolio, "delivery_date": delivery_date.isoformat()}
            if market in excluded:
                results.append({**item, "status": "skipped", "reason": "本轮预测输入同步未完成"})
                continue
            request = candidate_request(market, portfolio, delivery_date, cutoff)
            receipt = request["request_id"]
            try:
                saved = candidates.generate(dsn, **request)
                item["candidate_id"] = saved["candidate_id"]
                if settings.get("guangdong_hour_blend_from") and market == "guangdong":
                    from .. import gd_blend
                    if gd_blend.enabled(settings, market, portfolio, cutoff):
                        item["period_id"] = gd_blend.scheduled_week(dsn, delivery_date, cutoff, saved)
                        item["coverage"] = saved["coverage"]
                        item["model_fallback"] = saved["similar_days"]["guangdong"].get("fallback")
            except Exception as exc:
                results.append({**item, "status": "failed", "error": str(exc)[:500], "request_id": receipt})
            else:
                results.append({**item, "status": "completed", "request_id": receipt})
    status = "partial" if any(item["status"] == "failed" for item in results) else "completed"
    return {
        "status": status,
        "cutoff": cutoff.isoformat(),
        "delivery_date": delivery_date.isoformat(),
        "results": results,
    }


def run_configured(*, root=ROOT, now=None, exclude_markets=()):
    with exclusive_lock(settings_path(root).parent / ".lock"):
        settings = load_settings(root)
        return run_due(local_connection(), settings, now=now, exclude_markets=exclude_markets)


def describe(result):
    if result["status"] == "idle":
        return f"未到每日预测截止 {result['cutoff']}"
    completed = sum(item["status"] == "completed" for item in result["results"])
    skipped = sum(item["status"] == "skipped" for item in result["results"])
    failed = [item for item in result["results"] if item["status"] == "failed"]
    text = f"{result['delivery_date']} 完成 {completed}"
    if skipped:
        text += f"、跳过 {skipped}"
    if failed:
        text += "；" + "；".join(
            f"{item['market']}/{item['portfolio']}：{item['error']}" for item in failed
        )
    return text
