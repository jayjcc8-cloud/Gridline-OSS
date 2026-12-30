"""Hainan forecast inputs by customer and business day, without creating meter readings."""

from datetime import date

from .. import LOCAL


ADDITIVE_KINDS = frozenset({"customer-history", "portfolio-history"})


def validate_selection(selected, first, last):
    """Reject malformed or out-of-window archived pins before reading any payload."""
    if not isinstance(selected, dict):
        raise ValueError("冻结逐户批次须为日期与批次号的映射")
    for day, key in selected.items():
        try:
            parsed = date.fromisoformat(day)
        except (TypeError, ValueError):
            raise ValueError("冻结逐户批次须使用 YYYY-MM-DD 日期") from None
        if day != str(parsed) or not first <= parsed <= last or type(key) is not int or key <= 0:
            raise ValueError("冻结逐户批次的日期或批次号与历史窗口不符")


def batches(conn, first, cutoff, revision, *, last=None):
    """Pick the last published, reconciled user export per completed day at this cutoff.

    user_hourly only holds the current projection. Earlier cutoffs need the immutable
    payload, including revisions published after the original day was collected.
    An individual customer's supplementary file cannot replace a whole day.
    """
    rows = conn.execute("""
        SELECT DISTINCT ON (b.date_from) b.date_from AS day, b.id
        FROM upstream_data.sync_batches b
        WHERE b.dataset = 'user_hourly' AND b.date_from = b.date_to
          AND b.date_from >= %s AND b.date_from < %s AND b.fetched_at <= %s
          AND (%s::date IS NULL OR b.date_from <= %s)
          AND NOT EXISTS (
              SELECT 1 FROM hn_settlement.archive_day_coverage c
              JOIN hn_settlement.archive_files a USING (revision)
              WHERE c.reading_date = b.date_from AND c.revision <= %s AND c.covered_users > 0
                AND a.kind <> ALL(%s::text[])
                AND a.imported_at >= b.fetched_at AND a.imported_at <= %s
          )
        ORDER BY b.date_from, b.fetched_at DESC, b.id DESC
    """, (first, cutoff.astimezone(LOCAL).date(), cutoff, last, last, revision, sorted(ADDITIVE_KINDS), cutoff))
    return {r["day"].isoformat(): r["id"] for r in rows}


def readings(conn, selected, cutoff, users=None):
    """Read only the pinned batches. No aggregation across versions or inferred meters."""
    if not selected:
        return {}
    before = cutoff.astimezone(LOCAL).date()
    rows = conn.execute("""
        SELECT b.id, b.date_from AS day, b.fetched_at, r.user_code, r.total, r.hours
        FROM upstream_data.sync_batches b
        LEFT JOIN LATERAL jsonb_to_recordset(b.payload)
            AS r(user_code text, total numeric, hours numeric[])
            ON (%s::text[] IS NULL OR r.user_code = ANY(%s))
        WHERE b.id = ANY(%s) AND b.dataset = 'user_hourly' AND b.fetched_at <= %s
          AND b.date_from = b.date_to AND b.date_from < %s
          AND b.row_count > 0 AND jsonb_array_length(b.payload) = b.row_count
          AND b.checks->>'unit' = 'MWh' AND b.checks ? 'summary_batch_id'
    """, (users, users, list(selected.values()), cutoff, before))
    days = {}
    for r in rows:
        d, code = r["day"], r["user_code"]
        if selected.get(str(d)) != r["id"]:
            raise ValueError("海南逐户实绩的日期与冻结批次不一致")
        values = days.setdefault(d, {})
        if code is None and users is not None:
            continue
        hours = r["hours"]
        if (not code or code in values or not hours or len(hours) != 24
                or any(x is None or not x.is_finite() or x < 0 for x in hours)
                or sum(hours) != r["total"]):
            raise ValueError(f"{d} 海南接口逐户实绩重复或分时电量不完整")
        values[code] = dict(reading_date=d, user_code=code, amounts=hours, daily_amount=r["total"],
                            record_status="VALID", user_hourly_batch=r["id"], fetched_at=r["fetched_at"])
    if days.keys() != {date.fromisoformat(d) for d in selected}:
        raise ValueError("海南接口实绩批次缺失、未经核验或晚于资料截止")
    return days


def apply(history, days):
    """Replace a whole user-day snapshot. Missing customers remain unobserved."""
    for d, rows in days.items():
        for values in history.values():
            values.pop(d, None)
        for code, row in rows.items():
            history.setdefault(code, {})[d] = row
