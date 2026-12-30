"""Supply one gate for new Hainan forecasts. Frozen receipts remain readable."""

from datetime import UTC, datetime, timedelta
import os

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row, tuple_row

from . import primary
from .local_db import begin_snapshot
from .markets import LOCAL
from .markets.hainan import forecast_load, store
from .markets.hainan_weather_ready import require_published
from .portfolio import hainan_contracts
from .runtime import ROOT, runtime

RECEIVE_LIMIT = timedelta(minutes=5)
CHECK_LIMIT = timedelta(minutes=90)
LOAD = ("customer_hourly", "user_hourly")


class SyncRequired(RuntimeError, ValueError):
    """Safe to show to an operator. Never include connection diagnostics."""


class ContractOverlap(SyncRequired):
    """Only deliveries using the contract roster depend on this unresolved overlap."""
    first_day = hainan_contracts.START


def _receipt(now):
    proof = primary.replication_status()
    if not proof or proof.get("failed") is not False:
        raise SyncRequired("海南云端接收未成功，暂停新增预测")
    try:
        age = now - datetime.fromisoformat(proof["received_at"])
        if not timedelta() <= age <= RECEIVE_LIMIT:
            raise ValueError
    except (KeyError, ValueError, TypeError):
        raise SyncRequired("海南云端接收回执失效，暂停新增预测") from None
    return proof


def _checks(conn, at, contracts):
    datasets = [*LOAD, *(hainan_contracts.CONTRACT_YEARS if contracts else ())]
    # Do not filter failed checks out before taking the latest one. An unchanged
    # download is fresh even when its original batch was saved many days ago.
    rows = conn.execute("""
        SELECT DISTINCT ON (c.dataset) c.dataset, c.checked_at, c.platform_updated_at, c.status, b.id
        FROM upstream_data.sync_checks c LEFT JOIN upstream_data.sync_batches b
          ON b.id=c.batch_id AND b.dataset=c.dataset AND b.fetched_at<=c.checked_at AND b.row_count>0
        WHERE c.dataset=ANY(%s) AND c.checked_at<=%s
        ORDER BY c.dataset,c.checked_at DESC,c.id DESC
    """, (datasets, at)).fetchall()
    ids = {}
    for dataset, checked, platform, status, batch in rows:
        if (status not in ("created", "updated", "unchanged") or batch is None or platform is None
                or not at - CHECK_LIMIT <= platform <= checked <= at):
            raise SyncRequired("海南采集未通过或已过期，请核查云端分时及所需合同检查")
        ids[dataset] = batch
    if ids.keys() != set(datasets):
        raise SyncRequired("海南缺少云端采集检查，暂停新增预测")
    return ids


def _coverage(conn, at, summary, *, receipt_through=None):
    from .modeling.similar_base import WINDOW

    source = store.imported_source(conn, at)
    if not source:
        raise SyncRequired("海南缺少截止前入库的结算批次")
    revision = source["revision"]
    before = at.astimezone(LOCAL).date()
    first = before - timedelta(days=WINDOW)
    settled = {r[0] for r in conn.execute("""
        SELECT DISTINCT c.reading_date FROM hn_settlement.archive_day_coverage c
        JOIN hn_settlement.archive_files a USING (revision)
        WHERE c.reading_date>=%s AND c.reading_date<%s AND c.revision<=%s
          AND c.covered_users>0 AND a.kind<>ALL(%s::text[]) AND a.imported_at<=%s
    """, (first, before, revision, sorted(forecast_load.ADDITIVE_KINDS), at))}
    with conn.cursor(row_factory=dict_row) as cursor:
        selected = forecast_load.batches(cursor, first, at, revision)
        days = forecast_load.readings(cursor, selected, at)
    # Summary batches can revise earlier days without changing the latest date.
    # Compare the actual 24 sums for each selected day, never batch IDs alone.
    totals = dict(conn.execute("""
        SELECT s.date,s.hours FROM upstream_data.sync_batches b,
          jsonb_to_recordset(b.payload) AS s(date date,hours numeric[])
        WHERE b.id=%s AND s.date>=%s AND s.date<%s
    """, (summary, first, before)))
    last, = conn.execute("SELECT date_to FROM upstream_data.sync_batches WHERE id=%s", (summary,)).fetchone()
    if (not totals or not settled or max(totals) != last or not set(totals) <= settled | days.keys()
            or (max(totals) - first).days + 1 != len(totals)):
        raise SyncRequired("海南结算和逐户台账未覆盖汇总日期")
    for day, values in days.items():
        if totals.get(day) != [sum(hour) for hour in zip(*(r["amounts"] for r in values.values()), strict=True)]:
            raise SyncRequired("海南逐户台账与分时汇总不一致")
    # A newer whole-day import takes precedence over an older ledger, just as in
    # forecast_load.batches. Verify that replacement and any manual tail against
    # the summary visible at this cutoff. Never allocate a summary to customers.
    ledger_dates = {r[0] for r in conn.execute("""
        SELECT DISTINCT date_to FROM upstream_data.sync_batches
        WHERE dataset='user_hourly' AND date_from=date_to AND fetched_at<=%s
          AND date_to BETWEEN %s AND %s AND row_count>0
    """, (at, first, last))}
    if not ledger_dates or (receipt_through is not None and receipt_through != str(max(ledger_dates))):
        raise SyncRequired("海南逐户接收回执与已收批次不一致")
    manual = sorted(d for d in settled - days.keys() if d >= min(ledger_dates))
    for d in manual:
        rows = store._user_days(conn, d, revision)
        if not rows or any(r["record_status"] != "VALID" or sum(r["amounts"]) != r["daily_amount"]
                           for r in rows):
            raise SyncRequired("海南人工补件逐户分时不完整")
        if d <= last and totals[d] != [sum(h) for h in zip(*(r["amounts"] for r in rows), strict=True)]:
            raise SyncRequired("海南人工补件与分时汇总不一致")
    return dict(settlement_revision=revision, through=str(max(last, max(settled))), ledger_days=len(days))


def _verify(conn, proof, now, cutoff, through):
    contracts = (through or now.astimezone(LOCAL).date()) >= hainan_contracts.START
    current = _checks(conn, now, contracts)
    ledger = proof.get("hainan_ledger", {})
    latest, = conn.execute(
        "SELECT date_to FROM upstream_data.sync_batches WHERE id=%s", (current["customer_hourly"],)
    ).fetchone()
    if (not ledger.get("through") or ledger.get("summary_through") != str(latest)
            or ledger.get("status") not in ("created", "updated", "unchanged")):
        raise SyncRequired("海南逐户接收回执未与汇总对齐")
    if contracts:
        roster = proof.get("hainan_roster", {})
        if (roster.get("status") not in ("imported", "unchanged")
                or roster.get("receipts") != {k: current[k] for k in hainan_contracts.CONTRACT_YEARS}):
            raise SyncRequired("海南合同接收与预测名单未对齐")
        issues = roster.get("issues")
        if issues:
            if isinstance(issues, dict) and issues.get("overlap"):
                raise ContractOverlap("海南两年合同已接收，存在合同时段重叠，涉及该名单的预测暂停")
            raise SyncRequired("海南两年合同已接收，仍有待核关系，涉及该名单的预测暂停")
    try:
        weather = require_published(conn, ROOT / "private-data/hainan/weather", now)
    except ValueError as exc:
        raise SyncRequired(str(exc)) from None
    at = cutoff or now
    if at > now:
        raise SyncRequired("海南资料截止时间尚未到达")
    # A successful poll this afternoon cannot retroactively satisfy a morning cutoff.
    frozen = _checks(conn, at, contracts) if at < now else current
    if at < now and ledger["through"] != str(latest):
        _coverage(conn, now, current[LOAD[0]], receipt_through=ledger["through"])
    coverage = _coverage(conn, at, frozen[LOAD[0]], receipt_through=ledger["through"] if at == now else None)
    return dict(received_at=proof["received_at"], checked_at=at.isoformat(),
                batches=frozen, weather=weather, **coverage)


def require_synced(dsn, *, cutoff=None, through=None, snapshot=None):
    """Check the paired local business DB. Isolated snapshots have their own frozen inputs."""
    if not isinstance(dsn, str) or ("=" not in dsn and "://" not in dsn):
        return
    try:
        info = conninfo_to_dict(dsn)
        if info.get("dbname") not in ("gridline_business", "workbench"):
            return
        if (not primary.local_business() or info.get("dbname") != "gridline_business"
                or info.get("host") != "127.0.0.1" or info.get("port") != str(runtime.db_port)
                or any(info.get(k) or os.getenv("PG" + k.upper()) for k in ("service", "hostaddr"))):
            raise SyncRequired("海南预测须使用已配对的本机业务库")
        now = datetime.now(UTC)
        proof = _receipt(now)
        if snapshot is None:
            with psycopg.connect(dsn) as conn:
                begin_snapshot(conn, "hn_settlement", read_only=True)
                result = _verify(conn, proof, now, cutoff, through)
        else:
            # Compare against the very same database snapshot used to select the forecast inputs.
            target = snapshot.info
            if (target.dbname, target.host, str(target.port)) != (info["dbname"], info["host"], info["port"]):
                raise SyncRequired("同步核验与试算数据库不一致")
            original = snapshot.row_factory
            try:
                snapshot.row_factory = tuple_row
                result = _verify(snapshot, proof, now, cutoff, through)
            finally:
                snapshot.row_factory = original
        if _receipt(datetime.now(UTC))["received_at"] != proof["received_at"]:
            raise SyncRequired("海南接收版本在核验期间发生变化，请重试")
        return result
    except SyncRequired:
        raise
    except Exception:
        raise SyncRequired("海南同步证据不完整，暂停新增预测") from None
