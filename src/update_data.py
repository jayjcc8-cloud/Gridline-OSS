"""Refresh retained settlement exports and recent hourly weather in the workbench."""

import argparse
import json
import logging
import os
import subprocess
import sys
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from . import cloud_sync, daily_receipt, primary
from .hainan_readiness import SyncRequired, require_synced
from .local_db import ROOT, local_connection
from .runtime import check_write_paths, data_sync_lock, exclusive_lock, research_packages, runtime
from .markets.registry import ENABLED_MARKETS, MARKETS, sync_market
from .markets import LOCAL, weather_publish
from .portfolio import hainan_contracts
from .upstream import sync as upstream_sync
from .forecast import schedule as forecast_schedule

logger = logging.getLogger(__name__)


def sync_settlements(market, *, workbook=None):
    root = ROOT / "private-data" / market
    return sync_market(market, root, local_connection(), workbook=workbook)


def receive_guangdong_file(run, workbook):
    """Accept one supplied original under the normal data lock. Never run the upstream sync."""
    if workbook is None or (primary.CONFIG and not primary.local_business()):
        raise ValueError("广东单份补件需要明确指定原件并使用本机业务库")
    with data_sync_lock(ROOT):
        return run.step("settlements", lambda: sync_settlements("guangdong", workbook=workbook),
                        market="guangdong")


def sync_upstream():
    if primary.CONFIG:
        try:
            primary.run("systemctl", "start", "gridline-collector@refresh.service")
        finally:
            if primary.local_business():
                cloud_sync.pull()
        if primary.local_business():
            roster = (cloud_sync.status() or {}).get("hainan_roster", {})
            warning = roster.get("warning")
            return "云端已采集，本机已接收" + (f"。{warning}" if warning else "")
        return "服务器已完成上游同步"
    with exclusive_lock(ROOT / ".local/upstream-sync.lock"):
        results = upstream_sync.sync_all(
            local_connection(), auth_path=ROOT / ".local/ses-auth.json"
        )
        roster = hainan_contracts.after_download(local_connection(), results)
    failed = [
        f"{item.get('name') or item['dataset']}：{item.get('message') or '失败'}"
        for item in results
        if item["status"] == "failed"
    ]
    if failed:
        raise RuntimeError("上游同步失败：" + "；".join(failed))
    summary = [f"{item['dataset']}={item['status']}" for item in results]
    if roster:
        summary.append(roster.get("warning") or f"海南预测名单={roster['status']}")
    return "、".join(summary)


class UpdateRun:
    """Keep stage outcomes across launchd log rotations, including interrupted runs."""

    def __init__(self, root, *, manual_forecast=False):
        self.id = uuid4().hex
        self.path = root / ".local/update-runs" / f"{datetime.now(LOCAL):%Y-%m-%d}.jsonl"
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.failures = []
        self.failed_settlements = set()
        self.failed_inputs = set()
        self.hainan_proof = None
        self.input_issue = None
        self.record("run", "started", **({"trigger": "forecast-cli"} if manual_forecast else {}))

    def record(self, stage, status, **details):
        event = dict(run_id=self.id, time=datetime.now(UTC).isoformat(), stage=stage, status=status, **details)
        with self.path.open("a", encoding="utf-8") as log:
            log.write(json.dumps(event, ensure_ascii=False) + "\n")

    def step(self, stage, task, *, market=None):
        self.record(stage, "started", market=market)
        try:
            value = task()
        except Exception as exc:
            self.failures.append(stage)
            if stage == "settlements":
                self.failed_settlements.add(market)
            if stage in ("settlements", "observations", "forecasts", "hainan-readiness"):
                self.failed_inputs.add(market)
            elif stage == "cloud-sync":
                self.failed_inputs.update(m for m, spec in MARKETS.items() if spec.weather or spec.upstream)
            elif stage == "upstream":
                self.failed_inputs.update(m for m, spec in MARKETS.items() if spec.upstream)
            if isinstance(exc, SyncRequired):
                self.input_issue = str(exc)
            if stage in ("cloud-sync", "hainan-readiness"):
                logger.error("%s %s failed (%s)", market or "", stage, type(exc).__name__)
                self.record(stage, "failed", market=market, error_type=type(exc).__name__,
                            **({"error": str(exc)} if isinstance(exc, SyncRequired) else {}))
            else:
                logger.exception("%s %s", market or "", stage)
                self.record(stage, "failed", market=market, error=str(exc)[:500])
        else:
            self.record(stage, "completed", market=market, result=str(value) if value is not None else None)
            print(market or "", stage, value or "完成", flush=True)
            return value

    def finish(self):
        self.record("run", "partial" if self.failures else "completed", failures=self.failures)


def _refresh(market, product):
    if product == "settlements":
        return sync_settlements(market)
    return weather_publish.refresh(ROOT, market, product, relay=local_connection() if primary.CONFIG else None)


def _command(module, *args):
    paths = [research_packages(ROOT)]
    if module == "hainan_forward":
        if "hainan" not in ENABLED_MARKETS:
            raise ValueError("当前工作台未启用海南市场")
    else:
        paths.insert(0, ROOT / ".local/load-ml-sequence/deps")
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, paths)), VECLIB_MAXIMUM_THREADS="1",
               OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", PYTHONUTF8="1")
    command = [sys.executable, "-B", "-u", "-m", f"src.modeling.{module}", *args]
    # A CLI receipt owns stdout, including the file descriptors inherited by children.
    streams = dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) if sys.stdout is None else {}
    subprocess.run(command, cwd=ROOT, env=env, check=True, **streams)


def _sync_inputs(run, markets, *, only=None, full=True, for_forecast=False, through=None):
    """Publish weather from the just-received snapshot before the candidate writer runs."""
    with data_sync_lock(ROOT):
        if for_forecast and primary.local_business():
            # Receive the collector's committed batches. Do not trigger a second remote collection.
            run.step("cloud-sync", cloud_sync.pull)
        for product in ("settlements", "observations", "forecasts"):
            category = "settlements" if product == "settlements" else "weather"
            if only and only != category:
                continue
            for code in markets:
                spec = MARKETS[code]
                if not (spec.settlement_dir if category == "settlements" else spec.weather):
                    continue
                run.step(product, lambda: _refresh(code, product), market=code)
        if full and any(MARKETS[code].upstream for code in markets):
            if primary.CONFIG:
                run.record("upstream", "skipped", reason="由服务器独立采集")
            elif (ROOT / ".local/ses-auth.json").is_file():
                run.step("upstream", sync_upstream)
            else:
                run.record("upstream", "skipped", reason="未配置 .local/ses-auth.json")
        if (for_forecast and primary.local_business() and primary.CONFIG and "hainan" in markets
                and "hainan" not in run.failed_inputs):
            run.hainan_proof = run.step("hainan-readiness", lambda: require_synced(
                local_connection(), through=through), market="hainan")


def _scheduled_forecasts(run, settings):
    if run.failed_inputs.issuperset(settings["portfolios"]):
        run.record("scheduled-forecast", "skipped", reason="预测输入同步未完成")
        return None
    result = None

    def generate():
        nonlocal result
        result = forecast_schedule.run_configured(root=ROOT, exclude_markets=tuple(sorted(run.failed_inputs)))
        if result["status"] == "partial":
            raise RuntimeError("定时预测部分失败：" + forecast_schedule.describe(result))
        return forecast_schedule.describe(result)

    run.step("scheduled-forecast", generate)
    return result


def _archive_hainan(run, settings, result, *, now=None):
    """Keep the archive outcome separate from input sync and human decisions."""
    stage = "hainan-daily"
    recheck = result is None and run.failures == ["cloud-sync"] and "hainan" in run.failed_inputs
    if not recheck and (not result or "hainan" in run.failed_inputs):
        run.record(stage, "skipped", market="hainan", reason="inputs_unavailable")
        return
    if result and result.get("status") == "idle":
        run.record(stage, "skipped", market="hainan", reason="before_cutoff")
        return
    mode = "local_recheck" if recheck else "scheduled"
    reason = "scheduled_receipt_mismatch"
    try:
        from . import daily

        slot = forecast_schedule.due_slot(settings, now or datetime.now(LOCAL))
        if recheck and not slot:
            run.record(stage, "skipped", market="hainan", reason="before_cutoff")
            return
        run.record(stage, "started", market="hainan", mode=mode)
        if not slot:
            raise ValueError
        start, cutoff = slot
        if recheck:
            # The scheduled writer was skipped. Only a matching, already published package is usable.
            reason = "archive_check_failed"
            day = daily.recheck_hainan(start)
            if not day["candidate_id"] or not day["archive"]:
                run.record(stage, "skipped", market="hainan", mode=mode, delivery_date=str(start),
                           reason="local_archive_unavailable", issues=day["issues"])
                return
            candidate_id = day["candidate_id"]
        else:
            portfolio = daily.HAINAN_PORTFOLIO
            item, = [row for row in result["results"]
                     if (row["market"], row["portfolio"]) == ("hainan", portfolio)]
            candidate_id = item["candidate_id"]
            if (result["status"] not in ("completed", "partial") or item["status"] != "completed"
                    or result["delivery_date"] != str(start) or item["delivery_date"] != str(start)
                    or datetime.fromisoformat(result["cutoff"]) != cutoff
                    or item["request_id"] != forecast_schedule.request_id("hainan", portfolio, start, cutoff)
                    or not daily.daily_receipt.CANDIDATE.fullmatch(candidate_id)):
                raise ValueError
            reason = "archive_check_failed"
            day = daily.collect_hainan(daily.hainan_connection(), start, scheduled=(cutoff, candidate_id))
        if (day["delivery_date"] != str(start) or day["candidate_id"] != candidate_id
                or datetime.fromisoformat(day["cutoff"]) != cutoff):
            reason = "archive_candidate_mismatch"
            raise ValueError
        status = day["status"]
        products = {p["product"]: p["verification"] for p in day["products"]}
        if status not in ("verified", "gaps", "incomplete", "blocked"):
            raise ValueError
    except Exception as exc:
        # DB and filesystem diagnostics may contain customer information.
        run.failures.append(stage)
        run.record(stage, "failed", market="hainan", mode=mode, reason=reason, error_type=type(exc).__name__)
        print(f"海南日清失败 · {reason}", flush=True)
        return
    run.record(stage, status, market="hainan", mode=mode, delivery_date=str(start), candidate_id=candidate_id,
               archive=day["archive"], products=products, issues=day["issues"])
    label = "海南日清本机复验" if recheck else "海南日清"
    print(f"{label} {start} · {status}", flush=True)
    return day


def _forward_validation(run, markets, *, score_only=False):
    if (ROOT / ".local/forecast-validation/settings.json").is_file():
        excluded = run.failed_settlements | (set(MARKETS) - set(markets))
        options = [f"--exclude-market={market}" for market in sorted(excluded)]
        if (score_only or "hainan" in run.failed_inputs) and "hainan" not in excluded:
            options.append("--score-only-market=hainan")
        run.step("forward-validation", lambda: _command("forward_validation", *options))


def _review_guangdong(run, *, settlements_only):
    """One explicit data update, independent of the enabled scheduled portfolios."""
    if "guangdong" in run.failed_settlements:
        run.record("guangdong-review", "skipped", market="guangdong", reason="settlements_failed")
        return
    options = ["--guangdong-review"]
    if settlements_only or "guangdong" in run.failed_inputs:
        options.append("--score-only-market=guangdong")
    run.step("guangdong-review", lambda: _command("forward_validation", *options),
             market="guangdong")


def _hainan_forward(run, *, score_only=False):
    if ("hainan" not in run.failed_settlements and (ROOT / ".local/hainan-forward/settings.json").is_file()):
        options = ["--score-only"] if score_only or "hainan" in run.failed_inputs else []
        run.step("hainan-forward", lambda: _command("hainan_forward", *options), market="hainan")


def _latest_hainan(run, dsn, start, now, period_end):
    """Use the exact post-publication check. A rolling run owns no scheduled or research slot."""
    from . import daily

    stage = "hainan-daily"
    run.record(stage, "started", market="hainan", mode="latest")
    try:
        cutoff = datetime.fromisoformat(run.hainan_proof["checked_at"])
        if (cutoff.utcoffset() is None or cutoff < now or cutoff > datetime.now(LOCAL)
                or cutoff.astimezone(LOCAL).date() != start - timedelta(days=1)):
            raise ValueError("滚动版须使用本次同步核验时刻")
        _forward_validation(run, ("hainan",), score_only=True)
        _hainan_forward(run, score_only=True)
        if run.failures:
            run.record(stage, "skipped", market="hainan", mode="latest", reason="score_failed")
            return None
        day = daily.collect_hainan(dsn, start, latest_cutoff=cutoff.astimezone(LOCAL), period_end=period_end)
        run.record(stage, day["status"], market="hainan", mode="latest", delivery_date=str(start),
                   cutoff=day["cutoff"], candidate_id=day["candidate_id"], archive=day["archive"],
                   products={p["product"]: p["verification"] for p in day["products"]}, issues=day["issues"])
        return day
    except Exception as exc:
        run.failures.append(stage)
        run.record(stage, "failed", market="hainan", mode="latest", error_type=type(exc).__name__)
        return None


def run_hainan_daily(start, now, *, latest=False, period_end=None):
    """Run one retail slot, never the other configured portfolios or notification jobs."""
    from . import daily

    full_end = start + timedelta(days=6)
    period_end = period_end or full_end
    if period_end != full_end and (not latest or not daily_receipt.valid_rolling_period(start, period_end)):
        raise ValueError("仅滚动试算可指定次日起 2 至 7 天的区间")
    dsn = daily.hainan_connection()
    if start != now.astimezone(LOCAL).date() + timedelta(days=1):
        if latest:
            raise ValueError("滚动版仅可用于次日开始的窗口")
        return daily.recheck_hainan(start), dict(status="recheck_only")
    run = UpdateRun(ROOT, manual_forecast=True)
    _sync_inputs(run, ("hainan",), for_forecast=True, through=period_end)
    if run.failures or not run.hainan_proof:
        run.finish()
        blocked = dict(status="blocked", failed_steps=run.failures,
                       reason=run.input_issue or "本轮海南预测输入未同步完成")
        if "cloud-sync" in run.failures:
            blocked["reason"] = "云端接收失败，请检查 Gridline SSH 隧道和接收任务"
            try:
                last = datetime.fromisoformat((cloud_sync.status() or {})["received_at"])
                if last.utcoffset() is not None:
                    blocked["last_received_at"] = last.astimezone(LOCAL).isoformat()
            except (KeyError, TypeError, ValueError, OverflowError):
                pass
        return (None if latest else daily.recheck_hainan(start)), blocked
    sync = dict(status="verified", **run.hainan_proof)
    if latest:
        day = _latest_hainan(run, dsn, start, now, period_end)
        run.finish()
        if run.failures:
            sync["failed_steps"] = run.failures
        return day, sync
    _forward_validation(run, ("hainan",))
    # Hold the same settings lock as the scheduler. Never invent a new cutoff
    # or silently advance to another delivery date while waiting for the lock.
    with exclusive_lock(forecast_schedule.settings_path(ROOT).parent / ".lock"):
        settings = forecast_schedule.load_settings(ROOT)
        if daily.HAINAN_PORTFOLIO not in settings["portfolios"].get("hainan", ()):
            raise ValueError("海南零售尚未启用定时预测")
        settings = dict(settings, portfolios={"hainan": [daily.HAINAN_PORTFOLIO]})
        result = forecast_schedule.run_due(dsn, settings, now=now)
    _hainan_forward(run)
    day = None
    if result["status"] == "partial":
        run.failures.append("scheduled-forecast")
        run.record("scheduled-forecast", "failed", market="hainan")
    else:
        run.record("scheduled-forecast", result["status"], market="hainan")
        day = _archive_hainan(run, settings, result, now=now)
    run.finish()
    if run.failures:
        sync["failed_steps"] = run.failures
    return day or daily.recheck_hainan(start), sync


def forecast_after_sync(settings):
    """Sync the configured markets for the manual CLI without running unrelated jobs."""
    run = UpdateRun(ROOT, manual_forecast=True)
    _sync_inputs(run, settings["portfolios"], for_forecast=True)
    result = _scheduled_forecasts(run, settings)
    run.finish()
    if run.failures:
        return {**(result or {"results": []}), "status": "partial", "failed_steps": run.failures}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", choices=ENABLED_MARKETS)
    parser.add_argument("--only", choices=["settlements", "weather"])
    parser.add_argument("--settlement-file", type=Path, metavar="XLSX",
                        help="仅接收指定的广东分时原件并复核已有留样，不下载资料或扫描其他文件")
    parser.add_argument("--review", action="store_true",
                        help="广东零售同步后复核留样，标准输出只返回 JSON。仅更新结算时只评分")
    parser.add_argument("--scheduled", action="store_true", help="核验本目录的自动更新授权")
    args = parser.parse_args()
    if args.settlement_file is not None:
        if (not args.review or args.market != "guangdong" or args.scheduled or args.only == "weather"):
            parser.error("--settlement-file 仅用于手动 --market guangdong --review，不能同时更新天气")
        if primary.CONFIG and not primary.local_business():
            parser.error("广东单份补件只写本机业务库，请核对本机数据库配置")
        args.only = "settlements"
    if args.review and (args.market != "guangdong" or args.scheduled or args.only == "weather"):
        parser.error("--review 仅用于手动 --market guangdong，可配合 --only settlements")
    if args.review:
        # The validation subprocess owns stdout. Send Python progress messages to stderr.
        with redirect_stdout(sys.stderr):
            return _run_update(args)
    return _run_update(args)


def _run_update(args):
    check_write_paths(ROOT)
    if args.scheduled:
        runtime.require_automation(ROOT)
    run = UpdateRun(ROOT)
    print(f"开始同步 {run.id}", flush=True)
    full = not args.only and not args.market
    settings = forecast_schedule.configured_settings(ROOT) if args.scheduled and full else {}
    markets = (args.market,) if args.market else forecast_schedule.sync_markets(settings)
    validation = full and (ROOT / ".local/forecast-validation/settings.json").is_file()
    if args.settlement_file is not None:
        receive_guangdong_file(run, args.settlement_file)
    else:
        _sync_inputs(run, markets, only=args.only, full=full, for_forecast=bool(settings) or validation)
    if args.review:
        _review_guangdong(run, settlements_only=args.only == "settlements")
    if full:
        # Retrospective scoring can still use received settlements when new weather is unavailable.
        _forward_validation(run, markets)
        result = _scheduled_forecasts(run, settings) if settings else None
        # The opt-in local study must not delay or suppress publication of the workbench.
        if args.scheduled and "hainan" in markets:
            _hainan_forward(run)
        if settings.get("archive_hainan_daily"):
            _archive_hainan(run, settings, result)
    run.finish()
    print(f"结束同步 {run.id} · {len(run.failures)} 项失败", flush=True)
    if run.failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
