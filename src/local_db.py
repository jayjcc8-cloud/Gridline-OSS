"""Provision and connect to the independent local workbench database."""

from contextlib import contextmanager
import os
import secrets
import subprocess
import tempfile

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg import sql
from psycopg.rows import dict_row, tuple_row

from . import primary
from .runtime import READ_ONLY, ROOT, check_write_paths, runtime, windows_install

PASSWORD_FILE = ROOT / ".local/db-password"


def local_connection(*, autostart=True) -> str:
    if windows_install() and autostart and not READ_ONLY.get():
        from . import windows_db
        windows_db.resume()
    if primary.local_business():
        dsn = make_conninfo(development_connection(), dbname="gridline_business", application_name="gridline-local")
    else:
        dsn = primary.connection() if primary.CONFIG else development_connection()
    if READ_ONLY.get():
        return make_conninfo(dsn, options="-c default_transaction_read_only=on")
    return dsn


def development_connection() -> str:
    return make_conninfo(
        host="127.0.0.1", port=runtime.db_port, dbname="workbench", user="workbench",
        password=PASSWORD_FILE.read_text(encoding="utf-8").strip(), connect_timeout=5,
    )


@contextmanager
def read_connection(dsn, row_factory=tuple_row):
    with psycopg.connect(dsn, row_factory=row_factory) as conn:
        yield conn


def begin_snapshot(connection, schema, *, read_only=False):
    connection.execute(sql.SQL("""
        SET TRANSACTION ISOLATION LEVEL REPEATABLE READ {};
        SET LOCAL search_path TO {}, pg_catalog;
        SET LOCAL TIME ZONE 'UTC'
    """).format(sql.SQL("READ ONLY" if read_only else "READ WRITE"), sql.Identifier(schema)),
                       prepare=False)


@contextmanager
def read_snapshot(dsn, schema):
    with read_connection(dsn, dict_row) as connection:
        begin_snapshot(connection, schema, read_only=True)
        yield connection


def start_database() -> None:
    check_write_paths(ROOT)
    if primary.CONFIG and not primary.local_business():
        with psycopg.connect(local_connection()) as conn:
            if conn.execute("SELECT pg_is_in_recovery() OR current_setting('transaction_read_only') = 'on'").fetchone()[0]:
                raise RuntimeError("主库当前只读，不能执行写入")
        return
    if primary.local_business() and not PASSWORD_FILE.is_file():
        raise RuntimeError("本机业务库凭据缺失，禁止重新初始化")
    if windows_install():
        from . import windows_db
        windows_db.start(initialize=True)
        return
    ensure_password(PASSWORD_FILE)
    subprocess.run(runtime.compose("up", "--wait", "db"), cwd=ROOT, check=True,
                   env={**os.environ, "GRIDLINE_DB_PORT": str(runtime.db_port)})


def ensure_password(path):
    path.parent.mkdir(mode=0o700, exist_ok=True)
    if not path.exists():
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete_on_close=False) as secret:
            secret.write(secrets.token_urlsafe(32))
            secret.close()
            try:
                os.link(secret.name, path)
            except FileExistsError:
                pass
