"""Manage only the private PostgreSQL cluster shipped in the Windows installer."""

import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

import psycopg
from psycopg.conninfo import make_conninfo

from . import primary
from .runtime import ROOT, check_write_paths, exclusive_lock, runtime

BIN = ROOT / "pgsql/bin"
DATA = ROOT / ".local/postgres"
VERSION = DATA / "PG_VERSION"


def _check():
    from .local_db import PASSWORD_FILE
    from .runtime import windows_install

    check_write_paths(ROOT)
    if not windows_install() or primary.CONFIG or (ROOT / ".local/automation-root").exists():
        raise RuntimeError("禁止接管现有数据库或定时任务")
    for path in (DATA, VERSION, DATA / "postmaster.pid", DATA / "server.log", BIN):
        if path.resolve() != path:
            raise ValueError("本机数据库路径无效")
    if DATA.exists() and (not PASSWORD_FILE.is_file() or VERSION.read_text().strip() != "17"):
        raise ValueError("本机数据库版本或凭据异常，禁止重新初始化")


def _run(*args, check=True):
    # initdb runs under a restricted token on Windows. It also invokes postgres
    # through a shell and must find the shipped binaries, even with a bare PATH.
    env = dict(os.environ, PATH=str(BIN) + os.pathsep + os.environ.get("PATH", ""))
    # An agent may collect both streams through pipes. No handle to those pipes
    # may survive in the long-running server or its Windows command interpreter.
    return subprocess.run(args, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
                          env=env, check=check).returncode


def _ctl(*args, check=True):
    return _run(BIN / "pg_ctl.exe", "-D", DATA, *args, check=check)


def _running():
    status = _ctl("status", check=False)
    if status not in (0, 3):
        raise RuntimeError("无法检查本机 PostgreSQL")
    return status == 0


def _initialize():
    from .local_db import PASSWORD_FILE, ensure_password

    if PASSWORD_FILE.exists():
        raise ValueError("本机数据库目录缺失，禁止替换已有数据")
    # A failed initdb must not strand a half-created cluster or a new password.
    with TemporaryDirectory(dir=DATA.parent) as tmp:
        stage = Path(tmp)
        # Inherited Administrators permissions disappear when initdb drops privileges.
        acl = Path(os.environ["SystemRoot"]) / "System32/icacls.exe"
        user = os.getlogin()
        domain = os.environ.get("USERDOMAIN")
        grant = (f"{domain}\\{user}" if domain else user) + ":(OI)(CI)F"
        _run(acl, stage, "/grant", grant)
        password = stage / "db-password"
        ensure_password(password)
        _run(BIN / "initdb.exe", "-D", stage / "cluster", "-U", "workbench", "-A", "scram-sha-256",
             "-E", "UTF8", "--no-locale", f"--pwfile={password}")
        # pg_ctl runs with the same restricted token. Its log must live inside
        # the granted directory rather than a sibling owned by Administrators.
        _run(acl, stage / "cluster", "/grant", grant)
        os.link(password, PASSWORD_FILE)
        try:
            (stage / "cluster").rename(DATA)
        except OSError:
            if password.samefile(PASSWORD_FILE):
                PASSWORD_FILE.unlink()
            raise


def resume():
    # Called only by commands that use the business database, never by doctor or help.
    _check()
    if DATA.exists() and not _running():
        start()


def start(*, initialize=False):
    from .local_db import development_connection

    _check()
    DATA.parent.mkdir(mode=0o700, exist_ok=True)
    with exclusive_lock(DATA.parent / "postgres.lock"):
        _check()
        if not DATA.exists():
            if not initialize:
                raise ValueError("本机数据库目录缺失")
            _initialize()
        if not _running():
            _ctl("-w", "-l", DATA / "server.log", "-o",
                 f"-p {runtime.db_port} -h 127.0.0.1", "start")
        try:
            dsn = make_conninfo(development_connection(), dbname="postgres")
            with psycopg.connect(dsn, autocommit=True) as conn:
                if Path(conn.execute("SHOW data_directory").fetchone()[0]).resolve() != DATA:
                    raise RuntimeError("本机数据库实例不匹配")
                if initialize and not conn.execute("SELECT 1 FROM pg_database WHERE datname = 'workbench'").fetchone():
                    conn.execute("CREATE DATABASE workbench")
        except psycopg.Error as exc:
            raise RuntimeError("请核对本机数据库状态和凭据") from exc


def stop():
    _check()
    if DATA.exists():
        with exclusive_lock(DATA.parent / "postgres.lock"):
            _check()
            if _running():
                _ctl("-w", "-m", "smart", "-t", "10", "stop")


def utility(command, *args, **streams):
    from .local_db import PASSWORD_FILE

    _check()
    if command not in ("pg_dump", "pg_restore"):
        raise ValueError("未知备份命令")
    subprocess.run([BIN / (command + ".exe"), "-h", "127.0.0.1", "-p", str(runtime.db_port), "-w", *args],
                   cwd=ROOT, env={**os.environ, "PGPASSWORD": PASSWORD_FILE.read_text().strip()},
                   check=True, **streams)
