"""Initialize and publish immutable forecasts across API and worker processes."""

from decimal import Context, localcontext

import psycopg

from ..migrations import ensure
from ..markets import begin_snapshot


def table_exists(connection, table):
    return connection.execute("SELECT to_regclass(%s) IS NOT NULL", ("forecast." + table,)).fetchone()[0]


def publish_snapshot(dsn, market, table, build_and_save, *, additional_tables=()):
    with psycopg.connect(dsn, autocommit=True) as connection:
        with connection.transaction():
            for name in (table, *additional_tables, "input_receipts"):
                ensure(connection, "forecast." + name)
        for attempt in range(3):
            try:
                with connection.transaction(), localcontext(Context(prec=28)):
                    begin_snapshot(connection, market)
                    return build_and_save(connection)
            except psycopg.errors.SerializationFailure:
                if attempt == 2:
                    raise
