"""Local entry points for the trader's load forecasting workbench."""

import argparse
import json
from datetime import datetime

from . import PROJECT_NAME
from .forecast import entrypoints
from .local_db import ROOT, local_connection, start_database
from .markets import comparison_at
from .markets.registry import ENABLED_MARKETS, MARKETS, WORKBENCH_MARKETS, load_market, select_market
from .migrations import migrate
from .portfolio.management import load_initial
from .runtime import check_write_paths


def command_parser(parser_class=argparse.ArgumentParser):
    parser = parser_class(prog="gridline", description=PROJECT_NAME, allow_abbrev=False)
    commands = parser.add_subparsers(dest="action", required=True)
    select = commands.add_parser("select-market", help="设置本目录启用的市场，下次命令生效")
    select.add_argument("market", choices=(*WORKBENCH_MARKETS, "all"))
    load = commands.add_parser("load", help="启动本机数据库并载入已启用市场的结算归档")
    load.add_argument("--if-present", action="store_true", help="首次启动允许尚未提供结算目录")
    upgrade = commands.add_parser("migrate", help="按顺序升级数据库，核对历史版本及表结构")
    upgrade.add_argument("--check", action="store_true", help="仅读取和检查")
    audit = commands.add_parser("compare-cutoff", help="在同一只读快照中比较归档与入库时间口径")
    audit.add_argument("--market", choices=ENABLED_MARKETS, required=True)
    audit.add_argument("--cutoff", type=datetime.fromisoformat, required=True)
    entrypoints.add_commands(commands)
    return parser


def execute(args):
    if args.action == "compare-cutoff":
        return comparison_at(local_connection(), args.market, args.cutoff)
    check_write_paths(ROOT)
    return entrypoints.run_command(args)


def main() -> None:
    parser = command_parser()
    args = parser.parse_args()
    if args.action == "select-market":
        try:
            select_market(ROOT, args.market)
        except (OSError, ValueError, KeyError) as error:
            parser.error(str(error))
        return
    if args.action in ("load", "migrate"):
        check_write_paths(ROOT)
        check_only = args.action == "migrate" and args.check
        if not check_only:
            start_database()
        try:
            version = migrate(local_connection(), check=check_only)
        except ValueError as error:
            parser.error(str(error))
        if args.action == "migrate":
            print(f"数据库结构已核对，版本 {version}")
            return
        for market in ENABLED_MARKETS:
            spec = MARKETS[market]
            if spec.settlement_dir is None:
                continue
            folder = ROOT / "private-data" / market
            directory = folder / spec.settlement_dir
            if args.if_present and not directory.exists() and not directory.is_symlink():
                print(f"{spec.name}尚无结算目录，保留数据库中已有数据。")
                continue
            try:
                result = load_market(market, folder, local_connection())
            except FileNotFoundError as exc:
                parser.error(f"{spec.name}结算原件不完整，请核对 {exc.filename}")
            summary = f"{spec.name}结算可查询 {result['revisions']} 个修订"
            if "registered_files" in result:
                summary += f"，已核对 {result['registered_files']} 项来源登记"
            if "rows" in result:
                summary += f"、{result['rows']} 个计量点日"
            print(summary + "。")
        for market in ENABLED_MARKETS:
            for packet in sorted((ROOT / "private-data" / market).glob("users/*/roster.json")):
                batch = load_initial(local_connection(), packet)
                print(f"代理名单 {batch['batch_id']} 已核对 {batch['records']} 户。")
    else:
        try:
            print(json.dumps(execute(args), ensure_ascii=False, default=str, allow_nan=False))
        except (ValueError, LookupError, OSError) as error:
            parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    main()
