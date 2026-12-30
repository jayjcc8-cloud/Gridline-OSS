"""Keep one immutable day-ahead batch per newly visible settlement/roster, then settle it."""

import argparse
import json
import logging
import sys
from contextlib import redirect_stdout
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from ..forecast import similar
from ..hainan_readiness import require_synced
from ..local_db import ROOT, local_connection
from ..markets import LOCAL, read_snapshot
from ..markets.hainan import forecast_load
from ..markets.registry import ENABLED_MARKETS, WORKBENCH_MARKETS, registered
from ..portfolio.rosters import NoRosterBaseline
from ..runtime import check_write_paths, exclusive_lock
from ..versions import fingerprint, frozen_json
from . import guangdong_outlook as outlook
from . import load_ml_forward as model
from . import (
    pattern_inputs,
    selection_replay,
    similar_base,
    similar_convergence,
    similar_days,
    similar_decision,
    similar_pairs,
)
from .forward_archive import Scope, configured
from .load_patterns import DAY
from .persistence_forward import load, save

HOME = ROOT / ".local/forecast-validation"
VERSION = "day_ahead_forward_v1"
logger = logging.getLogger(__name__)


def _clock():
    return datetime.now(LOCAL)


def _freeze(path, data, *, before=None):
    now = _clock()
    origin = data["origin"]
    if before is not None and now >= before:
        raise ValueError("已到申报截止，不能补冻日前预测")
    if now.date() >= date.fromisoformat(origin["day"]) or now < datetime.fromisoformat(origin["cutoff"]):
        raise ValueError("留样须在资料截止之后、交付日开始之前完成")
    save(path, dict(data, frozen_at=now.isoformat()))
    return load(path)


def _curves(pack, source, roster, history, valid, manual):
    base = pack["results"]["similar"]
    trial = pack["pool_trial"]
    absent = pack["month_absent"]
    forecasts = {"similar": similar_base.with_absent(base["predictions"], absent)}
    batch = {
        k: pack[k]
        for k in (
            "market",
            "portfolio",
            "origin",
            "load_through",
            "members",
            "forecasts",
            "quarantined_dates",
            "audit",
        )
    }
    batch.update(
        version=VERSION,
        roster_rule=pack["roster_rule"],
        month_absent=absent,
        source=source,
        methods={"similar": pack["version"]},
        kind="manual" if manual else "daily",
        curves=forecasts,
        missing=base["missing"],
        reference_dates=base["reference_dates"],
        sample_fallbacks=base["sample_fallbacks"],
    )
    if trial["status"] == "trial":
        users, meta = similar.from_pack(roster, pack, history, valid, similar_convergence.VERSION)
        forecasts["pool"] = similar_base.with_absent(trial["predictions"]["pool"], absent)
        forecasts["workbench"] = {r["user_code"]: r["values"] for r in users if not r["gap"]}
        references = {r["user_code"]: r["january_reference"] for r in users if "january_reference" in r}
        if references:
            batch["january_references"] = references
        # Compare on one roster. Where neither benchmark could predict, use
        # exactly the same documented cold-start input in all three portfolios.
        shared = {r["user_code"]: r["values"] for r in users
                  if r["user_code"] in base["missing"] and not r["gap"]
                  and (r.get("zero_dates") or r.get("january_reference", {}).get("mode") == "monthly")}
        if shared:
            batch["shared_fallbacks"] = {u: base["missing"][u] for u in shared}
            batch["missing"] = {u: reason for u, reason in base["missing"].items() if u not in shared}
            for key in ("similar", "pool"):
                forecasts[key].update(shared)
        batch["methods"].update(pool=similar_convergence.PRIMARY, workbench=trial["version"])
        batch.update(
            details=trial["details"],
            plan=meta["similar_days"],
            zeroed={r["user_code"]: r["zero_dates"] for r in users if r.get("zero_dates")},
        )
    else:
        batch["unavailable"] = "可比天气候选不足，分时方法缺席"
    if manual:
        paired, excluded = similar_pairs.matched_predictions(pack, manual, source)
        if not paired["manual"]:
            raise ValueError("人工原选无可比用户")
        batch.update(
            candidate_id=manual["candidate_id"],
            manual_generated_at=manual["generated_at"],
            manual_dates=manual["payload"]["shared_reference_dates"],
            manual_segments=manual["payload"]["params"].get("reference_segments"),
            excluded=excluded,
        )
        batch["methods"]["manual"] = selection_replay.MANUAL_REFERENCE_METHOD
        forecasts["manual"] = paired["manual"]
    return batch


def _temperatures(folders, day, cutoff):
    # As in development, use the preceding two days' own forecasts, never observed temperatures.
    result = {}
    for d in (day - DAY, day - 2 * DAY):
        items = [load(p) for folder in folders for p in (folder / str(d)).glob("daily-*/ml.json.gz")]
        visible = [r for r in items if datetime.fromisoformat(r["frozen_at"]) <= cutoff]
        if visible:
            result[d] = max(visible, key=lambda r: r["origin"]["cutoff"])["temperature"]
    return result


def daily_key(source, roster):
    # The original roster version includes the query clock, which changes every sync.
    evidence = {k: v for k, v in roster.items() if k not in ("cutoff", "roster_version")}
    return "daily-" + fingerprint(
        [similar_base.MONTH_ABSENCE_RULE, source["revision"], source["snapshot_id"], source.get("semantics_id"), evidence]
    )


def capture(root, settings, scope: Scope, day, manual=None, *, fixed_cutoff=None):
    market, portfolio = scope.market, scope.portfolio
    if fixed_cutoff is not None:
        if (manual or (market, portfolio) != (outlook.MARKET, outlook.PORTFOLIO) or fixed_cutoff.utcoffset() is None
                or fixed_cutoff.astimezone(LOCAL).date() + DAY != day):
            raise ValueError("固定截止留样仅支持广东次日自动验证")
        cutoff = fixed_cutoff.astimezone(LOCAL)
    else:
        cutoff = datetime.fromisoformat(manual["payload"]["cutoff"]).astimezone(LOCAL) if manual else _clock()
    if cutoff > _clock() or cutoff.date() >= day:
        raise ValueError("资料截止尚未到达或已过交付时点")
    dsn = local_connection()
    if market == "hainan":
        require_synced(dsn, cutoff=cutoff, through=day)
    with read_snapshot(dsn, market) as conn:
        source, roster = pattern_inputs._inputs(conn, market, portfolio, day, cutoff, None)
        if not roster["members"]:
            raise NoRosterBaseline(f"{day} 没有有效代理用户，请核对交付日名单")
        if fixed_cutoff is not None:
            # Late imports only change the rolling preview. Never generate another
            # pair for the same clock, even if the latest snapshot has advanced.
            key = "daily-fixed-" + fingerprint([str(day), cutoff.isoformat()])
        elif manual:
            key = "manual-" + fingerprint([similar_base.MONTH_ABSENCE_RULE, manual["candidate_id"]])
        else:
            key = daily_key(source, roster)
        if not manual and market == "hainan":
            batches = forecast_load.batches(conn, day - similar_base.WINDOW * DAY, cutoff, source["revision"])
            if batches:
                key = "daily-" + fingerprint([key, batches])
        use_ml = registered(market).machine_learning
        if use_ml:
            key += "-" + model.PREDICTION_VERSION
        # An early request must never occupy the next day's automatic slot, even
        # when settlement and roster revisions stay identical overnight.
        lead = (day - cutoff.date()).days
        advance = not manual and lead > 1
        if advance:
            key = f"advance-{lead}-" + key
        dest = scope.batch(root, day, key)
        path, learned = dest / "forecast.json.gz", dest / "ml.json.gz"
        if fixed_cutoff is not None and any(
            other != path for folder in scope.folders(root, "batches")
            for other in (folder / str(day)).glob("daily-fixed-*/forecast.json.gz")
        ):
            # Do not fill an earlier version's unfinished pair with a different model.
            raise similar_decision.NoReference("fixed_exists", "当日已有其他截止或版本的固定留样，保留原批次")
        old = load(path) if path.exists() else None
        retry_weather = old and not manual and fixed_cutoff is None and "pool" not in old["curves"]
        if retry_weather:
            # An absent forecast batch can arrive later without a new settlement revision.
            dest = scope.batch(root, day, key + "-weather")
            path, learned = dest / "forecast.json.gz", dest / "ml.json.gz"
            old = load(path) if path.exists() else None
        if old:
            if not use_ml or learned.exists() or "pool" not in old["curves"]:
                return
            # Recover only an unfinished prediction against exactly the original inputs.
            cutoff = datetime.fromisoformat(old["origin"]["cutoff"])
            source, roster = pattern_inputs._inputs(conn, market, portfolio, day, cutoff, None)
        pack, window = similar_base.operational(conn, market, portfolio, day, cutoff,
                                               max_gap_days=similar_convergence.LIMIT, inputs=(source, roster))
        if fixed_cutoff is not None and (unknown := outlook.unknown_absences(conn, pack, window)):
            raise similar_decision.NoReference(
                "no_history", f"{len(unknown)} 户从未收到同编号分时，不能按交付月无到件归零"
            )
        batch = _curves(pack, window.source, roster, window.history, window.valid, manual)
        if fixed_cutoff is not None:
            batch["fixed_cutoff"] = True
        if advance:
            batch["kind"] = "advance"
        if retry_weather and "pool" not in batch["curves"]:
            return
    if old:
        if json.loads(frozen_json(dict(batch, frozen_at=old["frozen_at"]))) != old:
            raise ValueError("重试时原留样输入已改变，拒绝合并")
    else:
        old = _freeze(path, batch)
        print(portfolio, day, cutoff.isoformat(), "冻结", list(batch["curves"]), flush=True)
    if use_ml and "pool" in batch["curves"]:
        # No trial runs until the complete baseline is durable and verified on retry.
        trial = similar_days.profile_trial(window, pack, redistribute=True)
        previous = _temperatures(scope.folders(root, "batches"), day, cutoff)
        result = model.predict(root, settings["models"], dict(pack, profile_trial=trial),
                               window.history, window.valid, previous, zeroed=old.get("zeroed", {}))
        for name, curves in result["curves"].items():
            result["curves"][name] = similar_base.with_absent(curves, old.get("month_absent", ()))
        result.update(
            origin=pack["origin"],
            baseline=fingerprint(old),
            previous_temperatures={str(d): t for d, t in previous.items()},
        )
        _freeze(learned, result)
        print(portfolio, day, "机器学习", result["source"], len(result["curves"]["ml"]), "户", flush=True)


def publish(path, text):
    with TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp) / path.name
        staged.write_text(text, encoding="utf-8")
        staged.replace(path)


def run(root, settings, delivery_date=None, *, exclude_markets=(), score_only_markets=(), review=False,
        allocation_writer=None, portfolio_writer=None):
    from . import forward_scores as scores

    if settings["version"] != VERSION or settings["model"] != model.VERSION:
        raise ValueError("前瞻窗口与当前算法版本不一致")
    if (allocation_writer is not None or portfolio_writer is not None) and (not review or score_only_markets):
        raise ValueError("研究留样仅限手动广东完整复核")
    failures = []
    started = _clock()
    tomorrow = started.date() + DAY
    day = delivery_date or tomorrow
    if day < tomorrow:
        raise ValueError("交付日必须晚于今天")
    if review:
        from ..forecast import schedule
        from . import (
            guangdong_allocation,
            guangdong_portfolio,
            guangdong_portfolio_review,
            guangdong_review,
        )

        if delivery_date or exclude_markets or set(score_only_markets) - {outlook.MARKET}:
            raise ValueError("广东复核不接受指定日期、排除市场或其他市场选项")
        settings = dict(settings, portfolios={outlook.MARKET: [outlook.PORTFOLIO]})
        cutoff = schedule.cutoff_at({"cutoff": schedule.DEFAULT_CUTOFF}, started.date())
    for scope in configured(settings):
        market, portfolio = scope.market, scope.portfolio
        if market not in ENABLED_MARKETS:
            continue
        if market in exclude_markets:
            logger.warning("%s 结算未完成，跳过 %s 前瞻任务", market, portfolio)
            continue
        notes = []
        modes = (False, True) if day == tomorrow else (False,)
        if market in score_only_markets:
            modes = ()
        elif review:
            modes = (False,) if started >= cutoff else ()
            if not modes:
                notes.append("固定资料截止尚未到达，仅评分并预览当前可见资料")
        elif (delivery_date is None and market == "hainan" and portfolio == "海南零售"
              and (root.parent / "hainan-forward/settings.json").is_file()):
            # The dedicated runner owns new Hainan deliveries. Keep settling old batches.
            modes = ()
        for manual in modes:
            try:
                record = None
                if manual:
                    with read_snapshot(local_connection(), market) as conn:
                        record = selection_replay._archive(conn, market, portfolio, day, day).get(day)
                    if not record:
                        continue
                if review:
                    capture(root, settings, scope, day, fixed_cutoff=cutoff)
                else:
                    capture(root, settings, scope, day, record)
            except (similar_decision.NoReference, NoRosterBaseline) as exc:
                notes.append(("人工配对" if manual else "自动留样") + "暂停，" + str(exc))
            except Exception as exc:
                logger.exception("%s 留样失败", portfolio)
                failures.append((market, str(exc)))
                notes.append(("人工配对" if manual else "自动留样") + "未完成，等待下次重试")
        # Locally supplied estimators are independent. A broken writer does
        # not prevent the other one, or the review of any existing samples.
        freezes = {}
        for key, label, writer in (("portfolio_study", "组合研究", portfolio_writer),
                                   ("allocation", "逐户分配", allocation_writer)):
            if writer is None:
                continue
            try:
                if key == "portfolio_study" and (reason := guangdong_portfolio.calendar_block(day, cutoff)):
                    freezes[key] = {"day": str(day), "status": reason}
                else:
                    freezes[key] = writer(root, day) if modes else {"day": str(day), "status": "before_cutoff"}
            except Exception as exc:
                logger.exception("广东%s留样失败，继续复核已有预测", label)
                failures.append((market, str(exc)))
                freezes[key] = {"day": str(day), "status": "failed"}
                notes.append(label + "留样未完成，已有预测仍独立复核")
        try:
            now = _clock()
            with read_snapshot(local_connection(), market) as conn:
                report = scores.collect(root, conn, market, portfolio, now, settings["first_day"], notes)
                if review:
                    assessment = {"portfolio": guangdong_review.compare(report["rows"], layer="portfolio")}
                    for key, label, module in (("portfolio_study", "组合研究", guangdong_portfolio),
                                               ("allocation", "逐户分配", guangdong_allocation)):
                        try:
                            assessment[key] = module.assess(root, conn, now)
                        except Exception as exc:
                            logger.exception("广东%s复核失败，保留其他结果", label)
                            failures.append((market, str(exc)))
                            assessment[key] = {"status": "failed"}
                            if key == "portfolio_study":
                                assessment[key]["last_verified"] = guangdong_portfolio.last_verified(root)
                            notes.append(label + "复核失败，须单独核对原始留样")
                        if key in freezes:
                            assessment[key]["freeze"] = freezes[key]
                    report["assessment"] = assessment
                if review and market not in score_only_markets:
                    try:
                        report["outlook"] = outlook.preview(conn, now)
                        report["fixed"] = outlook.fixed_summary(report, day, cutoff)
                        study = assessment["portfolio_study"]
                        if report["outlook"]["days"] and study["status"] != "failed":
                            study["minimum_cohort"] = guangdong_portfolio.MIN_COHORT
                            study["readiness"] = guangdong_portfolio.readiness(report["outlook"])
                    except Exception as exc:
                        report.pop("outlook", None)
                        logger.exception("广东最新试算未完成，仍保留本轮评分")
                        failures.append((market, str(exc)))
                        notes.append("最新试算未完成，本次仅发布已核对的留样及评分")
            if review:
                study = assessment["portfolio_study"]
                path = root / guangdong_portfolio.FOLDER / "复盘.md"
                try:
                    path.parent.mkdir(mode=0o700, exist_ok=True)
                    publish(path, guangdong_portfolio_review.render(study, report["checked_at"], report["through"]))
                    study["report"] = path.relative_to(root).as_posix()
                except Exception as exc:
                    logger.exception("广东组合复盘文档未更新，仍保留结构化报告")
                    failures.append((market, str(exc)))
                    notes.append("组合复盘文档未更新，请以本次结构化报告为准")
            publish(scope.report(root), frozen_json(report))
            print(portfolio, "检查完成", len(report["rows"]), "个批次", *notes, flush=True)
        except Exception as exc:
            logger.exception("%s 前瞻评分失败", portfolio)
            failures.append((market, str(exc)))
    if failures:
        raise RuntimeError(f"前瞻验证有 {len(failures)} 项未完成，已保留成功留样")
    if review:
        fields = ("market", "portfolio", "checked_at", "through", "comparison", "assessment", "notes",
                  "fixed", "outlook")
        receipt = {k: report[k] for k in fields if k in report}
        return dict(receipt, schema_version=1, mode="scores" if score_only_markets else "review")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--delivery-date", type=date.fromisoformat, help="指定未来交付日，提前批次单独留样")
    mode.add_argument("--enable", action="store_true", help="首次从定版资料生成权重并启用同步后验证")
    mode.add_argument("--guangdong-review", action="store_true",
                      help="仅复核广东零售，11:00 后固定次日留样，并单列七日最新试算。不修改启用范围")
    parser.add_argument("--exclude-market", action="append", choices=WORKBENCH_MARKETS, default=[],
                        help="跳过本轮结算未完成的市场，可重复指定")
    parser.add_argument("--score-only-market", action="append", choices=WORKBENCH_MARKETS, default=[],
                        help="指定市场只复核和评分已有留样，不新增预测，可重复指定")
    args = parser.parse_args()
    if args.guangdong_review and (args.exclude_market or set(args.score_only_market) - {"guangdong"}):
        parser.error("广东复核仅可配合 --score-only-market=guangdong")
    check_write_paths(ROOT)
    HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
    config = HOME / "settings.json"
    with exclusive_lock(HOME / ".lock"):
        if not config.exists():
            if not args.enable:
                parser.error("请先使用 --enable 初始化定版模型")
            models = model.prepare(HOME)
            publish(
                config,
                frozen_json(
                    {
                        "version": VERSION,
                        "model": model.VERSION,
                        "models": models,
                        "first_day": str(_clock().date() + DAY),
                    }
                ),
            )
        settings = json.loads(config.read_text(encoding="utf-8"))
        if args.guangdong_review:
            with redirect_stdout(sys.stderr):
                receipt = run(HOME, settings, score_only_markets=args.score_only_market, review=True)
            print(frozen_json(receipt))
        else:
            run(HOME, settings, args.delivery_date, exclude_markets=args.exclude_market,
                score_only_markets=args.score_only_market)


if __name__ == "__main__":
    main()
