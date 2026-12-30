"""Hainan user-day curves from the load ledger, separate from settlement meters."""

from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep
from zipfile import BadZipFile, ZipFile

import psycopg

from .client import LEDGER_EXPORT
from .datasets import CLOCK, DatasetFormatError, DatasetSpec, _batch, _data_rows
from .store import insert_batch

LEDGER = DatasetSpec("user_hourly", "客户逐户分时", LEDGER_EXPORT.removeprefix("/prod-api"))
_HEADER = ("电力用户编码", "电力用户名称", "日期", "当日电量（兆瓦时）", *CLOCK)
_HOUR_SUMS = ", ".join(f"sum(u.hours_mwh[{i}])" for i in range(1, len(CLOCK) + 1))


def _customers(client, day, wait):
    """The same code can have several historical IDs. Geography fields aren't reliable."""
    seen, active = set(), {}
    count = None
    for page in range(1, 101):
        if page > 1:
            wait(1)
        # The list filters by contract month. Renewals can move an ID to a
        # later month while it still owns historical readings. Filter by the
        # actual data dates below and keep the export scoped to the target month.
        data = client.ledger_page("", page)
        rows = data.get("list")
        if count is None:
            count = data.get("total")
        if not isinstance(rows, list) or not rows or not str(count).isdigit() or data.get("total") != count:
            raise DatasetFormatError("台账分页不完整或记录数发生变化")
        for item in rows:
            if not isinstance(item, dict) or not str(item.get("id")).isdigit():
                raise DatasetFormatError("台账客户标识无效")
            key = str(item["id"])
            if key in seen:
                raise DatasetFormatError("台账分页出现重复记录")
            seen.add(key)
            latest = item.get("lastestDataDate")  # spelling used by the team platform
            if not latest:
                continue
            try:
                if date.fromisoformat(latest) < day or date.fromisoformat(item["dataStartDate"]) > day:
                    continue
            except (TypeError, ValueError, KeyError) as exc:
                raise DatasetFormatError("台账客户覆盖日期无效") from exc
            code = item.get("code")
            if not isinstance(code, str) or not code.strip() or code in active:
                raise DatasetFormatError("当日台账用户编码缺失或重复")
            active[code] = key
        if len(seen) == int(count) and active:
            return active
        if len(seen) >= int(count):
            break
    raise DatasetFormatError("台账分页不全或当日无客户")


def _curves(blob, day, customers):
    try:
        with ZipFile(BytesIO(blob)) as archive:
            matches = [m for m in archive.infolist() if m.filename == "客户分时负荷数据.xlsx"]
            if len(matches) != 1 or matches[0].file_size > 32 * 1024 * 1024:
                raise DatasetFormatError("台账缺少唯一的分时工作簿或文件过大")
            book = archive.read(matches[0])
        with ZipFile(BytesIO(book)) as xlsx:
            if sum(m.file_size for m in xlsx.infolist()) > 192 * 1024 * 1024:
                raise DatasetFormatError("台账分时工作簿解压后过大")
    except (BadZipFile, RuntimeError, OSError, NotImplementedError) as exc:
        raise DatasetFormatError("无法打开台账导出包") from exc
    # The platform includes historical rows even for a monthly request.
    target = day.strftime("%Y%m%d")
    title, header, rows = _data_rows(book, include=lambda r: len(r) > 2 and str(r[2]) == target)
    if title != "客户分时负荷数据" or header != _HEADER:
        raise DatasetFormatError("台账分时列、小时或单位已变更")
    codes = set()
    for row in rows:
        code, name = row[:2]
        if (code not in customers or code in codes or not isinstance(name, str) or not name.strip()
                or len(row) != 28):
            raise DatasetFormatError("台账分时用户重复、范围不符或小时缺失")
        codes.add(code)
        try:
            total, *hours = [Decimal(str(value)) for value in row[3:]]
        except InvalidOperation as exc:
            raise DatasetFormatError("台账分时电量缺失或格式错误") from exc
        if not all(x.is_finite() and 0 <= x < Decimal("1e12") for x in [total, *hours]) or total != sum(hours):
            raise DatasetFormatError("台账当日电量与分时不符或数值异常")
        yield dict(user_code=code, user_name=name.strip(), total=str(total.normalize()),
                   hours=[str(x.normalize()) for x in hours])
    if codes != set(customers):
        raise DatasetFormatError("导出缺户，保留上次有效数据")


def _save(dsn, batch, stage, root):
    day = batch.date_from
    with psycopg.connect(dsn) as conn:
        conn.execute("SET LOCAL search_path TO upstream_data, pg_catalog")
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('upstream_data.sync'))")
        if not conn.execute("SELECT 1 FROM customer_hourly WHERE observed_date=%s AND batch_id=%s",
                            (day, batch.checks["summary_batch_id"])).fetchone():
            raise DatasetFormatError("采集期间分时汇总已更新，下轮重新核对")
        previous = conn.execute("""
            SELECT b.id,b.content_sha256 FROM user_hourly u JOIN sync_batches b ON u.batch_id=b.id
            WHERE u.observed_date=%s LIMIT 1
        """, (day,)).fetchone()
        result = dict(dataset=LEDGER.key, rows=batch.row_count, date=day.isoformat())
        if previous and previous[1] == batch.content_sha256:
            return dict(result, status="unchanged", batch_id=previous[0])
        # Retain the exact export parts once per changed day, not on each hourly poll.
        target = root / batch.raw_sha256
        if not target.exists():
            stage.rename(target)
        for digest in batch.checks["parts"]:
            if sha256((target / (digest + ".zip")).read_bytes()).hexdigest() != digest:
                raise DatasetFormatError("台账原件指纹不一致")
        batch_id = insert_batch(conn, batch, datetime.now(UTC))
        conn.execute("DELETE FROM user_hourly WHERE observed_date=%s", (day,))
        conn.execute("""
            INSERT INTO user_hourly(observed_date,user_code,user_name,total_mwh,hours_mwh,batch_id)
            SELECT b.date_from,r.user_code,r.user_name,r.total,r.hours,b.id FROM sync_batches b,
                jsonb_to_recordset(b.payload) AS r(user_code text,user_name text,total numeric,hours numeric[])
            WHERE b.id=%s
        """, (batch_id,))
        return dict(result, status="updated" if previous else "created", batch_id=batch_id)


def collect(dsn, client, root, summary_id, *, wait=sleep, catch_up=False):
    # Bootstrap at the latest summary. The pre-cutoff slot can collect two new
    # days in order, without turning a long outage into an unbounded export.
    with psycopg.connect(dsn) as conn:
        refs = conn.execute("""
            WITH last AS (SELECT max(observed_date) AS day FROM upstream_data.user_hourly),
                 summary AS (SELECT observed_date,hours FROM upstream_data.customer_hourly WHERE batch_id=%s)
            SELECT observed_date,hours FROM summary, last
            WHERE observed_date >= COALESCE(
                (SELECT min(observed_date) FROM summary WHERE observed_date > last.day),
                last.day, (SELECT max(observed_date) FROM summary)
            )
            ORDER BY observed_date LIMIT %s
        """, (summary_id, 2 if catch_up else 1)).fetchall()
        if not refs:
            raise DatasetFormatError("本次分时汇总没有可用日期")
        # Only look back to the first published ledger day. A late summary can fill
        # a gap behind the cursor. Its missing user rows sum to NULL, never zero.
        # Check all 24 sums in one pass per day without expanding each user 24 times.
        revised = conn.execute(f"""
            SELECT s.observed_date,s.hours FROM upstream_data.customer_hourly s
            WHERE s.batch_id=%s AND s.observed_date < %s
              AND s.observed_date >= (SELECT min(observed_date) FROM upstream_data.user_hourly)
              AND s.hours IS DISTINCT FROM (
                  SELECT ARRAY[{_HOUR_SUMS}] FROM upstream_data.user_hourly u
                  WHERE u.observed_date=s.observed_date
              )
            ORDER BY s.observed_date DESC LIMIT 1
        """, (summary_id, refs[0][0])).fetchone()
    for day, expected in refs:
        result = _collect_day(dsn, client, root, summary_id, day, expected, wait)
    if revised:
        repair = _collect_day(dsn, client, root, summary_id, *revised, wait)
        print("逐户历史修订", repair["date"], repair["batch_id"], flush=True)
    return result


def _collect_day(dsn, client, root, summary_id, day, expected, wait):
    with psycopg.connect(dsn) as conn:
        prior = conn.execute("""
            SELECT user_code FROM upstream_data.user_hourly
            WHERE observed_date=(SELECT max(observed_date) FROM upstream_data.user_hourly
                                 WHERE observed_date BETWEEN %s AND %s)
        """, (day.replace(day=1), day)).fetchall()
    customers = _customers(client, day, wait)
    if {code for code, in prior} - customers.keys():
        raise DatasetFormatError("月内台账覆盖减少，请核对缺户及合同范围")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root) as tmp:
        stage = Path(tmp)
        parts, rows = [], []
        codes = list(customers)
        for offset in range(0, len(codes), 50):
            subset = codes[offset:offset + 50]
            wait(2)
            blob = client.ledger_export(day.strftime("%Y-%m"), [customers[code] for code in subset])
            digest = sha256(blob).hexdigest()
            (stage / (digest + ".zip")).write_bytes(blob)
            parts.append(digest)
            rows.extend(_curves(blob, day, subset))
        (stage / "parts.json").write_bytes(json.dumps(parts).encode())
        return publish_day(dsn, root, stage, parts, rows, summary_id, day, expected)


def publish_day(dsn, root, stage, parts, rows, summary_id, day, expected):
    """Publish checked customer exports from live collection or retained originals."""
    totals = [sum(Decimal(r["hours"][i]) for r in rows) for i in range(24)]
    if totals != expected:
        raise DatasetFormatError(f"{day} 逐户与客户汇总不符，差额 {sum(totals)-sum(expected)} MWh，未发布")
    manifest = json.dumps(parts).encode()
    if (stage / "parts.json").read_bytes() != manifest:
        raise DatasetFormatError("台账原件清单不一致")
    batch = _batch(LEDGER, manifest, "parts.json", sorted(rows, key=lambda r: r["user_code"]),
                   dict(parts=parts, summary_batch_id=summary_id, unit="MWh", total_mwh=str(sum(totals))),
                   date_from=day, date_to=day)
    return _save(dsn, batch, stage, root)
