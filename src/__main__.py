"""One checkout-local command for the console script, python -m src and the POSIX shim."""

import argparse
from contextlib import redirect_stdout
from io import StringIO
import json
import os
import platform
import shutil
import subprocess
import sys

from .runtime import READ_ONLY, ROOT, check_write_paths, research_packages, runtime, windows_install


_VERSIONS = ("forecast-inputs", "forecast-list", "forecast-show", "forecast-generate", "roster-resolve", "roster-show")


def _environment(action, argv, parser_class):
    import psycopg
    from . import local_db
    from .markets.registry import WORKBENCH_MARKETS, enabled_markets, select_market
    from .migrations import migrate

    parser = parser_class(prog=f"gridline {action}", allow_abbrev=False)
    if action == "init":
        parser.add_argument("--market", choices=(*WORKBENCH_MARKETS, "all"), help="省略时保留本机已有选择")
        parser.add_argument("--running", action="store_true", help="只连接本目录已启动的 PostgreSQL，跳过启动步骤")
    args = parser.parse_args(argv)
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
                return 2, dict(report, status="blocked", errors=["market_configuration_conflict"],
                               next="check .local/forecast-schedule/settings.json or use a fresh checkout")
            report["markets"] = enabled_markets()
        if not args.running:
            local_db.start_database()
    try:
        report["database_version"] = migrate(local_db.local_connection(autostart=False), check=action == "doctor")
    except (FileNotFoundError, psycopg.Error, ValueError):
        return 2, dict(report, status="blocked", errors=["database_unavailable_or_outdated"], next="gridline init")
    return 0, dict(report, status="ready", errors=[])


def _setup(action, argv=None):
    code, report = _environment(action, sys.argv[2:] if argv is None else argv, argparse.ArgumentParser)
    print(json.dumps(report, ensure_ascii=False))
    return code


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


def _skill(args, parser_class):
    parser = parser_class(prog="gridline skill", description="输出随当前 CLI 分发的通用 SKILL.md", allow_abbrev=False)
    parser.parse_args(args)
    return (ROOT / "src/skills/gridline/SKILL.md").read_text(encoding="utf-8")


def _version():
    if (ROOT / "REVISION").is_file():
        return (ROOT / "REVISION").read_text(encoding="ascii").strip()[:12]
    from importlib.metadata import version, PackageNotFoundError
    try:
        return version("gridline-cli")
    except PackageNotFoundError:
        return "source"


def _prepare(args):
    action = args[0] if args else ""
    if action in ("report", "adoption", "roster-resolve", "forecast-generate"):
        os.umask(0o077)
    if (action == "research" or (action == "report" and "replay" in args)
            or action == "forecast" and {"compare", "primary", "--method=primary"}.intersection(args)):
        packages = research_packages(ROOT)
        if packages.is_dir():
            sys.path.insert(0, str(packages))
        os.environ.update(OPENBLAS_NUM_THREADS="1", VECLIB_MAXIMUM_THREADS="1")


def _business(args):
    """Return the original business payload without parsing terminal output."""
    from . import cli
    action = args[0] if args else ""
    if action in ("-h", "--help") and len(args) == 1:
        return 0, dict(read_only=cli.READS, writes=cli.WRITES, usage="gridline --json COMMAND --help")
    if action in ("-V", "--version") and len(args) == 1:
        return 0, {"version": _version()}
    if action == "skill":
        return 0, {"content": _skill(args[1:], cli.Parser)}
    if action == "doctor":
        return _environment(action, args[1:], cli.Parser)
    if action == "monitor":
        from .markets import inspection
        return inspection.execute(args[1:], compact=True)
    if action in _VERSIONS or action == "compare-cutoff":
        if READ_ONLY.get() and action not in cli.READS:
            return cli.read_only_blocked()
        from . import workbench
        options = workbench.command_parser(cli.Parser).parse_args(args)
        result = workbench.execute(options)
        if action == "forecast-list":
            keys = ("candidate_id", "generated_at", "market", "portfolio", "delivery_date", "cutoff", "coverage",
                    "observed_mwh", "total_mwh", "settlement_revision", "roster_version", "method", "correction_of")
            result = [{k: row[k] for k in keys if k in row} for row in result]
        return 0, result
    code, result = cli.execute(args)
    if not code and action == "context" and "reason" in result:
        result["reason"] = "source_unavailable"
    return code, result


def _json(args):
    from . import cli
    statuses = {0: "ok", 1: "failed", 2: "blocked", 64: "invalid_arguments"}
    command = None
    try:
        # Only argparse help is text. Never re-parse a printed business receipt.
        help_text = StringIO() if {"-h", "--help"}.intersection(args) else None
        with redirect_stdout(help_text):
            try:
                code, data = _business(args)
            except SystemExit as exc:
                if exc.code != 0 or not help_text or not help_text.getvalue():
                    raise cli.UsageError("invalid_arguments") from None
                code, data = 0, {"help": help_text.getvalue()}
        if code != 64:
            command = "help" if help_text and help_text.getvalue() else args[0]
        errors = data.get("errors", []) if code and isinstance(data, dict) else []
        if code and not errors:
            issues = (issue for day in data.get("days", []) for issue in day.get("issues", []))
            errors = list(dict.fromkeys(issues)) or [data.get("status", statuses[code])]
        result = dict(schema_version=1, command=command, status=statuses[code], errors=errors, data=data)
        line = json.dumps(result, default=str, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except cli.UsageError as exc:
        code, reason = 64, str(exc)
    except FileNotFoundError:
        code, reason = 2, "local_inputs_unavailable"
    except (OSError, ValueError, LookupError, RuntimeError):
        code, reason = 2, "setup_or_input_unavailable"
    except Exception:
        # Driver diagnostics and validation exceptions can contain private rows or credentials.
        code, reason = 1, "operation_failed"
    else:
        print(line)
        return code
    print(json.dumps(dict(schema_version=1, command=command, status=statuses[code], errors=[reason], data=None)))
    return code


def dispatch():
    args = sys.argv[1:]
    flags = {"--json", "--read-only"}
    if args and args[0] in flags:
        count = 2 if set(args[:2]) == flags else 1
        token = READ_ONLY.set("--read-only" in args[:count])
        args = args[count:]
        try:
            _prepare(args)
            return _json(args)
        finally:
            READ_ONLY.reset(token)
    action = args[0] if args else ""
    if action in ("-V", "--version") and len(args) == 1:
        from . import PROJECT_NAME
        print(PROJECT_NAME, _version())
        return 0
    if windows_install():
        if args == ["stop"]:
            from . import windows_db
            windows_db.stop()
            print(json.dumps(dict(command="stop", status="stopped", errors=[])))
            return 0
        if not args and sys.stdin.isatty() and sys.stdout.isatty():
            return _welcome()
    if action == "skill":
        print(_skill(args[1:], argparse.ArgumentParser), end="")
        return 0
    if action in ("init", "doctor"):
        return _setup(action)
    if action == "status":
        if sys.platform == "darwin":
            return subprocess.call([sys.executable, ROOT / "scripts/auto-update", *args], cwd=ROOT)
        return _setup("doctor")
    if action == "roster-import":
        print('{"status":"blocked","errors":["use_roster_preview_then_roster_confirm"]}')
        return 2
    _prepare(args)
    if action in ("load", "migrate", "compare-cutoff", "select-market", *_VERSIONS):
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
