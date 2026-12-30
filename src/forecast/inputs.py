"""Input provenance from frozen records only. Never resolve today's roster, weather or settlement."""

from datetime import timezone
from functools import cache

import psycopg
from psycopg.types.json import Jsonb

from ..versions import backend_version, fingerprint
from .storage import table_exists

_process_version = cache(backend_version)


def _fields(data, *names):
    return {k: data[k] for k in names if k in data}


def _inputs(kind, data):
    if kind == "review":
        # The presentation cache can be refreshed. Its original input identity cannot.
        return _fields(data, "adoption_id", "candidate_id", "review_id", "market", "portfolio",
                       "roster_version", "delivery_date", "settlement_revision", "snapshot_id",
                       "actual_scope", "semantics_id", "semantics_version", "unit")
    if kind == "adjustment":
        result = _fields(data, "request_id", "expected_revision", "current_at_edit", "actor", "reason", "source")
    elif kind == "adoption":
        result = _fields(data, "candidate_id", "revision", "mode", "actor", "confirmed_at",
                         "previous_adoption_id", "market", "portfolio", "delivery_date", "roster_version")
    else:
        header = data["header"] if kind == "period" else data
        result = _fields(header, "market", "portfolio", "delivery_date", "start_date", "end_date",
                         "scope", "horizon", "parent_period_id", "cutoff", "settlement_revision", "input", "method",
                         "roster_version", "weather_version", "correction_of", "shared_reference_dates")
        if "params" in header:
            result["params_sha256"] = fingerprint(header["params"])
        if kind == "period":
            result["days"] = [_fields(day, "date", "roster_version", "expected_candidate_id", "january_reference")
                              for day in data["calendar"]["days"]]
        else:
            if reference := (data.get("similar_days") or {}).get("january_reference"):
                result["january_reference"] = reference
            changes = {u["user_code"]: u["sample_changes"] for u in data.get("users", []) if u.get("sample_changes")}
            if changes:
                result["sample_changes_sha256"] = fingerprint(changes)
    if data.get("reference_weather"):
        result["reference_weather_sha256"] = fingerprint(data["reference_weather"])
    return dict(result, record_sha256=fingerprint(data))


def record(conn, kind, key, data, revision=0):
    """Only called on an actual insert, in the transaction that owns the business record."""
    inputs = _inputs(kind, data)
    if kind == "review":
        inputs["calculation_version"] = data.get("calculation_version")
    conn.execute("""
        INSERT INTO forecast.input_receipts (kind, subject_id, revision, inputs, backend_sha256)
        VALUES (%s,%s,%s,%s,%s)
    """, (kind, key, revision, Jsonb(inputs), _process_version()))


# Each query returns the same identity and frozen JSON used at insert time.
_RECORDS = {
    "candidate": ("candidates", "candidate_id", "0", "payload"),
    "period": ("periods", "period_id", "0",
               "jsonb_build_object('header',header,'calendar',calendar,'evidence',evidence)"),
    "adjustment": ("adjustments", "candidate_id", "revision",
                   "command || jsonb_build_object('request_id',request_id,'current_at_edit',current_at_edit)"),
    "adoption": ("adoptions", "adoption_id", "0", "snapshot"),
    "review": ("adoption_reviews", "adoption_id", "settlement_revision", "result"),
}


def _entries(conn, kind, key=None, through=None):
    table, column, rev, body = _RECORDS[kind]
    where = "TRUE" if key is None else f"{column}=%s"
    args = () if key is None else (key,)
    if through is not None:
        where += f" AND {rev}<=%s"
        args += (through,)
    receipts = {}
    if table_exists(conn, "input_receipts"):
        for subject, revision, inputs, backend, stamp in conn.execute("""
            SELECT subject_id, revision, inputs, backend_sha256, recorded_at FROM forecast.input_receipts
            WHERE kind=%s AND (%s::text IS NULL OR subject_id=%s) AND (%s::int IS NULL OR revision<=%s)
        """, (kind, key, key, through, through)):
            receipts[subject, revision] = inputs, backend, stamp.astimezone(timezone.utc).isoformat()
    if not table_exists(conn, table):
        if receipts:
            raise ValueError(f"输入凭据缺少业务表 {table}")
        return
    with conn.cursor(name="input_records") as cursor:
        cursor.itersize = 10
        cursor.execute(f"SELECT {column}, {rev}, {body} FROM forecast.{table} WHERE {where} ORDER BY 1,2", args)
        for subject, revision, data in cursor:
            inputs = _inputs(kind, data)
            original, backend, stamp = receipts.pop((subject, revision), (None, None, None))
            if original is not None:
                if kind == "review":
                    inputs["calculation_version"] = original["calculation_version"]
                if inputs != original:
                    raise ValueError(f"冻结记录与输入凭据不符 {kind} {subject} {revision}")
            yield dict(kind=kind, subject_id=subject, revision=revision, inputs=inputs,
                       recorded_at=stamp, backend_sha256=backend, origin="recorded" if backend else "legacy")
    if receipts:
        raise ValueError(f"输入凭据缺少对应的业务记录 {kind}")


def inventory(conn):
    rows = [row for kind in _RECORDS for row in _entries(conn, kind)]
    known = {(row["kind"], row["subject_id"]) for row in rows}
    for row in rows:
        if row["kind"] == "review":
            row["missing"] = [kind for kind in ("adoption", "candidate")
                              if (kind, row["inputs"].get(kind + "_id")) not in known]
    return rows


def trace(dsn, *, candidate_id=None, period_id=None, adoption_id=None, revision=None):
    """Trace a draft through a chosen edit, or an adoption and optionally one settlement review."""
    if sum(bool(key) for key in (candidate_id, period_id, adoption_id)) != 1:
        raise ValueError("请指定一个有效的预测或采用版本")
    with psycopg.connect(dsn) as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")

        def one(kind, key, number=0):
            for item in _entries(conn, kind, key):
                if item["revision"] == number:
                    return item
            raise LookupError(f"未找到已保存的记录 {kind} {key} {number}")

        if period_id:
            if revision is not None:
                raise ValueError("区间预测无需指定修订号")
            return [one("period", period_id)]
        tail = []
        if adoption_id:
            review = one("review", adoption_id, revision) if revision is not None else None
            try:
                adopted = one("adoption", adoption_id)
            except LookupError:
                if not review:
                    raise
                review["missing"] = ["adoption"]
                candidate_id = review["inputs"].get("candidate_id")
                if candidate_id:
                    try:
                        return [one("candidate", candidate_id), review]
                    except LookupError:
                        pass
                review["missing"].append("candidate")
                return [review]
            candidate_id = adopted["inputs"]["candidate_id"]
            tail.append(adopted)
            if review:
                if review["inputs"]["candidate_id"] != candidate_id:
                    raise ValueError("复盘与采用记录的候选版本不一致")
                tail.append(dict(review, missing=[]))
            revision = adopted["inputs"]["revision"]
        candidate = one("candidate", candidate_id)
        edits = list(_entries(conn, "adjustment", candidate_id, through=revision))
        if revision is None:
            revision = len(edits)
        if len(edits) != revision or any(item["revision"] != i for i, item in enumerate(edits, 1)):
            raise ValueError("人工调整修订号缺失或不连续")
        return [candidate, *edits, *tail]
