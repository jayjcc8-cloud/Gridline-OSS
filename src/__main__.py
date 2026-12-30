"""One checkout-local command for the console script, python -m src and the POSIX shim."""

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys

from .runtime import ROOT, check_write_paths, research_packages, runtime, windows_install


def _setup(action, argv=None):
    import psycopg
    from . import local_db
    from .markets.registry import WORKBENCH_MARKETS, enabled_markets, select_market
    from .migrations import migrate

    parser = argparse.ArgumentParser(prog=f"gridline {action}", allow_abbrev=False)
    if action == "init":
        parser.add_argument("--market", choices=(*WORKBENCH_MARKETS, "all"), help="省略时保留本机已有选择")
        parser.add_argument("--running", action="store_true", help="只连接本目录已启动的 PostgreSQL，跳过启动步骤")
    args = parser.parse_args(sys.argv[2:] if argv is None else argv)
    report = dict(schema_version=1, command=action, platform=platform.system(), python=platform.python_version(),
                  markets=enabled_markets(), docker=bool(shutil.which("docker")), db_port=runtime.db_port,
                  database_version=None, scheduled=(ROOT / ".local/forecast-schedule/settings.json").is_file())
    if windows_install():
        report["database_engine"] = "native"
    if action == "init":
        check_write_paths(ROOT)
        if args.market:
            try:
                select_market(ROOT, args.market)
            except (ValueError, KeyError):
                print(json.dumps(dict(report, status="blocked", errors=["market_configuration_conflict"],
                                      next="check .local/forecast-schedule/settings.json or use a fresh checkout")))
                return 2
            report["markets"] = enabled_markets()
        if not args.running:
            local_db.start_database()
    try:
        report["database_version"] = migrate(local_db.local_connection(autostart=False), check=action == "doctor")
    except (FileNotFoundError, psycopg.Error, ValueError):
        print(json.dumps(dict(report, status="blocked", errors=["database_unavailable_or_outdated"],
                              next="gridline init"), ensure_ascii=False))
        return 2
    print(json.dumps(dict(report, status="ready", errors=[])))
    return 0


def _research(args):
    if not args or args[0] in ("-h", "--help") or args[1:2] in (["-h"], ["--help"]):
        print("gridline research replay START END [--leads 1 … 7] [--cutoff-time HH:MM | --frozen-only]")
        print("gridline research validate 留样路径…")
        return 0
    if args[0] not in ("replay", "validate"):
        return 64
    from .markets.registry import require_enabled
    require_enabled("hainan")
    from .modeling import hainan_forward
    flags = ["--primary", "--replay"] if args[0] == "replay" else ["--verify-primary"]
    sys.argv[1:] = [*flags, *args[1:]]
    return hainan_forward.main()


def _welcome():
    from .markets.registry import WORKBENCH_MARKETS, registered
    if (ROOT / ".local/market.json").exists():
        args = []
    else:
        codes = [*WORKBENCH_MARKETS, "all"]
        for i, code in enumerate(codes, 1):
            print(i, "全部" if code == "all" else registered(code).name)
        try:
            choice = input("gridline CLI · 选择本机市场，输入编号（回车取消） ").strip()
        except EOFError:
            return 0
        if choice not in map(str, range(1, len(codes) + 1)):
            return 0
        args = ["--market", codes[int(choice) - 1]]
    code = _setup("init", args)
    if not code:
        print("本机数据库已就绪。用 gridline --help 查看命令，用 gridline load 导入已授权的资料。")
    return code


def dispatch():
    args = sys.argv[1:]
    action = args[0] if args else ""
    if action in ("-V", "--version") and len(args) == 1:
        from . import PROJECT_NAME
        if (ROOT / "REVISION").is_file():
            version = (ROOT / "REVISION").read_text(encoding="ascii").strip()[:12]
        else:
            from importlib.metadata import version as installed_version, PackageNotFoundError
            try:
                version = installed_version("gridline-cli")
            except PackageNotFoundError:
                version = "source"
        print(PROJECT_NAME, version)
        return 0
    if action in ("web", "serve"):
        from . import web
        return web.main(args[1:])
    if windows_install():
        if args == ["stop"]:
            from . import windows_db
            windows_db.stop()
            print(json.dumps(dict(command="stop", status="stopped", errors=[])))
            return 0
        if not args and sys.stdin.isatty() and sys.stdout.isatty():
            return _welcome()
    if action in ("init", "doctor"):
        return _setup(action)
    if action == "status":
        if sys.platform == "darwin":
            return subprocess.call([sys.executable, ROOT / "scripts/auto-update", *args], cwd=ROOT)
        return _setup("doctor")
    if action == "roster-import":
        print('{"status":"blocked","errors":["use_roster_preview_then_roster_confirm"]}')
        return 2
    if action in ("report", "adoption", "roster-resolve", "forecast-generate"):
        os.umask(0o077)
    if action in ("load", "migrate", "compare-cutoff", "select-market", "forecast-inputs", "forecast-list",
                  "forecast-show", "forecast-generate", "roster-resolve", "roster-show"):
        from . import workbench
        return workbench.main()
    if action in ("schedule", "backup", "sync", "monitor"):
        sys.argv[1:] = args[1:]
        if action == "monitor":
            from .markets.inspection import main
        elif action == "schedule":
            from .forecast.schedule.__main__ import main
        elif action == "sync":
            from .update_data import main
        else:
            from .recovery import main
        return main()
    if action == "verify":
        if args[1:2] in (["--help"], ["-h"]):
            print("gridline verify 归档目录（只读复核）")
            return 0
        from . import daily
        return daily.main(["--verify", *args[1:]])
    if action == "research" or (action == "forecast" and {"compare", "primary", "--method=primary"}.intersection(args)):
        packages = research_packages(ROOT)
        if packages.is_dir():
            sys.path.insert(0, str(packages))
        os.environ.update(OPENBLAS_NUM_THREADS="1", VECLIB_MAXIMUM_THREADS="1")
    if action == "research":
        return _research(args[1:])
    from . import cli
    return cli.main(args or ["--help"])


def main():
    if os.name == "nt":
        for stream in (sys.stdin, sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8")
    try:
        return dispatch()
    except (ValueError, KeyError, OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        reason = "setup_or_input_unavailable"
        if windows_install() and isinstance(exc, subprocess.CalledProcessError):
            print(json.dumps(dict(schema_version=1, status="blocked", errors=["native_database_failed"],
                                  program=os.path.basename(exc.cmd[0]), exit_code=exc.returncode)))
            return 2
        if isinstance(exc, FileNotFoundError) and exc.filename == "docker":
            reason = "docker_unavailable"
        print(json.dumps(dict(schema_version=1, status="blocked", errors=[reason])))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
