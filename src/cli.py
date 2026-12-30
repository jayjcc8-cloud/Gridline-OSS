"""Parse Gridline commands before importing database clients or settings."""

import argparse
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import re
import sys
from zoneinfo import ZoneInfo

from . import PROJECT_NAME, daily_receipt as receipt
from .daily_archive import PERIOD_ID, DeliveryError, valid_pilot_db
from .runtime import READ_ONLY


_RETAIL = "海南零售"

# Discovery and the execution guard use the same allowlist. Classify parsed actions, never raw flags.
READS = (
    "skill", "doctor", "context", "monitor", "upstream", "quality", "actuals", "positions", "rosters", "audit",
    "compare-cutoff", "forecast-list", "forecast-show", "forecast-inputs", "roster-show", "period-day",
    "forecast day-ahead", "forecast multi-day", "forecast compare", "daily plan", "daily status",
    "roster-preview", "adoption preview", "report", "report status", "report replay", "review",
)
WRITES = (
    "roster-confirm", "roster-resolve", "position-register", "forecast-generate", "period-adjust",
    "daily run", "daily snapshot", "daily pilot", "adoption confirm", "report draft", "report confirm",
    "report preview", "report render",
)


def read_only_blocked():
    return 2, dict(status="blocked", errors=["read_only_violation"])


def _command(args):
    if args.group == "report":
        return f"report {args.copy_action}" if args.copy_action else "report"
    if args.group in ("daily", "forecast", "adoption"):
        return f"{args.group} {args.action}"
    return args.group


class UsageError(ValueError):
    """Only constant codes may cross the JSON boundary."""


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        kwargs["allow_abbrev"] = False
        super().__init__(*args, **kwargs)

    def error(self, message):
        # argparse messages contain the original value, sometimes even an entire connection string.
        raise UsageError("invalid_arguments")


class Once(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            raise UsageError("duplicate_option")
        setattr(namespace, self.dest, values)


def _date(value):
    day = date.fromisoformat(value)
    if day.isoformat() != value:
        raise ValueError
    return day


def _positive(value):
    if not re.fullmatch("[1-9][0-9]*", value):
        raise ValueError
    return int(value)


def _timestamp(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError
    return stamp


def parser():
    from .runtime import windows_install
    stop = " · stop" if windows_install() else ""
    root = Parser(prog="gridline", usage="gridline [--json] [--read-only] 命令 [参数]",
                  description=f"{PROJECT_NAME} · 电力交易预测与复核。forecast、按版本查询日报和 review 只读，daily run 按原定时计划运行。",
                  formatter_class=argparse.RawDescriptionHelpFormatter,
                  epilog=(
                      "Agent   skill · --json --help · --read-only doctor\n"
                      f"环境    init [--market guangdong|hainan|all] · doctor · select-market · migrate · --version{stop}\n"
                      "资料    load · sync · status · schedule · backup · compare-cutoff\n"
                      "实绩    monitor --market 市场 [--view user --user-code 编码 --profile]\n"
                      "版本    forecast-list · forecast-show · forecast-inputs · roster-show · verify 目录\n"
                      "写入    forecast-generate · roster-resolve\n"
                      "研究    research replay 开始日 结束日 · research validate 留样路径\n\n"
                      "用 gridline 命令 --help 查看参数。gridline --json --help 列出机器可用命令。\n"
                      "前置 --read-only 返回 JSON，仅允许查询和只读预览，不启动数据库。"))
    groups = root.add_subparsers(dest="group", required=True, metavar="命令", title="业务命令")
    for name, help_text in (("period-day", "核对多日预测中指定日期的逐户曲线和衍生版本"),
                            ("period-adjust", "按指定父版本另存单户 24 段调整，保留原预测")):
        cmd = groups.add_parser(name, help=help_text, description=help_text)
        cmd.set_defaults(operation=True)
        cmd.add_argument("--period-id", required=True, action=Once, help="冻结预测 PF_…")
        cmd.add_argument("--date", required=True, action=Once, type=_date, help="交割日")
        if name == "period-adjust":
            cmd.add_argument("--file", required=True, action=Once, type=Path,
                             help="JSON 字段 user_code、values（24 段 MWh 字符串）、actor、reason、source")
    for name, help_text in (
        ("context", "查询业务盘和结算修订"),
        ("audit", "查询最近的名单、预测更正、采用和持仓记录"),
        ("upstream", "只读上游批次和台账到件状态"),
        ("quality", "核对业务盘缺失、零电量和异常"),
        ("actuals", "读取按交割日名单汇总的分时实绩"),
        ("positions", "只读持仓版本、交付状态和分时敞口"),
        ("rosters", "只读两日名单变化和批次来源"),
        ("roster-preview", "只读预览标准化名单文件，生成确认依据"),
        ("roster-confirm", "核对预览和原件后写入名单批次"),
        ("position-register", "按 JSON 文件及预期版本登记 24 段净持仓"),
    ):
        cmd = groups.add_parser(name, help=help_text, description=help_text)
        cmd.set_defaults(operation=True)
        cmd.add_argument("--market", required=True, action=Once, choices=["hainan", "guangdong"])
        if name == "context":
            cmd.add_argument("--revisions", action=Once, choices=["monitor", "reports"])
        if name == "upstream":
            cmd.add_argument("--details", action="store_true", help="包含逐户和市场明细")
        if name in ("context", "audit", "upstream"):
            continue
        cmd.add_argument("--portfolio", required=True, action=Once)
        cmd.add_argument("--date", required=True, action=Once, type=_date, help="业务日期，名单写入时为核对日")
        if name in ("quality", "actuals"):
            cmd.add_argument("--revision", required=True, action=Once, type=_positive)
            cmd.add_argument("--days", action=Once, type=_positive, help="向前统计，默认 1 日")
        elif name == "rosters":
            cmd.add_argument("--target", action=Once, type=_date, help="对比日，默认同日")
        elif name in ("roster-preview", "roster-confirm", "position-register"):
            cmd.add_argument("--file", required=True, action=Once, type=Path)
            if name == "roster-confirm":
                cmd.add_argument("--preview-file", required=True, action=Once, type=Path)
    forecast = groups.add_parser("forecast", help="只读日前、多日试算和同截止算法对比")
    forecast.add_argument("action", choices=["day-ahead", "multi-day", "compare"])
    forecast.add_argument("--market", required=True, action=Once, choices=["hainan", "guangdong"])
    forecast.add_argument("--portfolio", action=Once, help="海南默认海南零售，广东须指定业务盘")
    forecast.add_argument("--delivery-date", action=Once, type=_date, required=True, help="交割日或区间首日")
    forecast.add_argument("--period-end", action=Once, type=_date,
                          help="连续 2 至 7 日。multi-day 和指定 --period-id 时默认七日，其他对比默认单日")
    forecast.add_argument("--cutoff", action=Once, type=_timestamp, help="带时区的截止时刻，默认按交割日前一日的历史计划")
    forecast.add_argument("--method", action=Once, choices=["workbench", "primary"],
                          help="默认 workbench。primary 为海南零售分层选日研究版。compare 同时计算两版")
    evidence = forecast.add_mutually_exclusive_group()
    evidence.add_argument("--candidate-id", action=Once, help="核对同截止的原始日前候选 FC_…")
    evidence.add_argument("--period-id", action=Once, help="核对同区间、同截止的原始多日版本 PF_…")
    adopt = groups.add_parser("adoption", help="海南次日试算与采用，写入前由本机用户确认")
    adopt.add_argument("action", choices=["preview", "confirm"])
    adopt.add_argument("--preview-file", type=Path, action=Once, help="confirm 必填，原始预览 JSON 回执")
    for name, description in (("report", "按版本查日报，或按归档管理文案及出图"), ("review", "用指定结算修订复盘指定版本")):
        sheet = groups.add_parser(name, help=description)
        if name == "report":
            sheet.add_argument("copy_action", nargs="?", choices=["draft", "status", "preview", "confirm", "render", "replay"],
                               help="replay 只读复算已登记的海南历史复盘，其他动作查询、审稿或出图")
            sheet.add_argument("archive", nargs="?", help="归档目录名。draft 和 confirm 从标准输入读取 JSON")
            sheet.add_argument("--market", choices=["guangdong", "hainan"], action=Once, help="日报市场")
            sheet.add_argument("--kind", choices=["forecast", "review"], action=Once)
            sheet.add_argument("--date", type=_date, action=Once)
            sheet.add_argument("--portfolio", action=Once)
            sheet.add_argument("--expected", action=Once, help="海南单日复盘 preview 和 render 须填写当前 sheet.expected")
        source = sheet.add_mutually_exclusive_group(required=name == "review")
        for kind in ("candidate", "adoption", "algorithm"):
            source.add_argument(f"--{kind}-id", action=Once)
        if name == "review":
            sheet.add_argument("--revision", type=_positive, action=Once, help="候选和采用复盘必填，算法使用原留样评分")
        sheet.set_defaults(action=name)
    cli = groups.add_parser("daily", help="海南零售日清、计划、归档与隔离试跑",
                 description="plan 只读预检，status 只读核对定时归档。run 先接收并核验云端数据，"
                             "再生成或复用海南零售七日归档。非当前交割日仅复验本机。snapshot 从本机主库只读提取，只新建隔离库。"
                             "pilot 须指定已有隔离库和交割日，在本机保存多日试算及六项交付包。"
                             "不会补造定时候选、采用或发件。",
                 epilog="退出码 0 预检可执行或核验通过，2 受阻、待处理或归档有缺口，1 缺件或失败，64 参数错误。"
                        "实绩部分到件时预检可带 settlement_partial 告警继续，核验通过不代表送达。")
    cli.add_argument("action", choices=["plan", "status", "run", "snapshot", "pilot"])
    cli.add_argument("--market", required=True, action=Once, choices=["hainan"], help="仅支持海南市场")
    cli.add_argument("--portfolio", action=Once, help="定时预测启用的业务盘，默认海南零售")
    cli.add_argument("--delivery-date", action=Once, type=_date, metavar="YYYY-MM-DD",
                     help="交割日，pilot 必填，plan、status 和 run 默认北京时间明天")
    cli.add_argument("--period-end", action=Once, type=_date, metavar="YYYY-MM-DD",
                     help="多日末日，plan 和 status 可选 2 至 366 天，run --latest 可选 2 至 7 天，默认 7 天")
    cli.add_argument("--lookback-days", action=Once, type=_positive, metavar="N",
                     help="含目标日在内回看 1 至 31 天，默认 1 天。pilot 最多 7 天，逐日滚动七日窗口")
    cli.add_argument("--revision", action=Once, type=_positive, help="指定结算修订号")
    cli.add_argument("--review-date", action=Once, type=_date, metavar="YYYY-MM-DD", help="复盘日，须早于交割日")
    cli.add_argument("--expect-arrival-date", action=Once, type=_date, metavar="YYYY-MM-DD",
                     help="独立核对指定日结算整批到站，须早于交割日。仅限单日，不影响复盘日期")
    review = cli.add_mutually_exclusive_group()
    review.add_argument("--review-candidate", action=Once, help="指定复盘原始候选 FC_…")
    review.add_argument("--review-adoption", action=Once, help="指定复盘试算 TR_… 或正式采用 AD_…")
    cli.add_argument("--pilot-db", action=Once, help="本机隔离库 gridline_daily_pilot_YYYYMMDD_HHMM，snapshot 和 pilot 必填")
    cli.add_argument("--settlement-at-cutoff", action="store_true",
                     help="仅 pilot，逐日以资料截止前已入库结算修订复盘，使用本次核对时的评分")
    cli.add_argument("--refresh", action="store_true", help="仅 pilot，复验原包后重算同范围。默认只复验并复用原包")
    cli.add_argument("--latest", action="store_true", help="仅 run，按本次同步核验时刻另存次日起的滚动试算，默认七天，保留原定时版")
    cli.add_argument("--json", action="store_true", help="输出单个 JSON 对象（默认）")
    return root


def _validate_read(args, now):
    if now.utcoffset() is None:
        raise UsageError("invalid_clock")
    if args.candidate_id is not None and not receipt.CANDIDATE.fullmatch(args.candidate_id):
        raise UsageError("invalid_candidate_id")
    if args.group != "forecast":
        if args.adoption_id is not None and not receipt.ADOPTION.fullmatch(args.adoption_id):
            raise UsageError("invalid_adoption_id")
        if args.algorithm_id is not None and not re.fullmatch("AF_(hainan|guangdong)_[0-9a-f]{64}", args.algorithm_id):
            raise UsageError("invalid_algorithm_id")
        if args.group == "review" and (bool(args.algorithm_id) == bool(args.revision)
                                       or args.revision and args.revision > 2147483647):
            raise UsageError("invalid_revision")
        return
    if args.portfolio is None and args.market == "hainan":
        args.portfolio = _RETAIL
    if not args.portfolio or not args.portfolio.isprintable() or args.portfolio.strip() != args.portfolio:
        raise UsageError("invalid_portfolio")
    if args.action == "compare":
        if args.method:
            raise UsageError("invalid_method")
        args.method = "compare"
    args.method = args.method or "workbench"
    if args.method != "workbench" and (args.market != "hainan" or args.portfolio != _RETAIL):
        raise UsageError("method_not_supported")
    start = args.delivery_date
    if args.period_end and args.action == "day-ahead":
        raise UsageError("invalid_period")
    if (args.action == "multi-day" or args.action == "compare" and args.period_id) and not args.period_end:
        args.period_end = start + timedelta(days=6)
    if (start == date.min or (args.period_end or start) == date.max
            or (args.period_end and not receipt.valid_rolling_period(start, args.period_end))
            or (args.candidate_id and args.period_end)
            or (args.period_id is not None and (not args.period_end or not PERIOD_ID.fullmatch(args.period_id)))):
        raise UsageError("invalid_period")
    args.period_end = args.period_end or start
    if args.cutoff:
        business_day = args.cutoff.astimezone(ZoneInfo("Asia/Shanghai")).date()
        if (args.cutoff > now or business_day >= start
                or args.method != "workbench" and (args.period_end - business_day).days > 7):
            raise UsageError("invalid_cutoff")


def _validate(args, now):
    if now.utcoffset() is None:
        raise UsageError("timezone_required")
    if args.portfolio is None:
        args.portfolio = _RETAIL
    elif not args.portfolio.isprintable() or not args.portfolio.strip() or args.portfolio != args.portfolio.strip():
        raise UsageError("invalid_portfolio")
    if args.pilot_db is not None and not valid_pilot_db(args.pilot_db):
        raise UsageError("invalid_pilot_db")
    if args.latest and (args.action != "run" or args.delivery_date):
        raise UsageError("invalid_latest_options")
    if args.action == "run" and (args.portfolio != _RETAIL or any((
            args.pilot_db, args.period_end and not args.latest, args.lookback_days, args.revision, args.review_date,
            args.expect_arrival_date, args.review_candidate is not None, args.review_adoption is not None,
            args.settlement_at_cutoff, args.refresh))):
        raise UsageError("invalid_run_options")
    if args.action == "snapshot":
        if not args.pilot_db or any((args.delivery_date, args.period_end, args.lookback_days, args.revision,
                                     args.review_date, args.expect_arrival_date, args.review_candidate is not None,
                                     args.review_adoption is not None, args.settlement_at_cutoff, args.refresh)):
            raise UsageError("invalid_snapshot_options")
        return
    if args.revision is not None and args.revision > 2147483647:
        raise UsageError("invalid_revision")
    if args.review_candidate is not None and not receipt.CANDIDATE.fullmatch(args.review_candidate):
        raise UsageError("invalid_review_candidate")
    if args.review_adoption is not None and not receipt.ADOPTION.fullmatch(args.review_adoption):
        raise UsageError("invalid_review_adoption")
    args.lookback_days = args.lookback_days or 1
    if args.action == "pilot":
        if not args.pilot_db or not args.delivery_date:
            raise UsageError("pilot_requires_database_and_date")
        if (args.lookback_days > 7 or args.period_end or args.review_date or args.review_candidate
                or args.review_adoption or (args.settlement_at_cutoff and args.revision)):
            raise UsageError("invalid_pilot_options")
    elif args.refresh or args.settlement_at_cutoff:
        raise UsageError("pilot_only_option")
    if args.lookback_days > 31:
        raise UsageError("invalid_lookback")
    if args.lookback_days > 1 and any((args.review_date, args.review_candidate, args.review_adoption,
                                      args.revision, args.expect_arrival_date)):
        raise UsageError("fixed_review_requires_one_day")
    args.delivery_date = args.delivery_date or now.astimezone(ZoneInfo("Asia/Shanghai")).date() + timedelta(days=1)
    args.period_end = args.period_end or args.delivery_date + timedelta(days=6)
    # Every day needs its previous day's cutoff. The final hourly interval ends at midnight.
    if (args.delivery_date.toordinal() <= args.lookback_days or args.period_end == date.max
            or not 1 <= (args.period_end - args.delivery_date).days <= 365
            or args.latest and not receipt.valid_rolling_period(args.delivery_date, args.period_end)):
        raise UsageError("invalid_period")
    if args.review_date is not None and not date.min < args.review_date < args.delivery_date:
        raise UsageError("invalid_review_date")
    if args.expect_arrival_date is not None and args.expect_arrival_date >= args.delivery_date:
        raise UsageError("invalid_arrival_date")


def _inspect(args, start, end, now):
    from .daily_readiness import inspect_day

    day = inspect_day(args.action, market=args.market, portfolio=args.portfolio, delivery_date=start,
                      period_end=end, review_date=args.review_date, revision=args.revision, pilot_db=args.pilot_db,
                      review_candidate=args.review_candidate, review_adoption=args.review_adoption,
                      expected_arrival_date=args.expect_arrival_date, now=now)
    receipt.validate(day, args.action, args.market, args.portfolio, start, end, args.expect_arrival_date,
                     review_date=args.review_date, revision=args.revision, review_candidate=args.review_candidate,
                     review_adoption=args.review_adoption)
    # Check here so a malformed value can only invalidate its own day.
    json.dumps(day, allow_nan=False)
    return day


def _daily(args, now):
    days = []
    executions = []
    sync = None
    for offset in reversed(range(args.lookback_days)):
        shift = timedelta(days=offset)
        start, end = args.delivery_date - shift, args.period_end - shift
        try:
            if args.action == "run":
                from .update_data import run_hainan_daily
                with redirect_stdout(None):
                    day, sync = run_hainan_daily(start, now, latest=args.latest, period_end=end)
                if args.latest and (sync["status"] != "verified" or sync.get("failed_steps")):
                    blocked = sync["status"] == "blocked"
                    reason = "inputs_unavailable" if blocked else "forecast_or_archive_failed"
                    day = receipt.failed_day(args.market, start, end, latest=True, reason=reason, blocked=blocked)
                else:
                    latest_cutoff = datetime.fromisoformat(sync["checked_at"]) if args.latest else None
                    receipt.validate(day, "status", args.market, args.portfolio, start, end, latest_cutoff=latest_cutoff)
                json.dumps(day, allow_nan=False)
            elif args.action == "pilot":
                attempts = []
                executions.append(dict(delivery_date=str(start), attempts=attempts))
                from .daily_pilot import run_day
                day = run_day(args, start, end, now, attempts)
            else:
                day = _inspect(args, start, end, now)
        except Exception:
            # An unavailable dependency or a bad receipt must not drop this slot or hide other days.
            day = receipt.failed_day(args.market, start, end, args.review_date, args.expect_arrival_date, latest=args.latest)
        days.append(day)
    status = receipt.worst_status(day["status"] for day in days)
    portfolio = args.portfolio if any(day.get("portfolio") == args.portfolio for day in days) else None
    errors = []
    if status == "failed":
        errors = days[0]["issues"] if args.latest else ["inspection_failed"]
    report = dict(schema_version=1, command=f"daily {args.action}", market=args.market, portfolio=portfolio,
                  checked_at=now.isoformat(), pilot_db=args.pilot_db, status=status, days=days, errors=errors)
    if args.action == "run":
        mode = "sync_and_forecast_latest" if args.latest else "sync_and_forecast"
        if sync and sync["status"] == "recheck_only":
            mode = "local_recheck"
        report.update(mode=mode, sync=sync, started_at=now.isoformat(),
                      checked_at=datetime.now(ZoneInfo("Asia/Shanghai")).isoformat())
        if sync and status != "failed":
            if sync["status"] == "blocked":
                report.update(status="blocked", errors=["inputs_unavailable"])
            elif sync.get("failed_steps"):
                report.update(status="failed", errors=["forecast_or_archive_failed"])
            elif (sync["status"] == "verified" and days[0]["archive"]
                  and {p["product"] for p in days[0]["products"] if p["verification"] in ("verified", "gaps")}
                  >= {"forecast", "review"}):
                # The agent reviews both texts with the user. A CSV, even with a saved note, grants no consent.
                report["report_copy"] = dict(archive=days[0]["archive"], required=["forecast", "review"],
                                              instruction="分别提交预测分析和复盘分析，用户确认两篇原文后再由 Agent 生成两张 PNG。")
    if executions:
        selection = "cutoff" if args.settlement_at_cutoff else "revision" if args.revision else "latest"
        report.update(mode="isolated_replay", settlement_selection=selection, executions=executions,
                      started_at=now.isoformat(), checked_at=datetime.now(ZoneInfo("Asia/Shanghai")).isoformat())
    return report


def _snapshot(args):
    report = dict(schema_version=1, command="daily snapshot", market=args.market, pilot_db=args.pilot_db,
                  status="failed", errors=["snapshot_failed"], snapshot=None)
    try:
        from . import daily_snapshot
        try:
            summary = daily_snapshot.create(args.pilot_db, args.portfolio)
        except daily_snapshot.SnapshotError as exc:
            if exc.code in daily_snapshot.ERROR_CODES and re.fullmatch("[a-z][a-z0-9_]*", exc.code):
                report["errors"] = [exc.code]
        else:
            if isinstance(summary, dict):
                json.dumps(summary, allow_nan=False)
                report.update(status="created", errors=[], snapshot=summary)
    except Exception:
        # Connection and COPY failures can include the input row or the complete DSN.
        pass
    return report


def _preview(args, now):
    from .forecast import comparison, schedule
    from .local_db import local_connection

    if args.cutoff is None:
        try:
            settings = schedule.load_settings()
        except FileNotFoundError:
            return dict(status="blocked", errors=["schedule_unavailable"])
        cutoff = schedule.planned_cutoff(args.delivery_date, settings, args.market, args.portfolio)
        if cutoff is None:
            return dict(status="blocked", errors=["portfolio_disabled"])
    else:
        cutoff = args.cutoff
    if cutoff > now:
        return dict(status="pending", cutoff=cutoff.isoformat(), errors=["before_cutoff"])
    return comparison.preview(local_connection(), market=args.market, portfolio=args.portfolio,
                              start=args.delivery_date, end=args.period_end, cutoff=cutoff, method=args.method,
                              candidate_id=args.candidate_id, period_id=args.period_id, scheduled=args.cutoff is None)


def _sheet(args):
    from psycopg.conninfo import make_conninfo
    from .forecast import algorithm_reports, daily_reports
    from .local_db import local_connection

    # Even a legacy review must not initialize or refresh the review cache here.
    dsn = make_conninfo(local_connection(), options="-c default_transaction_read_only=on")
    review = args.group == "review"
    if args.algorithm_id:
        result = algorithm_reports.daily(dsn, args.algorithm_id, "review" if review else "forecast")
        complete = result["coverage"] == result["roster"] and (
            not review or (result["settled"] or {}).get("users") == result["roster"])
    elif review:
        build = daily_reports.candidate_review_report if args.candidate_id else daily_reports.review_report
        result = build(dsn, args.candidate_id or args.adoption_id, args.revision, actual_scope="portfolio")
        complete = result["summary"]["complete"] and all(
            h["complete"] and h["forecast_mwh"] is not None and h["actual_mwh"] is not None for h in result["hours"])
    else:
        build = daily_reports.candidate_report if args.candidate_id else daily_reports.forecast_report
        result = build(dsn, args.candidate_id or args.adoption_id)
        complete = result["summary"]["missing_cells"] == 0
    fields = ("market", "portfolio", "delivery_date", "cutoff", "candidate_id", "adoption_id", "algorithm_id",
              "report_type", "report_status", "mode", "method", "method_version", "settlement_revision", "actual_scope",
              "forecast_settlement_revision", "status", "source", "input_revision", "frozen_at", "through",
              "summary", "hours", "coverage", "roster", "forecast", "total_mwh", "settled", "unit")
    report = {k: result[k] for k in fields if k in result}
    # The legacy API groups trial and confirmed decisions under the same report status.
    if report.get("mode") == "trial":
        report["report_status"] = "trial"
    return dict(status="ready" if complete else "gaps", mode="read_only", report=report)


def _read(args, now):
    forecast = args.group == "forecast"
    command = f"forecast {args.action}" if forecast else args.group
    result = dict(schema_version=1, command=command, checked_at=now.isoformat(), errors=[])
    if forecast:
        result.update(market=args.market, portfolio=args.portfolio, days=[])
    try:
        from .forecast.candidates import ForecastInputsChanged, VersionNotFound
        from .hainan_readiness import SyncRequired
        from .markets import SettlementRevisionNotFound
        from .modeling.similar_decision import NoReference
        from .portfolio.rosters import NoRosterBaseline
        try:
            with redirect_stdout(None):
                data = _preview(args, now) if forecast else _sheet(args)
            json.dumps(data, allow_nan=False)
            result.update(data)
        except ForecastInputsChanged:
            result.update(status="blocked", errors=["frozen_control_mismatch"])
        except DeliveryError:
            result.update(status="blocked", errors=["archive_invalid"])
        except VersionNotFound:
            result.update(status="blocked", errors=["version_not_found"])
        except SettlementRevisionNotFound:
            result.update(status="blocked", errors=["revision_not_found"])
        except NoRosterBaseline:
            result.update(status="blocked", errors=["roster_unavailable"])
        except SyncRequired:
            result.update(status="blocked", errors=["sync_required"])
        except NoReference:
            result.update(status="blocked", errors=["no_reference"])
        except FileNotFoundError:
            result.update(status="blocked", errors=["local_inputs_unavailable"])
    except ImportError:
        result.update(status="failed", errors=["dependency_unavailable"])
    except Exception:
        result.update(status="failed", errors=["preview_failed" if forecast else "report_failed"])
    return result


def _preview_file(path, command):
    record = json.loads(path.read_bytes())
    if (isinstance(record, dict) and record.get("schema_version") == 1 and record.get("command") == command
            and record.get("status") == "ok" and record.get("errors") == [] and "data" in record):
        return record["data"]
    return record


def _operation(args, now):
    from pydantic import TypeAdapter
    from .local_db import local_connection
    from .markets import quality, read_snapshot
    from .markets.registry import registered
    from .portfolio import management
    from .portfolio.scope import Portfolio
    from .trading import positions

    action = args.group
    if action in ("period-day", "period-adjust"):
        from .forecast import periods
        if not PERIOD_ID.fullmatch(args.period_id):
            raise UsageError("invalid_period")
        if action == "period-day":
            return periods.day_detail(local_connection(), args.period_id, args.date, include_context=True)
        request = periods.UserAdjustment.model_validate_json(args.file.read_bytes())
        saved = periods.adjust_user(local_connection(), args.period_id, args.date, **request.model_dump())
        return {"period_id": saved["period_id"], "parent_period_id": args.period_id}
    market = args.market
    if action in ("context", "audit"):
        from . import operations
        return operations.context(market, args.revisions) if action == "context" else operations.audit(market)
    if action == "upstream":
        from .upstream.store import snapshot
        if not registered(market).upstream:
            raise UsageError("upstream_unavailable")
        return snapshot(local_connection(), details=args.details)
    portfolio, day = TypeAdapter(Portfolio).validate_python(args.portfolio), args.date
    if action == "position-register":
        request = positions.Position.model_validate_json(args.file.read_bytes())
        if (request.market, request.portfolio, request.day) != (market, portfolio, day):
            raise UsageError("position_scope_mismatch")
        return positions.save(local_connection(), **request.model_dump())
    if action in ("roster-preview", "roster-confirm"):
        expected = None
        if action == "roster-confirm":
            preview = _preview_file(args.preview_file, "roster-preview")
            if (not isinstance(preview, dict) or preview.get("status") != "preview"
                    or not re.fullmatch("[a-f0-9]{64}", str(preview.get("token")))):
                raise UsageError("invalid_roster_preview")
            expected = preview["token"]
        if args.file.stat().st_size > 5_000_000:
            raise UsageError("roster_too_large")
        packet = args.file.read_bytes().decode("utf-8")
        return management.import_packet(local_connection(), market, portfolio, day, packet, expected=expected)
    if action == "positions":
        return positions.plan(local_connection(), market, portfolio, day, include_schedule=True)
    with read_snapshot(local_connection(), market) as conn:
        if action == "rosters":
            return management.overview(conn, market, portfolio, day, args.target or day, now)
        query = quality.assess if action == "quality" else quality.portfolio_actuals
        return query(conn, market, portfolio, day, args.revision, now, days=args.days or 1)


def _run_operation(args, now):
    import psycopg
    from .markets import SettlementRevisionNotFound
    from .portfolio.management import PreviewChanged
    from .runtime import ROOT, check_write_paths
    from .trading.positions import Changed

    if args.group in ("quality", "actuals") and (
            args.revision > 2147483647 or (args.days or 1) > (31 if args.group == "quality" else 366)):
        raise UsageError("invalid_range")
    writing = args.group in ("position-register", "roster-confirm", "period-adjust")
    if writing:
        try:
            check_write_paths(ROOT)
        except RuntimeError:
            return 2, dict(status="blocked", errors=["write_disabled"])
    try:
        return 0, _operation(args, now)
    except UsageError:
        raise
    except PreviewChanged:
        error = "roster_preview_changed"
    except Changed:
        error = "position_conflict"
    except SettlementRevisionNotFound:
        error = "revision_not_found"
    except (ValueError, LookupError):
        error = "invalid_operation_input"
    except OSError:
        error = "local_inputs_unavailable"
    except psycopg.errors.UndefinedTable:
        error = "database_not_initialized"
    except psycopg.OperationalError:
        if writing:
            # A lost connection during commit does not prove the write rolled back.
            return 1, dict(status="failed", errors=["write_outcome_unknown"])
        error = "database_unavailable"
    except Exception:
        return 1, dict(status="failed", errors=["operation_failed"])
    return 2, dict(status="blocked", errors=[error])


def _board_command(args):
    from .forecast import board_reports, report_notes

    if args.copy_action == "replay":
        from .forecast import hainan_replay
        try:
            sheet = hainan_replay.replay(args.date, args.portfolio)
        except hainan_replay.ReplayMismatch as exc:
            return dict(status="blocked", errors=[str(exc)])
        except ModuleNotFoundError:
            return dict(status="blocked", errors=["replay_model_unavailable"])
        return dict(status="ok", basis="historical_replay", declaration_verified=False, sheet=sheet)
    if args.copy_action in ("preview", "render"):
        from . import daily_png
        try:
            return daily_png.board_review(args.date, args.portfolio, args.expected, preview=args.copy_action == "preview")
        except report_notes.NoteChanged:
            return dict(status="blocked", errors=["refresh_board_sheet"])
    if args.copy_action == "status":
        sheet = board_reports.read(args.market, args.kind, args.date, args.portfolio)
    else:
        data = json.load(sys.stdin)
        if not isinstance(data, dict) or data.keys() != {"expected", "text"}:
            raise ValueError("请从当前日报提供 expected 和 text")
        command = board_reports.Edit(market=args.market, kind=args.kind, day=args.date, portfolio=args.portfolio,
                                     confirm=args.copy_action == "confirm", **data)
        try:
            sheet = board_reports.edit(command)
        except report_notes.NoteChanged:
            return dict(status="blocked", errors=["refresh_board_sheet"])
    return dict(status="ok", basis="board", sheet=sheet)


def _delivery_command(args):
    try:
        if args.group == "adoption":
            from . import adoption, daily
            dsn = daily.hainan_connection()
            if args.action == "preview":
                result = adoption.preview(dsn)
            else:
                result = adoption.confirm(dsn, _preview_file(args.preview_file, "adoption"))
        elif args.market:
            result = _board_command(args)
        else:
            from . import daily_png
            data = json.load(sys.stdin) if args.copy_action in ("draft", "confirm") else None
            result = dict(status="ok", basis="archive", **daily_png.run(args.copy_action, args.archive, data))
    except (ValueError, LookupError, TypeError, FileNotFoundError):
        result = dict(status="blocked", errors=["check_archive_or_input"])
    except Exception:
        result = dict(status="failed", errors=["local_operation_failed"])
    code = {"failed": 1, "blocked": 2, "incomplete": 2, "cancelled": 2}.get(result["status"], 0)
    return code, dict(schema_version=1, command=args.group, **result)


def execute(argv=None, *, now=None):
    try:
        args = parser().parse_args(argv)
        if READ_ONLY.get() and _command(args) not in READS:
            return read_only_blocked()
        from .markets.registry import ENABLED_MARKETS
        market = getattr(args, "market", None)
        if args.group == "adoption" or (args.group == "report" and args.archive):
            market = "hainan"
        if market and market not in ENABLED_MARKETS:
            return 2, dict(schema_version=1, command=args.group, market=market, status="blocked",
                           days=[], errors=["market_disabled"])
        now = now or datetime.now(ZoneInfo("Asia/Shanghai"))
        if args.group == "adoption":
            if (args.action == "confirm") != bool(args.preview_file):
                raise UsageError("invalid_preview_arguments")
            return _delivery_command(args)
        if args.group == "report":
            by_id = any((args.candidate_id, args.adoption_id, args.algorithm_id))
            board = (args.market, args.kind, args.date, args.portfolio)
            single = any(value is not None for value in board)
            image = single and args.copy_action in ("preview", "render")
            if (image and not re.fullmatch("[0-9a-f]{64}", args.expected or "")) or (not image and args.expected is not None):
                raise UsageError("invalid_board_expected")
            if (image or args.copy_action == "replay") and (args.market, args.kind) != ("hainan", "review"):
                raise UsageError("invalid_board_arguments")
            if single:
                if not all(board) or by_id or args.archive or not args.copy_action:
                    raise UsageError("invalid_board_arguments")
                return _delivery_command(args)
            if bool(args.copy_action) != bool(args.archive) or by_id == bool(args.copy_action):
                raise UsageError("invalid_report_arguments")
            if args.copy_action:
                return _delivery_command(args)
        if getattr(args, "operation", False):
            return _run_operation(args, now)
        if args.group == "daily":
            _validate(args, now)
        else:
            _validate_read(args, now)
    except (UsageError, OverflowError) as exc:
        error = str(exc) if isinstance(exc, UsageError) else "invalid_period"
        return 64, dict(schema_version=1, command=None, market=None, portfolio=None, checked_at=None, pilot_db=None,
                        status="invalid_arguments", days=[], errors=[error])
    if args.group == "daily":
        report = _snapshot(args) if args.action == "snapshot" else _daily(args, now)
    else:
        report = _read(args, now)
    if args.action == "snapshot":
        return (0 if report["status"] == "created" else 1), report
    return receipt.EXIT[report["status"]], report


def main(argv=None, *, now=None):
    code, report = execute(argv, now=now)
    try:
        print(json.dumps(report, ensure_ascii=False, default=str, allow_nan=False))
    except (TypeError, ValueError):
        print(json.dumps(dict(status="blocked", errors=["invalid_operation_input"])))
        return 2
    return code


if __name__ == "__main__":
    raise SystemExit(main())
