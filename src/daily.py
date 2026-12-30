"""Build and independently re-read a private Hainan daily package."""

import argparse
from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import tuple_row

from . import daily_actuals, daily_archive, daily_forecasts, daily_readiness, daily_receipt, daily_tables, daily_verify, primary
from .amounts import display_mwh
from .daily_archive import PRODUCTS, DeliveryError
from .daily_verify import recheck
from .forecast import periods, schedule
from .local_db import read_snapshot
from .markets import LOCAL
from .markets.hainan import store
from .markets.hainan.profile_roster import PORTFOLIO as HAINAN_PORTFOLIO
from .modeling.similar_decision import NoReference
from .portfolio import rosters
from .runtime import ROOT, check_write_paths, exclusive_lock, runtime
from .versions import backend_version


_BUSINESS = "gridline_business"

# These two skips are persisted verbatim in existing manifests, followed by their affected dates.
_PERIOD_PREFLIGHT = "预检发现多日资料不足，未保存整段试算。请核对"
_PERIOD_ROSTER = "交割日名单不可用，未保存整包或填零，缺少 "
_WHOLE_PERIOD = "整个区间"


class BeforeCutoff(DeliveryError):
    """The requested day-ahead slot has not yet been reached."""


def _write(path, data):
    if path.suffix == ".csv":
        path.write_bytes(data.lstrip("\ufeff").encode("utf-8-sig"))
    else:
        path.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf-8")


def _plan(dsn, args):
    if not (args.generate_period or args.check) and not (args.period_id and args.period_id.strip()):
        raise DeliveryError("只读模式须明确指定多日版本")
    if any(value is not None and not value.strip() for value in (args.review_adoption, args.review_candidate)):
        raise DeliveryError("复盘版本号不可为空")
    settings = schedule.load_settings()
    if args.portfolio not in settings["portfolios"].get("hainan", ()):
        raise DeliveryError("请指定定时预测中启用的海南业务盘")
    day = args.delivery_date
    latest_cutoff = getattr(args, "latest_cutoff", None)
    cutoff = latest_cutoff or schedule.delivery_cutoff(day, settings)
    if cutoff > datetime.now(LOCAL):
        raise BeforeCutoff(f"尚未到日前资料截止时间 {cutoff:%Y-%m-%d %H:%M}（北京时间）")
    end = args.period_end or day + timedelta(days=6)
    if not 1 <= (end - day).days <= 365:
        raise DeliveryError("多日须为从日前交割日起连续 2 至 366 天")
    if latest_cutoff and not daily_receipt.valid_rolling_period(day, end):
        raise DeliveryError("滚动试算须为次日起连续 2 至 7 天")
    with read_snapshot(dsn, "hn_settlement") as conn:
        candidate_id = schedule.saved_candidate(conn, args.portfolio, day, cutoff, latest=latest_cutoff is not None)
        source, _, _ = store.monitor_source(conn, args.revision, include_received_dates=True)
    review_day = args.review_date or max((d for d in source["received_dates"] if d < day), default=None)
    if not review_day or review_day >= day:
        raise DeliveryError("请核实复盘交割日和结算到件日期")
    return daily_readiness.archive_target(args.portfolio, day, end, settings, candidate_id, review_day, source["revision"],
                   period_id=args.period_id, review_candidate=args.review_candidate, review_adoption=args.review_adoption,
                   latest_cutoff=latest_cutoff)


def check_preflight(target, preflight):
    """Keep the original business inputs through retries and the last read before generation."""
    pinned = ("market", "portfolio", "delivery_date", "period_end", "cutoff", "candidate_id",
              "review_date", "settlement_revision", "review_candidate_id", "review_adoption_id",
              "review_algorithm_id")
    if (any(target.get(k) != preflight[k] for k in pinned)
            or "forecast_revision" in target and target["forecast_revision"] != preflight["forecast_revision"]
            or datetime.fromisoformat(target["review_cutoff"]) != datetime.fromisoformat(preflight["review_cutoff"])):
        raise DeliveryError("预检后来源发生变化，请重新核对")


def generation_request(day, pilot_db):
    """Only automatic review selection is supported by the daily runners."""
    return SimpleNamespace(
        pilot_db=pilot_db, portfolio=day["portfolio"], delivery_date=date.fromisoformat(day["delivery_date"]),
        period_end=date.fromisoformat(day["period_end"]), generate_period=True, period_id=None,
        latest_cutoff=datetime.fromisoformat(day["cutoff"]) if day.get("forecast_basis") == "latest_candidate" else None,
        revision=day["settlement_revision"], review_date=date.fromisoformat(day["review_date"]),
        review_candidate=None, review_adoption=None)


def can_fill_period(day, output):
    """Only period_id can change within a rechecked scope. Retry only if the model was skipped."""
    if not day["archive"] or day["period_id"] or day["as_of"] != day["cutoff"]:
        return False
    multi = next(p for p in day["products"] if p["product"] == "multi_day")
    if (multi["readiness"] != "ready" or multi["verification"] != "incomplete"
            or "archive_product_missing" not in multi["reasons"]):
        return False
    manifest = daily_archive.read(output / day["archive"], "manifest.json")
    reason = manifest["issues"].get("multi_day.json")
    if not isinstance(reason, str):
        return False
    if reason == _PERIOD_PREFLIGHT + _WHOLE_PERIOD:
        return True
    for prefix in (_PERIOD_PREFLIGHT, _PERIOD_ROSTER):
        if reason.startswith(prefix):
            try:
                return all(day["delivery_date"] <= d <= day["period_end"] and date.fromisoformat(d).isoformat() == d
                           for d in reason[len(prefix):].split("、"))
            except ValueError:
                return False
    return False


def hainan_output():
    return ROOT / ".local/daily"


def hainan_connection():
    """The scheduled writer and the status reader must use the same local business database."""
    check_write_paths(ROOT)
    if not primary.local_business():
        raise DeliveryError("海南日清需要本机业务库")
    dsn = daily_readiness.connection(None)
    check_local_endpoint(dsn, _BUSINESS)
    return dsn


def inspect_hainan(start, *, latest_cutoff=None, period_end=None):
    """Read all six products for the requested retail window."""
    end = period_end or start + timedelta(days=6)
    if latest_cutoff is None and end != start + timedelta(days=6):
        raise DeliveryError("定时日清须使用完整七日窗口")
    day = daily_readiness.inspect_day("status", market="hainan", portfolio=HAINAN_PORTFOLIO, delivery_date=start,
                                      period_end=end, now=datetime.now(LOCAL), latest_cutoff=latest_cutoff)
    daily_receipt.validate(day, "status", "hainan", HAINAN_PORTFOLIO, start, end, latest_cutoff=latest_cutoff)
    return day


def _checked_hainan(start, *, latest_cutoff=None, period_end=None):
    day = inspect_hainan(start, latest_cutoff=latest_cutoff, period_end=period_end)
    if day["status"] == "failed" or day["verification"] == "failed":
        raise DeliveryError("海南日清归档未通过独立核验")
    if {"candidate_inputs_mismatch", "candidate_invalid", "candidate_index_unavailable",
            "review_version_unavailable", "archive_after_check"}.intersection(day["issues"]):
        raise DeliveryError("冻结来源存在冲突")
    return day


def recheck_hainan(start: date) -> dict:
    """Recheck local evidence after a failed receive. Never enter the generation path."""
    hainan_connection()
    with exclusive_lock(hainan_output().parent / "hainan-daily.lock"):
        return _checked_hainan(start)


def _check_latest_window(start, cutoff):
    now = datetime.now(LOCAL)
    if (cutoff.utcoffset() is None or cutoff > now or cutoff.astimezone(LOCAL).date() != now.date()
            or start != now.date() + timedelta(days=1)):
        raise DeliveryError("滚动版须使用本次同步后的次日窗口")


def _latest_candidate(dsn, start, cutoff, day):
    """Use a distinct generation receipt. Never impersonate the scheduled writer."""
    ahead = next(p for p in day["products"] if p["product"] == "day_ahead")
    if set(ahead["reasons"]) != {"candidate_missing", "archive_missing"}:
        return day
    _check_latest_window(start, cutoff)
    request = schedule.candidate_request("hainan", HAINAN_PORTFOLIO, start, cutoff, latest=True)
    saved = schedule.candidates.generate(dsn, **request, expected_settlement_revision=day["forecast_revision"])
    checked = _checked_hainan(start, latest_cutoff=cutoff, period_end=date.fromisoformat(day["period_end"]))
    if checked["candidate_id"] != saved["candidate_id"]:
        raise DeliveryError("滚动版候选与本机生成记录不一致")
    return checked


def collect_hainan(dsn, start: date, *, scheduled: tuple[datetime, str] | None = None,
                   latest_cutoff=None, period_end=None) -> dict:
    """Generate or reuse the local retail bundle. Only the caller handles messaging and decisions."""
    if type(start) is not date:
        raise DeliveryError("海南日清需要交割日日期")
    try:
        if dsn != hainan_connection():
            raise DeliveryError("海南日清读写须使用同一本机业务库")
        output = hainan_output()
        daily_archive.check_directory(output)
        # Serialize inspection through readback. A waiter must see any publication by the previous owner.
        with exclusive_lock(output.parent / "hainan-daily.lock"):
            if latest_cutoff is not None:
                if scheduled is not None:
                    raise DeliveryError("滚动版不可使用定时回执")
                _check_latest_window(start, latest_cutoff)
            day = _checked_hainan(start, latest_cutoff=latest_cutoff, period_end=period_end)
            if latest_cutoff is not None and not day["candidate_id"]:
                day = _latest_candidate(dsn, start, latest_cutoff, day)
                if not day["candidate_id"]:
                    return day
            if scheduled is not None:
                cutoff, candidate_id = scheduled
                if (not candidate_id or day["candidate_id"] != candidate_id or not day["cutoff"]
                        or datetime.fromisoformat(day["cutoff"]) != cutoff):
                    raise DeliveryError("定时回执与本机冻结候选不一致")
            if day["archive"]:
                if not can_fill_period(day, output):
                    return day
            elif "archive_missing" not in day["issues"]:
                return day
            if not all(day[k] for k in ("review_date", "review_cutoff", "settlement_revision", "coverage", "cutoff")):
                return day
            folder, generated = run(dsn, generation_request(day, None), output, preflight=day)
            if not folder or generated["status"] == "failed":
                raise DeliveryError("成品未通过独立核验")
            checked = _checked_hainan(start, latest_cutoff=latest_cutoff, period_end=period_end)
            if checked["archive"] != folder.name or checked["verification"] != generated["status"]:
                raise DeliveryError("归档回读与生成结果不一致")
            check_preflight(checked, day)
            return checked
    except DeliveryError:
        raise
    except Exception as exc:
        # Scheduled runs log exception text. Database diagnostics can contain customer rows.
        raise DeliveryError(f"海南日清归档失败（{type(exc).__name__}）") from None


def _generate(dsn, read_dsn, target, directory, *, preflight=None):
    """Keep unrelated products when a business input is missing. Unexpected errors abort staging."""
    scope = dict(market="hainan", portfolio=target["portfolio"])
    stamp = datetime.fromisoformat(target["cutoff"])
    day = date.fromisoformat(target["delivery_date"])
    review_day = date.fromisoformat(target["review_date"])
    revision = target["settlement_revision"]
    issues = {}
    roster_version, review_issue = daily_readiness.review_source(read_dsn, target)
    if preflight is not None:
        check_preflight(target, preflight)
        multi = next(p for p in preflight["products"] if p["product"] == "multi_day")
        if multi["readiness"] != "ready":
            dates = "、".join(multi["blocking_dates"]) or _WHOLE_PERIOD
            issues["multi_day.json"] = _PERIOD_PREFLIGHT + dates
    arrival, anomalies = daily_actuals.build_actuals(
        read_dsn, **scope, delivery_date=review_day, cutoff=datetime.fromisoformat(target["review_cutoff"]),
        roster_version=roster_version, settlement_revision=revision)
    _write(directory / "arrival.json", arrival)
    _write(directory / "anomalies.json", anomalies)
    if target["candidate_id"]:
        frozen = daily_forecasts.day_ahead(read_dsn, **scope, delivery_date=day, cutoff=stamp,
                                          candidate_id=target["candidate_id"])
        _write(directory / "day_ahead.json", frozen)
        _, text = daily_forecasts.forecast_report(read_dsn, frozen)
        _write(directory / "forecast.csv", text)
    else:
        for name in ("day_ahead.json", "forecast.csv"):
            issues[name] = "未找到该盘、交割日和资料截止对应的定时候选"

    window = dict(**scope, start_date=day, end_date=date.fromisoformat(target["period_end"]), cutoff=stamp)
    if target["period_id"] is None and "multi_day.json" not in issues:
        unavailable = _missing_rosters(read_dsn, **window)
        if unavailable:
            issues["multi_day.json"] = _PERIOD_ROSTER + "、".join(unavailable)
        else:
            if target.get("forecast_basis") == "latest_candidate":
                _check_latest_window(day, stamp)
            try:
                period = periods.generate(dsn, **window, horizon="multi_day", scope="roster")
            except ValueError as exc:
                # _build_daily wraps domain failures with the affected day. Only a known
                # lack of reference days is an expected gap. Never hide storage errors.
                if not isinstance(exc.__cause__, NoReference):
                    raise
                issues["multi_day.json"] = str(exc)
            else:
                target["period_id"] = period["period_id"]
    if target["period_id"]:
        multi = daily_forecasts.multi_day(read_dsn, **window, period_id=target["period_id"])
        _write(directory / "multi_day.json", multi)

    review = None
    if review_issue:
        issues["review.csv"] = review_issue
    else:
        review, text = frozen_review(read_dsn, target, arrival)
        _write(directory / "review.csv", text)
    return issues, review


def frozen_review(read_dsn, target, arrival):
    """CSV generation and confirmed PNGs must resolve the exact same review scope."""
    params = dict(market=target["market"], portfolio=target["portfolio"],
                  delivery_date=date.fromisoformat(target["review_date"]), revision=target["settlement_revision"])
    if target.get("review_algorithm_id"):
        return daily_forecasts.algorithm_review(
            read_dsn, **params, algorithm_id=target["review_algorithm_id"], arrival=arrival)
    return daily_forecasts.review_report(read_dsn, **params, candidate_id=target["review_candidate_id"],
                                         adoption_id=target["review_adoption_id"])


def _missing_rosters(dsn, *, market, portfolio, start_date, end_date, cutoff):
    """Check all effective boundaries before publishing any part of the requested interval."""
    with read_snapshot(dsn, "hn_settlement") as conn:
        days = rosters.roster_days(conn, market, portfolio, start_date, end_date, cutoff)
        return [str(day) for day, roster in days if not roster or not roster["members"] or roster["conflicts"]]


def _verify(dsn, directory, target, issues, *, source_root=None):
    return daily_verify.verify(dsn, directory, source_root=source_root, **target, unavailable=list(issues))


def check(dsn, args, output):
    """Derive the expected slot before looking at output. No directory or record is created."""
    daily_archive.check_directory(output)
    try:
        target = _plan(dsn, args)
    except BeforeCutoff as exc:
        return None, dict(status="pending", errors=[], reason=str(exc), delivery="unverified")
    daily_readiness.review_source(dsn, target)
    folder = daily_archive.latest(output, target, args.pilot_db)
    if folder is None:
        return None, dict(status="incomplete", errors=[], delivery="unverified", unavailable=sorted(PRODUCTS),
                          reason="该盘、交割区间、截止和复盘版本没有匹配的本机归档")
    return folder, recheck(dsn, folder, args.pilot_db)


def _mwh(value, *, signed=False):
    if value is None:
        return "未齐"
    rounded = Decimal(display_mwh(value))
    return f"{rounded:+,.3f}" if signed and rounded else f"{rounded:,.3f}"


def _monitoring(arrival, anomalies):
    a = arrival["summary"]
    if a["status"] == "no_data":
        return [
            f"[到站清单](arrival.csv)　结算修订 {arrival['settlement_revision']} 尚无当日整批实绩。"
            f"本盘应到 {a['expected_users']} 户，缺 {a['missing_hours']} 个户小时。电量留空。",
            "[曲线监测](anomalies.csv)　待实绩到件后判断日量与形状变化。",
        ]
    points = arrival["meter_checks"]
    confirmed = sum(s["confirmed_points"] for s in points["sources"])
    unconfirmed = sum(s["unconfirmed_points"] for s in points["sources"])
    unknown = sum(s["unknown_points"] for s in points["sources"])
    flags = Counter(flag for user in anomalies["users"] for flag in user["flags"])
    focus = anomalies["focus"]
    lines = [
        f"[到站清单](arrival.csv)　结算修订 {arrival['settlement_revision']}，"
        f"名单 {a['expected_users']} 户，完整 {a['complete_users']} 户，缺报 {a['missing_users']} 户，"
        f"缺 {a['missing_hours']} 个户小时，实测全零 {a['zero_users']} 户。"
        f"已到小计 {_mwh(a['observed_mwh'])}，全盘{_mwh(a['total_mwh'])}。"
        f"盘内 {points['received_points']} 个计量点，读数异常 {points['flagged_points']} 个。"
        f"原件标记已确认 {confirmed} 个，未确认 {unconfirmed} 个，其他或未知 {unknown} 个。",
        f"[曲线监测](anomalies.csv)　与最近 {anomalies['reference_days']} 个同日型有效样本比较，"
        f"日量较均值偏高超过 10% 的有 {flags['high']} 户，偏低超过 10% 的有 {flags['low']} 户。"
        f"参考不足 {anomalies['summary']['insufficient_reference_users']} 户。标记可重叠，变化仅供排查。",
    ]
    if focus["peak_hour"] is not None:
        lines.append(f"{focus['compared_users']} 户完整可比样本的日量相对参考均值变化 "
                     f"{_mwh(focus['difference_mwh'], signed=True)}。绝对差最大的时段自 "
                     f"{focus['peak_hour']:02d}:00 起，变化 {_mwh(focus['peak_difference_mwh'], signed=True)}。"
                     "监测表分别列出日量、曲线形状和重点时段的主要贡献户。")
    return lines


def _summary(directory, target, issues, review, result, pilot_db):
    arrival = daily_archive.read(directory, "arrival.json")
    anomalies = daily_archive.read(directory, "anomalies.json")
    status = {"gaps": "已核对，资料有缺口", "verified": "已核对", "incomplete": "缺少产品",
              "failed": "核验失败，勿用于业务"}[result["status"]]
    environment = "本机隔离库试跑" if pilot_db else "本机业务数据"
    latest = target.get("forecast_basis") == "latest_candidate"
    if latest:
        environment += f"，滚动试算 {target['period_start']} 至 {target['period_end']}，原定时版单独保留"
    lines = [
        f"# {target['portfolio']} · {target['delivery_date']} 日前交付",
        f"**{status}**　{environment}，本地归档 {len(PRODUCTS) - len(issues)}/6 项，未对外发送。电量单位为 MWh。",
        f"日前与多日资料截止 {datetime.fromisoformat(target['cutoff']).astimezone(LOCAL):%Y-%m-%d %H:%M}（北京时间）。"
        "使用冻结试算口径，未执行正式采用或申报。",
        f"## {target['review_date']} 实绩和复盘",
        *_monitoring(arrival, anomalies),
    ]
    ledger = arrival["ledger"]
    if ledger["status"] == "compared":
        lines.append(f"本日平台逐户台账可比 {ledger['compared_users']} 户，与结算存在差异 {ledger['different_users']} 户。")
    elif ledger["status"] == "no_common_users":
        lines.append(f"本日平台逐户台账已到 {ledger['received_users']} 户，目前没有完整结算可以配对。")
    else:
        lines.append(f"本日平台逐户台账（{daily_tables.LEDGER_LABELS[ledger['status']]}），未进行台账与结算的同户核对。")
    if arrival["trial"]:
        lines.append("结算单位、时段、时区或到件口径尚未全部确认。实绩复盘仅取结算原件，台账不补缺口。")
    if arrival.get("roster_retrospective"):
        lines.append("本次使用事后补录的名单，不能作为预测截止时已知名单的证据。")
    if review and "algorithm_id" in review:
        settled = review["settled"]
        when = datetime.fromisoformat(review["cutoff"]).astimezone(LOCAL)
        purpose = "午间 D+1 研究留样" if review["kind"] == "day_ahead" else "通用前瞻主批"
        lines.append(f"[复盘日报](review.csv)　{purpose}，{review['name']}（{review['method_version']}），"
                     f"{when:%m-%d %H:%M} 截止，未采用。评分来自结算原件修订 {review['settlement_revision']}。"
                     f"按 {settled['users']} 户共同样本，预测 {_mwh(settled['total_forecast_mwh'])}，"
                     f"实绩 {_mwh(settled['total_actual_mwh'])}，预测减实绩 {_mwh(settled['total_error_mwh'], signed=True)}。"
                     + ("此偏差仅代表可比户。" if settled["users"] < arrival["summary"]["expected_users"] else ""))
        attribution = review["daily_attribution"]
        lines.append(f"逐户按全天净偏差统计，高估 {attribution['over_users']} 户，"
                     f"合计 {_mwh(attribution['over_mwh'], signed=True)}。低估 {attribution['under_users']} 户，"
                     f"合计 {_mwh(attribution['under_mwh'], signed=True)}。日报列出每小时及全天的主要贡献户。")
        if settled["total_error_rate_pct"] is not None and settled["wape_pct"] is not None:
            lines.append(f"24 段绝对偏差率均值 {Decimal(settled['total_error_rate_pct']):.2f}%，"
                         f"按实绩电量加权的绝对偏差率（WAPE）{Decimal(settled['wape_pct']):.2f}%。")
    elif review:
        mode = {None: "原始候选", "trial": "试算采用", "official": "正式采用"}[review["mode"]]
        lines.append(f"[复盘日报](review.csv)　{mode}，按冻结业务盘计算。"
                     f"全盘偏差{_mwh(review['summary']['total_error_mwh'], signed=True)}。")
    lines.append("## 预测数据")
    if "day_ahead.json" not in issues:
        ahead = daily_archive.read(directory, "day_ahead.json")
        label = "滚动候选试算" if latest else "定时候选试算"
        lines.append(f"[日前数据](day_ahead.csv) · [预测日报](forecast.csv)　"
                     f"{label}。覆盖 {ahead['coverage']['covered']}/{ahead['coverage']['members']} 户，"
                     f"全盘 {_mwh(ahead['total_mwh'])}。")
        plan = ahead.get("similar_days")
        if plan:
            lines.append(f"模型负荷历史截至 {plan['load_through']}。连续三天全零 {plan['zeroed']} 户，"
                         f"交付月无实绩按模型规则置零 {len(plan['month_absent'])} 户。后者不代表实测为零。")
            if plan.get("january_reference"):
                lines.append(ahead["calendar_basis"])
        ledger = (ahead.get("reference_source") or {}).get("origin", {}).get("user_hourly_batches", {})
        if ledger:
            lines.append("预测输入使用平台逐户台账，涉及 " + "、".join(sorted(ledger)) + "。这些批次不代表结算已到。")
    if "multi_day.json" not in issues:
        multi = daily_archive.read(directory, "multi_day.json")
        lines.append(f"[多日数据](multi_day.csv)　逐日使用对应交割日名单，"
                     f"{len(multi['days'])} 天全盘合计 {_mwh(multi['summary']['total_mwh'])}。")
        bases = {}
        for d in multi["days"]:
            if d.get("january_reference"):
                bases.setdefault(d["calendar_basis"], []).append(d["date"][5:])
        lines.extend("、".join(dates) + "　" + basis for basis, dates in bases.items())
        lines.append("| 交割日 | 覆盖户数 | 已覆盖小计 | 全盘 |\n|---|---:|---:|---:|\n" +
                     "\n".join(f"| {d['date']} | {d['covered']}/{d['members']} | {_mwh(d['observed_mwh'])} "
                               f"| {_mwh(d['total_mwh'])} |" for d in multi["days"]))
    lines.extend(f"**{PRODUCTS[k]}待处理**　{reason}" for k, reason in issues.items())
    lines.extend(result["errors"])
    lines.append("[核验明细](verification.json) · [版本和文件摘要](manifest.json)")
    (directory / "交付摘要.md").write_text("\n\n".join(lines) + "\n", encoding="utf-8")


def run(dsn, args, output, *, preflight=None):
    if not args.generate_period and not args.period_id:
        raise DeliveryError("生成交付包须明确多日预测来源")
    daily_archive.check_directory(output)
    read_dsn = make_conninfo(dsn, options="-c default_transaction_read_only=on")
    target = _plan(read_dsn, args)
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    with TemporaryDirectory(dir=output) as work:
        staging = Path(work) / "bundle"
        staging.mkdir(mode=0o700)
        options = {"preflight": preflight} if preflight is not None else {}
        issues, review = _generate(dsn, read_dsn, target, staging, **options)
        counts = daily_tables.tables(staging)
        result = _verify(read_dsn, staging, target, issues)
        if result["status"] == "failed":
            return None, result
        _write(staging / "verification.json", result)
        _summary(staging, target, issues, review, result, args.pilot_db)
        manifest = {"target": target, "pilot_db": args.pilot_db, "backend": backend_version(), "status": result["status"],
                    "delivery": "unverified", "issues": issues, "csv_rows": counts,
                    "files": daily_archive.hashes(staging)}
        destination = daily_archive.publish(output, staging, manifest, preserve_products=preflight is not None)
    return destination, result


def parser():
    cli = argparse.ArgumentParser(allow_abbrev=False, description="海南单盘六项日常交付与独立回读，不自动采用、申报或发件")
    cli.add_argument("--pilot-db", help="仅连接本机已有的 gridline_daily_pilot_YYYYMMDD_HHMM 隔离库")
    cli.add_argument("--portfolio", help="默认海南零售")
    cli.add_argument("--delivery-date", type=date.fromisoformat, help="默认北京时间次日")
    cli.add_argument("--period-end", type=date.fromisoformat, help="多日最后交割日，默认连续七天")
    action = cli.add_mutually_exclusive_group(required=True)
    action.add_argument("--period-id", help="只读已有多日试算版本")
    action.add_argument("--generate-period", action="store_true", help="显式保存该区间的多日试算版本")
    action.add_argument("--verify", type=Path, help="只读复验已归档目录")
    action.add_argument("--check", action="store_true", help="只读检查当期应交的六项及其本机归档，不触发生成")
    cli.add_argument("--review-date", type=date.fromisoformat, help="默认使用最新已到结算日对应的日前前瞻留样")
    cli.add_argument("--revision", type=int, help="结算修订号，默认最新")
    review = cli.add_mutually_exclusive_group()
    review.add_argument("--review-adoption", help="仅复盘该确认快照，试算仍按试算展示")
    review.add_argument("--review-candidate", help="仅复盘该原始候选")
    return cli


def check_local_endpoint(dsn, database):
    """Check the checkout's own port before libpq can apply any connection redirection."""
    params = conninfo_to_dict(dsn)
    if (runtime.mirror or params.get("host") != "127.0.0.1" or params.get("port") != str(runtime.db_port)
            or params.get("dbname") != database or any(params.get(key) or os.getenv("PG" + key.upper())
                                                       for key in ("service", "hostaddr"))):
        raise DeliveryError("日清须使用本项目的本机数据库端口和指定库名")


def check_local_database(conn, database):
    with conn.cursor(row_factory=tuple_row) as cursor:
        identity = cursor.execute("SELECT pg_catalog.current_database(), pg_catalog.pg_is_in_recovery()").fetchone()
    if identity != (database, False):
        raise DeliveryError("隔离演练实际连接库名不符或为只读副本")


def _execute(argv):
    cli = parser()
    args = cli.parse_args(argv)
    from .markets.registry import require_enabled
    require_enabled("hainan")
    if args.verify and any(v is not None for k, v in vars(args).items()
                           if k not in ("verify", "pilot_db", "generate_period", "check")):
        cli.error("复验以原始归档为准，只可另指定 --pilot-db")
    check_write_paths(ROOT)
    dsn = daily_readiness.connection(args.pilot_db)
    read_dsn = make_conninfo(dsn, options="-c default_transaction_read_only=on")
    if args.verify:
        path = args.verify
        # An explicit replay pins the original cutoff and ID, just like restoring a backup.
        # Generation and --check still require the current primary for the requested window.
        result = recheck(read_dsn, path, args.pilot_db, source_root=ROOT)
    else:
        if args.portfolio is None:
            args.portfolio = HAINAN_PORTFOLIO
        args.delivery_date = args.delivery_date or datetime.now(LOCAL).date() + timedelta(days=1)
        output = ROOT / ".local/daily-pilot/deliveries" if args.pilot_db else hainan_output()
        path, result = check(read_dsn, args, output) if args.check else run(dsn, args, output)
    receipt = dict(directory=str(path) if path else None, status=result["status"], errors=result["errors"],
                   unavailable=result.get("unavailable", []), delivery=result["delivery"])
    if args.check:
        receipt.update(portfolio=args.portfolio, delivery_date=str(args.delivery_date),
                       expected=list(PRODUCTS.values()), checked=[PRODUCTS[k] for k in result.get("checks", {})])
    if result.get("reason"):
        receipt["reason"] = result["reason"]
    print(json.dumps(receipt, ensure_ascii=False))
    return {"verified": 0, "gaps": 2, "pending": 2}.get(result["status"], 1)


def main(argv=None):
    # PostgreSQL diagnostics and upstream parse errors can include customer rows.
    try:
        return _execute(argv)
    except DeliveryError as exc:
        reason = str(exc)
    except psycopg.Error:
        reason = "数据库操作失败，请检查本机库、权限和版本"
    except OSError:
        reason = "读写失败，请核对配置、结算原件、留样及归档目录"
    except (ArithmeticError, KeyError, IndexError, ValueError, RuntimeError, TypeError):
        reason = "来源或归档不符合交付条件，请核对业务盘、时间、名单及冻结版本"
    print(json.dumps(dict(directory=None, status="failed", errors=[reason], delivery="unverified"), ensure_ascii=False))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
