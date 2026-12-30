"""Preserve retryable I/O failures only inside a bounded daily pilot attempt."""

from contextlib import contextmanager
from contextvars import ContextVar

import psycopg


_RETRY_READS = ContextVar("daily_retry_reads", default=False)


@contextmanager
def retryable_reads():
    """Leave ordinary plan, status and legacy generation diagnostics unchanged."""
    token = _RETRY_READS.set(True)
    try:
        yield
    finally:
        _RETRY_READS.reset(token)


def transient(exc):
    return isinstance(exc, (TimeoutError, ConnectionError)) or (
        isinstance(exc, psycopg.Error) and exc.sqlstate in {"08000", "08003", "08006", "40001", "40P01", "57P03"})


def preserve_transient(exc):
    """A failed read cannot prove a missing input, a damaged archive or a failed check."""
    if _RETRY_READS.get() and transient(exc):
        raise exc
