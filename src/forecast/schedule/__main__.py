"""Synchronize inputs and run the configured day-ahead forecast."""

import argparse
from collections import defaultdict
from contextlib import redirect_stdout
from datetime import datetime
import json

from ...local_db import ROOT
from ...markets import LOCAL
from ...runtime import check_write_paths
from . import DEFAULT_CUTOFF, _idle, cutoff_at, due_slot, enable, load_settings, set_cutoff, settings_path


def _portfolio_arguments(values):
    grouped = defaultdict(list)
    for value in values:
        market, separator, portfolio = value.partition("=")
        if not separator or not market or not portfolio:
            raise ValueError("业务盘参数须使用 MARKET=PORTFOLIO")
        grouped[market].append(portfolio)
    return dict(grouped)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--enable", action="store_true", help="写入本机定时预测配置")
    parser.add_argument("--portfolio", action="append", default=[], metavar="MARKET=PORTFOLIO",
                        help="启用时必填，可重复指定市场和业务盘")
    parser.add_argument("--cutoff", metavar="HH:MM", help=f"启用时的每日资料截止，默认北京时间 {DEFAULT_CUTOFF}")
    parser.add_argument("--set-cutoff", metavar="HH:MM",
                        help="修改现有各盘截止，若新旧任一时刻已到则次日生效。保留历史，不执行预测")
    args = parser.parse_args()
    check_write_paths(ROOT)
    if args.set_cutoff is not None:
        if args.enable or args.portfolio or args.cutoff is not None:
            parser.error("--set-cutoff 不可与启用参数同时使用")
        try:
            settings = set_cutoff(ROOT, args.set_cutoff)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        today = datetime.now(LOCAL).date()
        print(f"今日资料截止 {cutoff_at(settings, today):%H:%M}，后续每日截止 {settings['cutoff']}（北京时间）")
        return 0
    if args.enable:
        if not args.portfolio:
            parser.error("--enable 至少需要一个 --portfolio MARKET=PORTFOLIO")
        try:
            settings = enable(ROOT, _portfolio_arguments(args.portfolio),
                              DEFAULT_CUTOFF if args.cutoff is None else args.cutoff)
        except (ValueError, FileExistsError) as exc:
            parser.error(str(exc))
        print(f"已启用每日自动预测，截止 {settings['cutoff']}：{settings_path(ROOT)}")
        return 0
    if args.portfolio or args.cutoff is not None:
        parser.error("--portfolio 和 --cutoff 仅用于 --enable")
    settings = load_settings(ROOT)
    now = datetime.now(LOCAL)
    if due_slot(settings, now) is None:
        result = _idle(settings, now)
    else:
        from ...update_data import forecast_after_sync
        # The settlement importer can print file names. Stdout is reserved for one JSON receipt.
        with redirect_stdout(None):
            result = forecast_after_sync(settings)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result["status"] == "partial" else 0


if __name__ == "__main__":
    raise SystemExit(main())
