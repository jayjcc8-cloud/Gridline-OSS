"""Check the installed executable on a clean CI worker, including Windows without Linux containers."""

from contextlib import contextmanager
from importlib.util import find_spec
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory

import psycopg
from psycopg.conninfo import make_conninfo

from src.local_db import PASSWORD_FILE, development_connection
from src.runtime import ROOT, runtime

CLI = Path(sys.executable).with_name("gridline.exe" if os.name == "nt" else "gridline")


def command(*args, code=0):
    # An installed command must emit UTF-8 even under a legacy Windows code page.
    env = dict(os.environ, PYTHONUTF8="0") if os.name == "nt" else None
    result = subprocess.run([CLI, *args], capture_output=True, cwd=ROOT.parent, timeout=120, env=env)
    assert result.returncode == code, (args, result.returncode, result.stderr.decode(errors="replace")[-300:])
    return json.loads(result.stdout)


@contextmanager
def database():
    if os.name != "nt":
        try:
            yield []
        finally:
            subprocess.run(runtime.compose("down", "--volumes"), cwd=ROOT, check=True)
        return

    # Windows hosted runners provide native PostgreSQL, without a Linux Docker daemon.
    bins = Path(os.environ["ProgramFiles"]) / "PostgreSQL/17/bin"
    PASSWORD_FILE.parent.mkdir()
    PASSWORD_FILE.write_text(secrets.token_urlsafe(32), encoding="ascii")
    # initdb drops the Administrators group. Keep its files in the CI workspace
    # and grant access directly to this worker, including the database it creates.
    with TemporaryDirectory(dir=PASSWORD_FILE.parent) as tmp:
        subprocess.run(["icacls", tmp, "/grant", f"{os.environ['USERNAME']}:(OI)(CI)F"], check=True)
        data = Path(tmp) / "data"
        subprocess.run([bins / "initdb.exe", "-D", data, "-U", "workbench", "-A", "scram-sha-256",
                        "-E", "UTF8", "--no-locale", f"--pwfile={PASSWORD_FILE}"], check=True)
        pg = [bins / "pg_ctl.exe", "-D", data, "-w"]
        subprocess.run([*pg, "-l", Path(tmp) / "server.log", "-o",
                        f"-p {runtime.db_port} -h 127.0.0.1", "start"], check=True)
        try:
            with psycopg.connect(make_conninfo(development_connection(), dbname="postgres"), autocommit=True) as conn:
                conn.execute("CREATE DATABASE workbench")
            yield ["--running"]
        finally:
            subprocess.run([*pg, "stop"], check=True)


def main():
    if os.environ.get("GITHUB_ACTIONS") != "true" or any((ROOT / p).exists() for p in (".local", "private-data")):
        raise SystemExit("Only run on a clean GitHub Actions checkout")
    assert not any(find_spec(name) for name in ("fastapi", "uvicorn", "starlette"))
    assert command("--read-only", "skill")["data"]["content"] == (ROOT / "src/skills/gridline/SKILL.md").read_text(encoding="utf-8")
    assert "daily plan" in command("--json", "--help")["data"]["read_only"]
    assert command("--read-only", "doctor", code=2)["data"]["database_version"] is None
    assert command("--read-only", "daily", "run", "--market", "hainan", code=2)["errors"] == ["read_only_violation"]
    assert command("doctor", code=2)["database_version"] is None
    assert command("monitor", "--market", "hainan", "--user-code", "用户甲", code=64)["errors"] == ["unsupported_view_options"]
    for action in ("replay", "validate"):
        subprocess.run([CLI, "research", action, "--help"], check=True)
    for action in ("day-ahead", "multi-day", "compare"):
        report = command("forecast", action, "--market", "hainan", "--delivery-date", "2026-12-30", code=2)
        assert report["status"] == "blocked" and not report["days"] and report["errors"] == ["schedule_unavailable"]
    for action in ("plan", "status"):
        report = command("daily", action, "--market", "hainan", code=2)
        day, = report["days"]
        assert report["status"] == "blocked" and "schedule_unavailable" in day["issues"]
        assert len(day["products"]) == len({p["product"] for p in day["products"]}) == 6
        assert all(p["status"] == "blocked" and "schedule_unavailable" in p["reasons"] for p in day["products"])
    assert not any((ROOT / p).exists() for p in (".local", "private-data"))
    with database() as flags:
        for market, other in (("hainan", "guangdong"), ("guangdong", "hainan")):
            selected = command("init", "--market", market, *flags)
            assert selected["markets"] == [market] and selected["status"] == "ready"
            assert command("init", *flags) == selected
            assert command("doctor")["database_version"] == selected["database_version"]
            assert command("--read-only", "doctor")["data"]["markets"] == [market]
            assert command("--read-only", "context", "--market", other, code=2)["errors"] == ["market_disabled"]
            assert not command("context", "--market", market, "--revisions", "monitor")["revisions"]
            assert command("monitor", "--market", market)["settlement_issue"]
            assert command("monitor", "--market", market, "--view", "user", "--profile",
                           "--user-code", "测试户", code=2)["status"] == "blocked"
            assert command("context", "--market", other, code=2)["errors"] == ["market_disabled"]
        assert len(command("init", "--market", "all", *flags)["markets"]) == 2
        suites = ["tests.test_agent_cli", "tests.test_windows_install", "tests.test_migrations", "tests.test_market_selection", "tests.test_daily_png",
                  "tests.test_hainan_review", "tests.test_hainan_replay", "tests.test_board_png",
                  "tests.test_board_reports", "tests.test_monitor", "tests.test_hainan_settlements",
                  "tests.test_guangdong_manual", "tests.test_guangdong_corrections",
                  "tests.test_update_data.WeatherSyncTest", "tests.test_update_data.WeatherCrashRecovery",
                  "tests.test_settlement_downloads", "tests.test_daily_headless"]
        subprocess.run([sys.executable, "-B", "-m", "unittest", *suites], check=True)


if __name__ == "__main__":
    main()
