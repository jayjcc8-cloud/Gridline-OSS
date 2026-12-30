"""Trader annotations for one forecast version or its review at a settlement revision."""

from datetime import datetime
import hashlib

import psycopg

from ..local_db import read_connection
from ..markets import LOCAL
from ..migrations import ensure
from .storage import table_exists


class NoteChanged(ValueError):
    pass


def check_confirmation(stamp):
    if stamp is None:
        return
    if not isinstance(stamp, str):
        raise ValueError("日报确认时间无效")
    moment = datetime.fromisoformat(stamp)
    if moment.utcoffset() is None or moment > datetime.now(LOCAL):
        raise ValueError("日报确认时间无效")


def forecast_key(snapshot):
    adoption = snapshot.get("adoption_id")
    return "forecast|adoption|" + adoption if adoption else "forecast|candidate|" + snapshot["candidate_id"]


def review_key(snapshot, revision, snapshot_id, actual_scope="file"):
    # Retain the identity of review notes saved before the report editor existed.
    version = snapshot.get("adoption_id") or "candidate|" + snapshot["candidate_id"]
    if actual_scope == "portfolio":
        version = "portfolio|" + version
    return "RV_" + hashlib.sha256(f"{version}|{revision}|{snapshot_id}".encode()).hexdigest()


def _fields(row):
    return {"note": row[0], "updated_at": row[1].isoformat(), "updated_by": row[2]} if row else {
        "note": None, "updated_at": None, "updated_by": None}


def read(dsn, key):
    with read_connection(dsn) as conn:
        if not table_exists(conn, "review_notes"):
            return _fields(None)
        row = conn.execute("SELECT note, updated_at, updated_by FROM forecast.review_notes WHERE review_id=%s",
                           (key,)).fetchone()
        return _fields(row)


def save(dsn, key, note, *, actor=None, expected=None):
    if len(note) > 4000:
        raise ValueError("日报说明不能超过 4000 字")
    with psycopg.connect(dsn) as conn:
        ensure(conn, "forecast.review_notes")
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('report_note'), hashtext(%s))", (key,))
        if expected is not None:
            current = conn.execute("SELECT note, updated_at, updated_by FROM forecast.review_notes WHERE review_id=%s",
                                   (key,)).fetchone()
            if current and note == current[0]:
                return _fields(current)
            if (current[0] if current else "") != expected:
                raise NoteChanged("说明已被其他人修改，请重新读取本版日报并核对")
        row = conn.execute("""INSERT INTO forecast.review_notes (review_id, note, updated_by) VALUES (%s,%s,%s)
            ON CONFLICT (review_id) DO UPDATE SET note=EXCLUDED.note, updated_at=now(), updated_by=EXCLUDED.updated_by
            RETURNING note, updated_at, updated_by""", (key, note, actor)).fetchone()
        return _fields(row)
