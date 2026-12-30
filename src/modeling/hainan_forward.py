"""Hainan D+1..7 forecasts, archived comparisons and opt-in historical studies."""

import argparse
import json
import logging
from collections import Counter, defaultdict
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path

from ..hainan_readiness import ContractOverlap, SyncRequired, require_synced
from ..local_db import ROOT, local_connection
from ..markets import LOCAL, NoReceipt, read_snapshot
from ..markets.hainan import january
from ..portfolio.rosters import NoRosterBaseline
from ..runtime import check_write_paths, exclusive_lock
from ..versions import fingerprint, frozen_json, load_frozen
from .forward_archive import check_time, forecast_totals
from . import forward_scores, forward_validation, hainan_diagnostics, hainan_run_hours, hainan_watch, similar_pairs
from . import hainan_ablation, hainan_behavior, hainan_cold_trial, hainan_events, hainan_hourly, hainan_pair
from . import hainan_layered as layered
from .hainan_forward_reports import NAMES, event_summary
from . import hainan_hospitality as hospitality
from . import hainan_priority as model
from .load_patterns import DAY
from .settlement_clock import received_source
from .similar_decision import NoReference

logger = logging.getLogger(__name__)
HOME = ROOT / ".local/hainan-forward"
LEADS = range(1, 8)
CLOCK = time(21)
NOON = time(12)
DEADLINE = time(12, 30)
V3 = "priority_site_g"
V3_VERSION = f"{model.VERSION}+{hainan_run_hours.VERSION}"
V4 = layered.METHOD
SIMPLE = layered.SIMPLE
PRIMARY = hainan_behavior.METHOD
PRIMARY_LABELS = {
    hainan_behavior.LEGACY_VERSION: "主方案（原版）",
    hainan_behavior.COLD_VERSION: "主方案（低温外推）",
    hainan_behavior.VERSION: "主方案（分时气温）",
}


class StudyInputError(ValueError):
    """A safe error for a requested replay range or incompatible frozen version."""


def build_primary(conn, day, cutoff, *, paired=False, frozen=None):
    batch, _, _ = _prepare_primary(conn, day, cutoff, paired=paired, frozen=frozen)
    return batch


def replay_primary(conn, day, cutoff, version):
    """Historical report computation only. Never publish or substitute a newer method."""
    if version not in PRIMARY_LABELS:
        raise ValueError("海南分层选日历史版本不可用")
    batch, _, _ = _prepare_primary(conn, day, cutoff, version=version)
    return batch


def _prepare_primary(conn, day, cutoff, *, paired=False, frozen=None, version=hainan_behavior.VERSION):
    """Build the scheduled model once. Only a historical comparison keeps the workbench control."""
    options = {}
    if frozen is not None:
        pins = frozen["origin"].get("user_hourly_batches", {})
        if not isinstance(pins, dict):
            raise ValueError("冻结逐户批次格式不符")
        options["pinned_batches"] = pins
    batch, window, profiles = model.prepare(conn, day, cutoff, include_ranked=True, base_only=True, **options)
    if frozen is not None and (batch["origin"] != frozen["origin"] or batch["source"] != frozen["source"]):
        raise ValueError("海南主方案原始结算、名单或选日来源已变化")
    references = batch.get("january_references", {})
    lead = (day - cutoff.date()).days
    workbench = batch["curves"]["workbench"]
    code = hainan_run_hours.SITE_G
    if code in references:
        site_g, reason = None, "沿用已核对的月度参考"
    else:
        if (lead <= hainan_run_hours.MAX_LEAD and code not in batch["origin"].get("history_start", {})
                and any(map(float, workbench.get(code, ())))):
            hainan_run_hours.pin_earlier_batches(conn, batch, frozen=frozen)
        site_g, reason = hainan_run_hours.site_g_candidate(conn, batch, lead)
    control_version = batch["methods"]["workbench"]
    # Older samples retain only the primary curve. For new ones, also bind the
    # control to the capture time without storing a second set of hourly values.
    if frozen is None or "workbench_fingerprint" in frozen:
        batch["workbench_fingerprint"] = fingerprint([control_version, workbench])
    # Monthly shapes are already final. Do not blend them with ordinary history
    # again, or let a second reference-day choice remove the holiday effect.
    ordinary = {u: curve for u, curve in workbench.items() if u not in references}
    base, decisions = layered.predict(window, profiles, ordinary, site_g,
                                      extrapolate_cold=version != hainan_behavior.LEGACY_VERSION)
    for code, ref in references.items():
        base[code] = workbench[code]
        decisions[code] = dict(mode="keep", shape="keep", january_reference=ref["mode"])
    batch["layered"] = {"parameters": layered.PARAMETERS, "decisions": decisions}
    plans, _ = hainan_behavior.plan(window, profiles, batch, primary_only=True, version=version)
    replacements = plans[PRIMARY]
    batch.update(
        curves={PRIMARY: base | replacements}, baseline=PRIMARY,
        methods={PRIMARY: version},
        site_g={"reason": reason, "parameters": hainan_run_hours.SITE_G_PARAMETERS, "changed": site_g is not None},
        adjusted={u: decisions[u]["mode"] for u, values in replacements.items() if values != base[u]},
    )
    batch.pop("reference_weights")
    _check_primary(batch, archived=version != hainan_behavior.VERSION)
    if frozen is not None:
        # Validate the *entire* scheduled record before reattaching the historical control.
        restored = json.loads(frozen_json(dict(batch, kind=frozen["kind"], frozen_at=frozen["frozen_at"])))
        if fingerprint(restored) != fingerprint(frozen):
            fields = sorted(k for k in frozen.keys() | restored.keys() if frozen.get(k) != restored.get(k))
            raise ValueError(f"{day} D+{lead} 海南主方案复算不一致，请核对 {', '.join(fields)}")
    if paired:
        batch.update(curves={"workbench": workbench, **batch["curves"]},
                     methods={"workbench": control_version, **batch["methods"]}, baseline="workbench")
    return batch, window, profiles


def _events(batch, window, profiles):
    return hainan_events.review(window, profiles, batch["curves"][PRIMARY], batch.get("january_references", {}))


def _event_path(path):
    path = Path(path)
    target = path.parent / "events" / (path.name.removesuffix(".json.gz") + ".review.gz")
    if target.is_symlink() or target.parent.is_symlink():
        raise ValueError("事件清单不能是符号链接")
    return target


def _save_events(path, saved, window, profiles):
    """Separate immutable evidence, written only after the scheduled forecast has frozen."""
    try:
        target = _event_path(path)
        events = _events(saved, window, profiles)
        target.parent.mkdir(mode=0o700, exist_ok=True)
        if target.parent.stat().st_mode & 0o077:
            raise ValueError("事件清单目录应仅当前用户可读写")
        forward_validation.save(target, dict(forecast=fingerprint(saved), review=events))
        target.chmod(0o600)
    except Exception as exc:
        logger.warning("海南 %s 事件清单未保存，原预测已冻结（%s）", saved["origin"]["day"], type(exc).__name__)


def _saved_events(path, saved):
    target = _event_path(path)
    if not target.exists():
        return None
    item = load_frozen(target)
    if item["forecast"] != fingerprint(saved):
        raise ValueError("事件清单与原始留样不符")
    return item["review"]


def _check_primary(batch, *, archived=False):
    versions = PRIMARY_LABELS if archived else (hainan_behavior.VERSION,)
    if batch["methods"].get(PRIMARY) not in versions:
        expected = "已登记的历史版本" if archived else hainan_behavior.VERSION
        raise StudyInputError(f"留样版本与{expected}不符，无法核验，原留样保持不变。")
    curves = batch["curves"]
    decisions = batch["layered"]["decisions"]
    if (batch["baseline"] != PRIMARY or set(curves) != {PRIMARY}
            or set(batch["methods"]) != {PRIMARY}
            or batch["layered"]["parameters"] != layered.PARAMETERS
            or batch["site_g"]["parameters"] != hainan_run_hours.SITE_G_PARAMETERS
            or curves[PRIMARY].keys() != decisions.keys()
            or not batch["adjusted"].keys() <= set(batch["ranked_users"]) & decisions.keys()
            or any(mode not in ("temperature", "state") or decisions[u]["mode"] != mode
                   for u, mode in batch["adjusted"].items())):
        raise ValueError("海南分层选日版本、参数、覆盖名单或调整范围不一致")
    for code, ref in batch.get("january_references", {}).items():
        if (decisions.get(code, {}).get("january_reference") != ref["mode"]
                or curves[PRIMARY].get(code) != january.calculate(ref, ref.get("ordinary_hours", []))):
            raise ValueError("海南主方案与逐户月度参考复算不符")


def _check_capture(batch, kind, cutoff, lead, now):
    origin = batch["origin"]
    generated = datetime.fromisoformat(batch["frozen_at"])
    if generated.utcoffset() is None or datetime.fromisoformat(origin["cutoff"]).utcoffset() is None:
        raise ValueError("海南留样的截止和冻结时间须带时区")
    check_time(origin, batch["frozen_at"], now)
    if kind == "day_ahead" and generated >= datetime.combine(cutoff.date(), DEADLINE, LOCAL):
        raise ValueError("日前批次晚于或等于申报截止")
    if (batch["version"] != model.VERSION or batch["parameters"] != model.PARAMETERS
            or batch["market"] != "hainan" or batch["portfolio"] != model.PORTFOLIO
            or batch["kind"] != kind or origin["cutoff"] != cutoff.isoformat()
            or origin["day"] != str(cutoff.date() + lead * DAY)):
        raise ValueError("海南研究批次来源、截止或提前量不符")


def _check_scheduled_primary(saved, day, lead, now):
    kind = "day_ahead" if lead == 1 else "daily"
    if lead not in _leads(kind):
        raise ValueError("海南定时主方案只支持提前 1 至 7 天")
    _check_capture(saved, kind, replay_cutoff(day, lead), lead, now)
    _check_primary(saved)


def _control_basis(saved):
    return "verified_fingerprint" if "workbench_fingerprint" in saved else "reconstructed"


def verify_primary(conn, path, now, *, events=False):
    """Recompute the current version from its original inputs without reading delivery labels."""
    saved = load_frozen(path)
    origin = saved["origin"]
    day = date.fromisoformat(origin["day"])
    # The scheduled record must match the exact local timestamp in _check_capture.
    cutoff = datetime.fromisoformat(origin["cutoff"])
    lead = (day - cutoff.date()).days
    _check_scheduled_primary(saved, day, lead, now)
    users, _, totals = forecast_totals(saved)
    batch, window, profiles = _prepare_primary(conn, day, cutoff, frozen=saved)
    detail = {}
    if events:
        original = _saved_events(path, saved)
        review = _events(batch, window, profiles)
        if original is not None and original != review:
            raise ValueError("事件复算与原清单不符，请核对资料、批次及筛查版本")
        detail = dict(event_details=review, event_basis="定时清单已核对" if original is not None else "按原截止复核")
    return dict(day=day, lead=lead, cutoff=cutoff, version=hainan_behavior.VERSION,
                through=saved["load_through"], input_revision=origin["input_revision"],
                user_hourly_batches=origin.get("user_hourly_batches", {}),
                control_basis=_control_basis(saved),
                users=len(users), roster=saved["members"], total_mwh=totals[PRIMARY], status="verified", **detail)


def build(conn, day, cutoff, *, study_hospitality=False, focus=False, thermal=False,
          ablation=False, cold=False, behavior=False):
    """One as-of snapshot and one baseline for preview, replay and daily capture."""
    if ablation or cold or behavior:
        batch, window, profiles = model.prepare(conn, day, cutoff, include_ranked=True)
    else:
        batch, window, profiles = model.prepare(conn, day, cutoff)
    if focus or (day - cutoff.date()).days <= hainan_run_hours.MAX_LEAD:
        hainan_run_hours.pin_earlier_batches(conn, batch)
    curves, reason = hainan_run_hours.site_g_overlay(conn, batch, (day - cutoff.date()).days)
    batch["curves"][V3] = curves
    batch["methods"][V3] = V3_VERSION
    batch["site_g"] = {
        "parameters": hainan_run_hours.SITE_G_PARAMETERS,
        "reason": reason,
        "changed": curves != batch["curves"]["priority"],
    }
    site_g = curves.get(hainan_run_hours.SITE_G) if batch["site_g"]["changed"] else None
    candidate, decisions = layered.predict(window, profiles, batch["curves"]["workbench"], site_g)
    batch["curves"][V4] = candidate
    batch["methods"][V4] = layered.VERSION
    batch["layered"] = {"parameters": layered.PARAMETERS, "decisions": decisions}
    simplified, changed = layered.without_state(window, profiles, batch["curves"]["workbench"],
                                                candidate, decisions)
    batch["curves"][SIMPLE] = simplified
    batch["methods"][SIMPLE] = layered.SIMPLE_VERSION
    batch["simple_changes"] = changed
    batch["watch"] = hainan_watch.context(window, profiles, batch["curves"]["workbench"], changed)
    batch["watch"]["peak_methods"] = list(hainan_pair.PAIR)
    _check_overlay(batch, (day - cutoff.date()).days)
    if behavior:
        batch["behavior"], groups = hainan_behavior.plan(window, profiles, batch)
        batch["behavior_groups"] = Counter(groups.values())
    if ablation:
        batch["ablation"] = hainan_ablation.plan(window, profiles, batch, site_g)
    if study_hospitality:
        batch["hospitality"] = hospitality.plan(window, profiles, candidate)
        batch["industry_trial"] = hospitality.industry_plan(batch["hospitality"], profiles, candidate, decisions)
    if focus:
        batch["blocks"] = hainan_diagnostics.block_plan(window, profiles, candidate)
    if thermal:
        batch["thermal"], batch["thermal_missing"] = hainan_hourly.response_plan(window, profiles, candidate)
    if cold:
        batch["cold"], batch["cold_info"] = hainan_diagnostics.cold_plan(window, batch)
    batch.pop("reference_weights", None)
    return batch


def _check_overlay(batch, lead):
    curves = batch["curves"]
    info = batch.get("site_g", {})
    if PRIMARY in curves or PRIMARY in batch["methods"] or batch.get("baseline") == PRIMARY:
        return _check_primary(batch, archived=True)
    if SIMPLE in curves or SIMPLE in batch["methods"] or "simple_changes" in batch:
        hainan_pair.validate(batch)
    if V4 in curves or V4 in batch["methods"] or "layered" in batch:
        data = batch.get("layered", {})
        if (set(curves) - {SIMPLE} != NAMES.keys() - {SIMPLE, PRIMARY} or batch["methods"].get(V4) != layered.VERSION
                or data.get("parameters") != layered.PARAMETERS
                or data.get("decisions", {}).keys() != curves["workbench"].keys()
                or curves[V4].keys() != curves["workbench"].keys()):
            raise ValueError("海南 V4 方案、参数或覆盖名单不一致")
    if (set(curves) - {V4, SIMPLE} != NAMES.keys() - {V4, SIMPLE, PRIMARY}
            or info.get("parameters") != hainan_run_hours.SITE_G_PARAMETERS
            or batch["methods"].get(V3) != V3_VERSION):
        raise ValueError("海南 V3 方案或参数不一致")
    previous, candidate = curves["priority"], curves[V3]
    changed = {u for u in previous if previous[u] != candidate.get(u)}
    if (candidate.keys() != previous.keys() or bool(changed) != info["changed"]
            or changed - {hainan_run_hours.SITE_G}
            or (changed and lead > hainan_run_hours.MAX_LEAD)):
        raise ValueError("海南 V3 只能在规定提前量内调整样本户G")


def _leads(kind, legacy=False):
    if kind == "day_ahead":
        return (1,)
    if kind == "daily" and not legacy:
        return range(2, 8)
    return LEADS


def capture(root, dsn, cutoff, kind):
    """One immutable file per lead. Missing dates never invalidate successful siblings."""
    folder = root / kind / str(cutoff.date())
    pending = [lead for lead in _leads(kind) if not (folder / f"{lead}.json.gz").is_file()]
    if not pending:
        return []
    stamp = folder / "cutoff"
    if stamp.exists():
        cutoff = datetime.fromisoformat(stamp.read_text(encoding="utf-8"))
    # A failed check must not claim today's slot or pin the pilot's first cutoff.
    blocked = {}
    try:
        require_synced(dsn, cutoff=cutoff, through=cutoff.date() + max(pending) * DAY)
    except ContractOverlap as exc:
        # The evening study freezes each lead independently. Only its pre-contract
        # dates can proceed, after a second complete check at the original cutoff.
        earlier = [lead for lead in pending if cutoff.date() + lead * DAY < exc.first_day]
        if kind != "daily" or not earlier or earlier == pending:
            raise
        through = cutoff.date() + max(earlier) * DAY
        try:
            require_synced(dsn, cutoff=cutoff, through=through)
        except SyncRequired as prior:
            raise SyncRequired(f"截至 {through}，{prior}。自 {exc.first_day} 起，{exc}") from None
        blocked = {str(lead): str(exc) for lead in pending if lead not in earlier}
        pending = earlier
    with read_snapshot(dsn, "hainan") as conn:
        return _capture(folder, conn, cutoff, kind, pending, blocked)


def _capture(folder, conn, cutoff, kind, pending, blocked):
    folder.mkdir(parents=True, exist_ok=True)
    stamp = folder / "cutoff"
    if not stamp.exists():
        forward_validation.publish(stamp, cutoff.isoformat())
    failures, notes = list(dict.fromkeys(blocked.values())), dict(blocked)
    deadline = datetime.combine(cutoff.date(), DEADLINE, LOCAL) if kind == "day_ahead" else None
    for lead in pending:
        day = cutoff.date() + lead * DAY
        path = folder / f"{lead}.json.gz"
        if path.exists():
            continue
        try:
            batch, window, profiles = _prepare_primary(conn, day, cutoff)
            saved = forward_validation._freeze(path, dict(batch, kind=kind), before=deadline)
            print(kind, day, f"D+{lead}", "已冻结")
            if PRIMARY in saved.get("curves", {}):
                _save_events(path, saved, window, profiles)
        except (NoReference, NoRosterBaseline) as exc:
            notes[str(lead)] = str(exc)
        except Exception as exc:
            logger.exception("海南 D+%d 留样失败", lead)
            notes[str(lead)] = str(exc)
            failures.append(f"{day} {exc}")
    forward_validation.publish(folder / "missing.json", frozen_json(notes))
    return failures


def summarize(rows, *, kind="daily"):
    groups = defaultdict(list)
    for row in rows:
        if row["kind"] == kind and row["scores"]:
            # Keep reconstructed controls separate from those bound at capture.
            methods = tuple(k for k in NAMES if k in row["scores"])
            version = row.get("methods", {}).get(PRIMARY, "")
            groups[row["lead"], row["status"], methods, version, row.get("control_basis", "")].append(row)
    summary = []
    for (lead, status, methods, version, control), group in sorted(groups.items()):
        for method in methods:
            parts = [r["scores"][method] for r in group]

            def total(key, parts=parts):
                return sum(Decimal(p[key]) for p in parts)

            energy, users = total("energy"), total("user_energy")
            daily_errors = [sum(Decimal(h["error_mwh"]) for h in p["hours"]) for p in parts]
            error = sum(daily_errors)

            def daily_rate(key, denominator):
                if denominator and all(key in part for part in parts):
                    return 100 * total(key) / denominator
                return None

            summary.append(
                dict(
                    lead=lead,
                    status=status,
                    days=len(parts),
                    methods=methods,
                    method=method,
                    **({"primary_version": version} if version else {}),
                    **({"control_basis": control} if control else {}),
                    wape=100 * total("absolute") / energy if energy else None,
                    user_wape=100 * total("gross") / users if users else None,
                    daily_wape=daily_rate("daily_absolute", energy),
                    daily_user_wape=daily_rate("daily_gross", users),
                    bias=100 * error / energy if energy else None,
                    **(dict(net_mwh=error, under_mwh=sum(-e for e in daily_errors if e < 0),
                            over_mwh=sum(e for e in daily_errors if e > 0), energy=energy,
                            roster_user_days=sum(r["roster"] for r in group),
                            forecast_user_days=sum(r["common"] for r in group),
                            scored_user_days=sum(r["covered"] for r in group))
                       if kind == "replay" and PRIMARY in methods else {}),
                    saved_mwh=total("saved"),
                    vs_priority_mwh=(
                        total("saved") - sum(Decimal(r["scores"]["priority"]["saved"]) for r in group)
                        if method == V3 else None
                    ),
                    wins=sum(Decimal(p["saved"]) > 0 for p in parts),
                    **{
                        k: sum(len(p[k]) for p in parts)
                        for k in ("over", "added", "resolved")
                    },
                )
            )
    return summary


def trial_row(conn, day, cutoff, *, score_at=None, diagnostics=False, primary=False, frozen=None, events=False,
              study_hospitality=False, focus=False, thermal=False, ablation=False, cold=False, behavior=False):
    if frozen is not None:
        if not primary or score_at is None:
            raise ValueError("仅主方案配对回测可使用定时留样")
        _check_scheduled_primary(frozen, day, (day - cutoff.date()).days, score_at)
    if primary:
        if any((diagnostics, study_hospitality, focus, thermal, ablation, cold, behavior)):
            raise ValueError("主方案回测不能混用旧版专项试验")
        if score_at is None:
            batch, window, profiles = _prepare_primary(conn, day, cutoff)
        else:
            batch = build_primary(conn, day, cutoff, paired=True, frozen=frozen)
    else:
        batch = build(conn, day, cutoff, study_hospitality=study_hospitality, focus=focus,
                      thermal=thermal, ablation=ablation, cold=cold, behavior=behavior)
    users, hourly, totals = forecast_totals(batch)
    row = {
        "day": day, "cutoff": cutoff, "lead": (day - cutoff.date()).days,
        "through": batch["load_through"],
        "gap": (day - date.fromisoformat(batch["load_through"])).days,
        "input_revision": batch["origin"]["input_revision"],
        **({"user_hourly_batches": batch["origin"]["user_hourly_batches"]}
           if batch["origin"].get("user_hourly_batches") else {}),
        "common": len(users), "roster": batch["members"], "totals": totals,
        "site_g": batch["site_g"], "methods": batch["methods"],
        "routes": Counter(v["mode"] for v in batch["layered"]["decisions"].values()),
    }
    if SIMPLE in batch["curves"]:
        row["changed_users"] = sorted(batch["simple_changes"])
    if reference := batch.get("plan", {}).get("january_reference"):
        row["january_reference"] = reference
    if score_at is None:
        if primary:
            review = _events(batch, window, profiles)
            row["event_review"] = hainan_events.summary(review)
            if events:
                row["event_details"] = review
        row.update(
            coverage={k: len(c) for k, c in batch["curves"].items()},
            zeroed=len(batch.get("zeroed", {})),
            month_absent=len(set(batch.get("month_absent", ()))),
            roster_rule=batch.get("roster_rule"),
            ml_zero=batch.get("ml_zero"),
            branch=batch.get("branch"),
            ml_frozen_at=batch.get("ml_frozen_at"),
            reference_dates=batch.get("reference_dates", []),
            manual_dates=batch.get("manual_dates", []),
            pool_dates=sorted({day for segment in batch.get("plan", {}).get("segments", [])
                               for day in segment["mean_weights"]}, reverse=True),
        )
        if "watch" in batch:
            row["watch"] = hainan_watch.evaluate(batch, {"hourly": hourly}, {})
        return dict(row, kind="preview", hourly=hourly)
    if focus:
        plan = hainan_diagnostics.focus_plan(conn, batch, row["lead"])
    source, actual, issues = similar_pairs.received_labels(
        conn, "hainan", day, score_at, batch["source"]["meter_scope"], users
    )
    scores = forward_scores.compare(batch["curves"], actual, issues, baseline=batch["baseline"])
    if primary:
        if frozen is not None:
            row["frozen_at"] = frozen["frozen_at"]
            row["control_basis"] = _control_basis(frozen)
        row["forecast_gaps"] = Counter(batch["missing"].values())
        row["actual_gaps"] = Counter(issues.values())
        for score in scores.values():
            score["net_mwh"] = sum(Decimal(h["error_mwh"]) for h in score["hours"])
    if focus:
        row["focus"] = hainan_diagnostics.focus_scores(
            plan, batch["curves"][V4], actual, scores[V4]["hours"] if scores else []
        )
        if scores:
            row["blocks"] = hainan_diagnostics.block_scores(
                batch["blocks"], batch["curves"][V4], actual, scores[V4]["hours"]
            )
    if behavior:
        row["behavior_groups"] = batch["behavior_groups"]
        if scores:
            row["behavior"] = hainan_ablation.score(batch["behavior"], batch["curves"][V4], actual)
    if ablation and scores:
        row["ablation"] = hainan_ablation.score(batch["ablation"], batch["curves"][V4], actual)
    if cold and scores:
        row["cold_info"] = batch["cold_info"]
        row["cold"] = hainan_diagnostics.trial_scores(
            batch["cold"], batch["curves"][V4], actual, scores[V4]["hours"], {}, individual=True
        )
    if thermal:
        row["thermal_missing"] = batch["thermal_missing"]
        if scores:
            row["thermal"] = hainan_diagnostics.trial_scores(
                batch["thermal"], batch["curves"][V4], actual, scores[V4]["hours"],
                hainan_hourly.RESPONSE_WINDOWS, individual=True,
            )
    if study_hospitality and scores:
        hours = scores[V4]["hours"]
        portfolio = [h["predicted_mwh"] for h in hours]
        observed = [h["actual_mwh"] for h in hours]
        for field, evaluate in (("hospitality", hospitality.evaluate),
                                ("industry_trial", hospitality.evaluate_industries)):
            row[field] = evaluate(batch[field], batch["curves"][V4], actual, portfolio, observed)
    if "watch" in batch:
        row["watch"] = hainan_watch.evaluate(batch, {"hourly": hourly, "scores": scores}, actual)
    if diagnostics and actual:
        row["effects"] = hainan_diagnostics.effects(batch, actual)
    status = "incomplete" if issues else "scored"
    if source.get("user_hourly_batch"):
        row["user_hourly_batch"] = source["user_hourly_batch"]
    return dict(row, kind="replay", revision=source["revision"], covered=len(actual),
                status=status if actual else "pending", scores=scores)


def publish_report_snapshot(root, preview, now):
    """Retain a preview as an immutable draft report, never as a validation sample."""
    if preview.get("kind") != "preview":
        raise ValueError("只有即时试算可以另存为日报快照")
    day = preview["day"] if isinstance(preview["day"], date) else date.fromisoformat(preview["day"])
    if now.date() >= day:
        raise ValueError("只能留存交付日前的预测日报快照")
    day_text = str(day)
    cutoff = preview["cutoff"] if isinstance(preview["cutoff"], str) else preview["cutoff"].isoformat()
    frozen = now.isoformat()
    identifiers = {
        method: "AF_hainan_" + fingerprint([
            "report-snapshot", model.PORTFOLIO, day_text, cutoff,
            preview["input_revision"], frozen, method, hours,
        ])
        for method, hours in preview["hourly"].items()
    }
    fields = (
        "day", "cutoff", "lead", "through", "gap", "input_revision", "common", "roster", "coverage",
        "totals", "hourly", "methods", "zeroed", "month_absent", "roster_rule", "ml_zero", "branch",
        "ml_frozen_at", "reference_dates", "manual_dates", "pool_dates",
    )
    row = {key: preview[key] for key in fields}
    for key in ("user_hourly_batches", "january_reference"):
        if preview.get(key):
            row[key] = preview[key]
    if PRIMARY in preview["methods"] and (brief := event_summary(preview)):
        row["event_review"] = brief
    row.update(day=day_text, cutoff=cutoff, kind="preview", frozen_at=frozen, primary=False, status="pending", scores={},
               algorithm_ids=identifiers)
    digest = fingerprint([model.VERSION, frozen, identifiers])
    archived = {
        "version": model.VERSION, "market": "hainan", "portfolio": model.PORTFOLIO,
        "names": dict(NAMES), "checked_at": frozen, "rows": [row],
    }
    path = root / "report-snapshots" / f"{digest}.json"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    forward_validation.publish(path, frozen_json(archived))
    return {"id": digest, "frozen_at": frozen}


def replay_cutoff(day, lead, *, split_clock=True, cutoff_time=None):
    clock = cutoff_time or (NOON if split_clock and lead == 1 else CLOCK)
    return datetime.combine(day - lead * DAY, clock, LOCAL)


def replay(conn, start, end, leads, now, *, diagnostics=False, cutoff_time=None, primary=False, frozen_only=False,
           study_hospitality=False, focus=False, thermal=False, ablation=False, cold=False, behavior=False):
    """Keep historical as-of reconstruction separate from verified pre-delivery samples."""
    if frozen_only and (not primary or cutoff_time is not None):
        raise ValueError("定时留样仅支持主方案原始截止时间")
    if cutoff_time is not None and cutoff_time.tzinfo is not None:
        raise ValueError("回测截止请使用北京时间，不带时区")
    if not start <= end < now.date():
        raise StudyInputError("回测需使用已结束的交付日，起始日不得晚于结束日")
    split_clock = primary or study_hospitality or focus or thermal or ablation or cold or behavior
    rows, missing = [], []
    day = start
    while day <= end:
        for lead in sorted(set(leads)):
            cutoff = replay_cutoff(day, lead, split_clock=split_clock, cutoff_time=cutoff_time)
            frozen = None
            if frozen_only:
                kind = "day_ahead" if lead == 1 else "daily"
                path = HOME / model.VERSION / kind / str(cutoff.date()) / f"{lead}.json.gz"
                if not path.is_file():
                    missing.append(dict(day=day, lead=lead, reason="无定时留样，不补算"))
                    continue
                frozen = load_frozen(path)
            try:
                rows.append(trial_row(conn, day, cutoff, score_at=now, diagnostics=diagnostics, primary=primary,
                                      frozen=frozen, study_hospitality=study_hospitality, focus=focus,
                                      thermal=thermal, ablation=ablation, cold=cold, behavior=behavior))
            except (NoReference, NoRosterBaseline, NoReceipt) as exc:
                missing.append({"day": day, "lead": lead, "reason": str(exc)})
        day += DAY
    summary = summarize(rows, kind="replay")
    fields = ("wape", "saved", "absolute", "gross", "daily_absolute", "daily_gross", "energy", "user_energy")
    if primary:
        fields += ("net_mwh",)
    for row in rows:
        row["scores"] = {
            k: {field: s[field] for field in fields}
            for k, s in row["scores"].items()
        }
    schedule = (cutoff_time or CLOCK).isoformat()
    if split_clock and cutoff_time is None:
        schedule = f"D+1 {NOON:%H:%M}, D+2..7 {CLOCK:%H:%M}"
    result = dict(kind="replay", checked_at=now, cutoff_time=schedule,
                  rows=rows, missing=missing, summary=summary)
    if primary:
        result.update(baseline="workbench", primary_version=hainan_behavior.VERSION,
                      input_basis="frozen_primary" if frozen_only else "as_of_cutoff")
    if study_hospitality:
        result["hospitality_metrics"] = hospitality.METRICS
        result["hospitality"] = hospitality.summarize(rows)
        parts = [r["hospitality"] for r in rows if r.get("hospitality")]
        labels = sorted({label for part in parts for label in part["levels"]})
        result["hospitality_levels"] = {label: hospitality.summarize(rows, label) for label in labels}
        result["industry_trial"] = hospitality.summarize(rows, field="industry_trial")
        for row in rows:
            if row.get("industry_trial"):
                row["industry_trial"].pop("user_losses")
        for part in parts:
            for score in (part, *part["levels"].values()):
                score.pop("user_losses")
    if focus:
        result["focus"] = hainan_diagnostics.focus_summary(rows)
        result["blocks"] = hainan_diagnostics.block_summary(rows)
        for row in rows:
            row.pop("blocks", None)
    if behavior:
        result["behavior"] = hainan_ablation.summarize(
            [{"lead": r["lead"], "ablation": r.pop("behavior")} for r in rows if "behavior" in r]
        )
    if ablation:
        result["ablation"] = hainan_ablation.summarize(rows)
        for row in rows:
            row.pop("ablation", None)
    if cold:
        result["cold"] = hainan_diagnostics.block_summary(rows, "cold")
        for row in rows:
            # Keep group results by delivery for event-level comparisons.
            scores = row.pop("cold", {})
            if scores:
                groups = {g: scores[g] for g in ("all", "commercial", "hospital") if g in scores}
                row["cold_daily"] = hainan_diagnostics.block_summary([dict(row, cold=groups)], "cold")
    if thermal:
        result["thermal"] = hainan_diagnostics.block_summary(rows, "thermal")
        for row in rows:
            row.pop("thermal", None)
    if diagnostics:
        result["diagnostics"] = hainan_diagnostics.summarize(rows)
        for row in rows:
            row.pop("effects", None)
    return result


def _amounts(totals):
    base, priority = (Decimal(totals[k]) for k in ("workbench", "priority"))
    prefix = f"{base:.3f}|{priority:.3f}"
    if V3 not in totals:
        return prefix + "|—|—|—"
    candidate = Decimal(totals[V3])
    layered_total = f"{Decimal(totals[V4]):.3f}" if V4 in totals else "—"
    return f"{prefix}|{candidate:.3f}|{candidate - priority:+.3f}|{layered_total}"


def markdown(data):
    lines = [
        "# 海南零售 · 日前与多日预测",
        "海南分层选日为当前主方案。历史批次按原算法复盘。",
        f"更新于 {data['checked_at']:%Y-%m-%d %H:%M}（北京时间）。电量按工作台口径以 MWh 显示，单位和时段仍待核定。",
        "V1 为工作台自动分时加权。V2 对历史周波动最大的两户混入 50% 星期与气温回归。"
        "V3 在 V2 上仅对样本户G试算减载修正，提前 4 至 7 天沿用 V2。"
        "V4 在 V1 上按户选择日总量和分时占比，保留样本户G减载规则。旧批次缺少的方案留空。研究留样不进入采用或申报。",
    ]
    if data["day_ahead_from"]:
        lines.append(f"从 {data['day_ahead_from']} 预测日起，日前使用 12:00 截止资料，须在 12:30 前冻结。"
                     "多日仍用 21:00 截止资料。此前的晚间日前批次仅保留原始记录，试运行单列。")
    for kind, label in (("day_ahead", "申报前日前留样"), ("daily", "21 时留样"), ("pilot", "试运行，单列")):
        rows = [r for r in data["rows"] if r["kind"] == kind]
        if not rows:
            continue
        cutoff = max(r["cutoff"] for r in rows)
        rows = [r for r in rows if r["cutoff"] == cutoff]
        current = [r for r in rows if PRIMARY in r["totals"]]
        if current:
            lines.extend([f"## {label} · 海南分层选日 · {cutoff}",
                          "|交付日|提前天数|实绩截至|预测户 / 名单|温敏调整户|状态调整户|日量 MWh|",
                          "|---|---:|---|---:|---:|---:|---:|"])
            for r in current:
                changed = r["adjusted"]
                lines.append(f"|{r['day']}|{r['lead']}|{r['through']}|{r['common']} / {r['roster']}|"
                             f"{changed.get('temperature', 0)}|{changed.get('state', 0)}|"
                             f"{Decimal(r['totals'][PRIMARY]):.3f}|")
            for r in current:
                if brief := r.get("event_review"):
                    lines += ["", f"**{r['day']} · {brief['title']}**", *("- " + s for s in brief["lines"])]
            lines += ["", "|小时|" + "".join(f"{r['day'][5:]}|" for r in current),
                      "|---:|" + "---:|" * len(current)]
            for h in range(24):
                lines.append(f"|{h:02}|" + "".join(f"{Decimal(r['hourly'][PRIMARY][h]):.3f}|" for r in current))
            rows = [r for r in rows if PRIMARY not in r["totals"]]
            if not rows:
                continue
        lines.extend(
            [
                f"## {label} · 截止 {datetime.fromisoformat(cutoff):%Y-%m-%d %H:%M:%S}",
                "|交付日|提前天数|实绩截至|预测户 / 名单|V2 调整户|V1|V2|V3|V3 − V2|V4|样本户G|V2 气温越界段 / 跨市户|",
                "|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---|---:|",
            ]
        )
        for r in rows:
            lines.append(
                f"|{r['day']}|{r['lead']}|{r['through']}|{r['common']} / {r['roster']}|"
                f"{r['adjusted']}|{_amounts(r['totals'])}|{r.get('site_g', {}).get('reason', '—')}|{r['risk']}|"
            )
        if len(rows) == 7:
            totals = {
                k: sum(Decimal(r["totals"][k]) for r in rows)
                for k in NAMES if all(k in r["totals"] for r in rows)
            }
            lines.append(f"|七天合计| | | | |{_amounts(totals)}| | |")
        columns = [(r, "priority") for r in rows]
        columns.extend((r, V4) for r in rows if V4 in r["hourly"])
        columns.extend((r, V3) for r in rows if r.get("site_g", {}).get("changed"))
        lines.extend(
            [
                "",
                "V2 每户每天四段气温，预报超出本户同段训练范围即标记。跨市户沿用单城气温。破折号表示原批次未记录风险标记。",
                "",
                "逐时电量列 V2 和已留样的 V4，V3 有调整时另列该日曲线。缺预测户不补零。",
                "",
                "|小时|" + "".join(f"{r['day'][5:]} {NAMES[k][:2]}|" for r, k in columns),
                "|---:|" + "---:|" * len(columns),
            ]
        )
        for h in range(24):
            lines.append(
                f"|{h:02}|"
                + "".join(f"{Decimal(r['hourly'][k][h]):.3f}|" for r, k in columns)
            )
    lines.extend(
        [
            "## 按提前量累计评分",
            "日前只统计申报前留样，多日统计晚间留样。实绩未齐按已到件共同户暂计。负偏差代表低估。超线按六小时 WAPE 大于 10% 统计。",
        ]
    )
    if not data["summary"]:
        lines.append("暂无可评分的正式留样。")
    else:
        lines.extend(
            [
                "",
                "|提前天数|实绩|同批方案|天数|方案|组合日量 WAPE|逐户日量 WAPE|组合分时 WAPE|逐户分时 WAPE|偏差率|较 V1 减少绝差 MWh|较 V2 减少绝差 MWh|超线段|新增 / 消除|",
                "|---:|---|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for s in data["summary"]:
            name = NAMES[s["method"]]
            cohort = "V1–V4及简化版" if SIMPLE in s["methods"] else f"V1–V{len(s['methods'])}"
            if s["method"] == PRIMARY:
                cohort = PRIMARY_LABELS[s["primary_version"]]
            saved = "—" if s["method"] == PRIMARY else f"{s['saved_mwh']:+.3f}"
            extra = s["vs_priority_mwh"]
            delta = f"{extra:+.3f}" if extra is not None else "—"
            state = "齐全" if s["status"] == "scored" else "暂计"
            rates = "|".join(
                f"{s[k]:.3f}%" if s[k] is not None else "—"
                for k in ("daily_wape", "daily_user_wape", "wape", "user_wape", "bias")
            )
            lines.append(
                f"|{s['lead']}|{state}|{cohort}|{s['days']}|{name}|{rates}|{saved}|"
                f"{delta}|{s['over']}|{s['added']} / {s['resolved']}|"
            )
    lines.extend(hainan_pair.markdown(data))
    lines.extend(hainan_cold_trial.markdown(data.get("cold_trials", [])))
    watched = [r for r in data["rows"] if r["kind"] == "day_ahead" and "watch" in r]
    if watched:
        lines.extend(hainan_watch.markdown(watched))
    if data["missing"]:
        lines.append("## 留样缺口")
        displayed = set()
        for item in data["missing"]:
            when = item.get("date") or f"{item['cutoff']} D+{item['lead']}"
            tags = "、".join(item.get("tags", []))
            lines.append(f"- {when}　{item.get('day', '')} {tags}　{item['reason']}")
            if (actual := item.get("actual_only")) and item["day"] not in displayed:
                displayed.add(item["day"])
                totals = {"海南组合": actual["portfolio"], **actual["users"]}
                detail = "，".join(f"{k} {Decimal(v):.3f}" for k, v in totals.items() if v is not None)
                lines.append(f"  - 仅观察实绩，不评分。复盘时交付名单已到 {actual['covered']}/{actual['members']} 户。{detail}")
    return (
        "\n".join(("\n" if ln.startswith("#") else "") + ln for ln in lines).strip()
        + "\n"
    )


def report(root, conn, now, first, day_ahead_from):
    latest = received_source("hainan", conn, now, forecast_scores=True)
    path = root / "report.json"
    previous = json.loads(path.read_text(encoding="utf-8"))["rows"] if path.exists() else []
    prior = {(r["kind"], r["day"], r["lead"]): r for r in previous}
    rows, missing = [], []
    for kind in ("pilot", "daily", "day_ahead"):
        for folder in sorted((root / kind).glob("*")):
            cutoff = datetime.fromisoformat((folder / "cutoff").read_text(encoding="utf-8"))
            clock = {"daily": CLOCK, "day_ahead": NOON}.get(kind)
            legacy = cutoff.date() < day_ahead_from
            if (str(cutoff.date()) != folder.name
                    or clock and cutoff != datetime.combine(cutoff.date(), clock, LOCAL)
                    or kind == "day_ahead" and legacy):
                raise ValueError("海南研究截止与留样目录不符")
            notes = folder / "missing.json"
            reasons = json.loads(notes.read_text(encoding="utf-8")) if notes.exists() else {}
            for lead in _leads(kind, legacy):
                batch_path = folder / f"{lead}.json.gz"
                if not batch_path.exists():
                    day = cutoff.date() + lead * DAY
                    missing.append(
                        {
                            "kind": kind,
                            "day": str(day),
                            "tags": hainan_events.gap_tags(day, cutoff),
                            "cutoff": str(cutoff),
                            "lead": lead,
                            "reason": reasons.get(str(lead), "未冻结"),
                        }
                    )
                    continue
                batch = load_frozen(batch_path)
                origin = batch["origin"]
                _check_capture(batch, kind, cutoff, lead, now)
                if {V3, V4, SIMPLE}.intersection(batch["curves"]) or "site_g" in batch:
                    _check_overlay(batch, lead)
                row = forward_scores._row(
                    root,
                    conn,
                    batch,
                    now,
                    latest,
                    prior.get((kind, origin["day"], lead)),
                )
                if "site_g" in batch:
                    row["site_g"] = batch["site_g"]
                if "watch" in batch:
                    actual = row.pop("watch_actual", {})
                    row["watch"] = hainan_watch.evaluate(batch, row, actual)
                    if SIMPLE in batch["curves"]:
                        row["pair"] = hainan_pair.compare(batch, actual)
                if PRIMARY in batch["curves"]:
                    row["adjusted"] = dict(Counter(batch["adjusted"].values()))
                    try:
                        events = _saved_events(batch_path, batch)
                        if events is not None:
                            row["event_review"] = hainan_events.summary(events)
                    except Exception as exc:
                        logger.warning("%s 事件清单未通过复核（%s）", row["day"], type(exc).__name__)
                        row["event_review"] = hainan_events.summary({"unavailable": True})
                    rows.append(row)
                    continue
                applied = [v for v in batch["evidence"].values() if "skip" not in v]
                row["adjusted"] = len(applied)
                row["risk"] = "—"
                if applied and all("outside_blocks" in v for v in applied):
                    outside = sum(len(v["outside_blocks"]) for v in applied)
                    multi = sum(v["city_count"] > 1 for v in applied)
                    row["risk"] = f"{outside} / {multi}"
                rows.append(row)
    d = first
    while d <= now.date():
        if d < now.date() and not (root / "daily" / str(d)).exists():
            missing.append({"kind": "daily", "date": str(d), "reason": "当晚未运行"})
        if (d >= day_ahead_from and now >= datetime.combine(d, DEADLINE, LOCAL)
                and not (root / "day_ahead" / str(d)).exists()):
            missing.append(dict(kind="day_ahead", date=str(d), day=str(d + DAY), lead=1,
                                tags=hainan_events.gap_tags(d + DAY, datetime.combine(d, NOON, LOCAL)),
                                reason="12:30 前未运行，日前不补冻"))
        d += DAY
    holidays = {}
    for gap in missing:
        if (gap["kind"] != "pilot" and "元旦假期" in gap.get("tags", [])
                and gap["day"] < str(now.date()) and gap["day"] <= str(latest.get("date_to", ""))):
            day = gap["day"]
            if day not in holidays:
                holidays[day] = hainan_watch.holiday_actuals(conn, date.fromisoformat(day), now, latest)
            gap["actual_only"] = holidays[day]
    data = {
        "version": model.VERSION,
        "market": "hainan",
        "portfolio": model.PORTFOLIO,
        "names": dict(NAMES),
        "checked_at": now,
        "first_day": first,
        "day_ahead_from": day_ahead_from,
        "rows": rows,
        "paired": hainan_pair.summarize(rows),
        "cold_trials": hainan_cold_trial.collect(root, conn, now, latest),
        "missing": missing,
        "summary": summarize(rows, kind="day_ahead") + summarize([r for r in rows if r["lead"] > 1]),
    }
    forward_validation.publish(path, frozen_json(data))
    forward_validation.publish(root / "海南滚动验证.md", markdown(data))
    print("海南研究", len(rows), "条留样，缺口", len(missing), "项")
    return data


def study_arguments(description):
    """Shared closed-day window for the standalone V4 comparisons."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("start", type=date.fromisoformat)
    parser.add_argument("end", type=date.fromisoformat)
    parser.add_argument("--leads", type=int, nargs="+", choices=LEADS, default=LEADS)
    args = parser.parse_args()
    now = datetime.now(LOCAL)
    if not args.start <= args.end < now.date():
        parser.error("需指定已结束的交付日区间")
    return args.start, args.end, now, sorted(set(args.leads))


def _print_events(row):
    if row.get("kind") == "preview":
        basis, users, total = "即时试算", row["common"], row["totals"][PRIMARY]
    else:
        basis, users, total = row["event_basis"], row["users"], row["total_mwh"]
    print(f"\n## {row['day']} · {basis} · 提前 {row['lead']} 天")
    print(f"资料截止 {row['cutoff']:%Y-%m-%d %H:%M}（北京），负荷至 {row['through']}。"
          f"预测 {users}/{row['roster']} 户，小计 {Decimal(total):,.3f} MWh。")
    if users < row["roster"]:
        print(f"缺预测 {row['roster'] - users} 户，未补零。")
    for line in hainan_events.details(row["event_details"]):
        print("- " + line)
    print("以上仅供复核。气象筛查不代替官方预警，停复产须核实通知、时段和保留负荷。原预测未调整。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--enable", action="store_true", help="启用随全量同步运行的海南独立研究"
    )
    parser.add_argument(
        "--publish-report", action="store_true",
        help="配合 --preview，将本次主方案试算另存为预测日报快照；不写入留样、采用或副本",
    )
    parser.add_argument(
        "--pilot", action="store_true", help="按当前截止另存试运行，排除在正式统计外"
    )
    trial = parser.add_mutually_exclusive_group()
    trial.add_argument("--score-only", action="store_true", help="仅复核和评分已有留样，不新增预测")
    trial.add_argument("--preview", type=date.fromisoformat, metavar="DATE",
                       help="按当前截止试算海南分层选日主方案")
    trial.add_argument("--replay", type=date.fromisoformat, nargs=2, metavar=("START", "END"),
                       help="按交付日区间只读回测。默认旧版对照、21 时截止，当前分层方案请加 --primary")
    trial.add_argument("--verify-primary", nargs="+", metavar="BATCH",
                       help="按原始逐户批次复核当前分层版本的定时留样，不读取交付实绩")
    parser.add_argument("--events", action="store_true",
                        help="配合 --preview 或 --verify-primary，在本机列出天气、大户工况和假期复核项")
    parser.add_argument("--primary", action="store_true",
                        help="配合 --replay，同源对比工作台与当前分层方案，默认日前 12 时、多日 21 时")
    parser.add_argument("--frozen-only", action="store_true",
                        help="配合 --replay --primary，仅对原定时留样复算并配对评分，缺批不补")
    parser.add_argument("--score-at", type=datetime.fromisoformat, metavar="TIMESTAMP",
                        help="仅回测，限定评分实绩可见时刻，须带时区，默认现在")
    parser.add_argument("--cutoff-time", type=time.fromisoformat, metavar="HH:MM",
                        help="仅用于回测，按北京时间截取资料，如日前申报前的 12:00")
    replay_flags = {
        "diagnostics": "回测时附加商业气温权重与工业减载损失对照，不写入预测",
        "behavior": "按历史用电行为重选参考日，仅回测，默认日前 12:00、多日 21:00",
        "ablation": "逐项移除选日与 V4 分层模块，仅回测，默认日前 12:00、多日 21:00",
        "cold": "仅回测商业与医院温敏户的低温调权，排除样本户B，默认日前 12:00、多日 21:00",
        "thermal": "回放样本户B及医院逐小时气温响应，仅用于研究",
        "focus": "只读回测样本户G远期减载、样本户A及其他重点户的分时占比，默认日前 12:00、多日 21:00",
        "hospitality": "回测住宿餐饮日量修正与分行业联合调整，默认日前 12:00、多日 21:00，保持 V4 分时占比",
    }
    for flag, description in replay_flags.items():
        parser.add_argument("--" + flag, action="store_true", help=description)
    parser.add_argument("--leads", nargs="+", type=int, choices=LEADS,
                        help="指定回测提前天数，默认 1 至 7 天")
    for flag, description in (
        ("--hourly", "只读试算重点户的市县分时温度和低温外推，指定用户编码和冻结批次路径"),
        ("--shift", "只读比较 28 天分时占比与户号结构变化修正"),
        ("--run-hours", "只读试算运行小时模型，样本户G参数固定，其他入选户另列恢复概率、星期和运行日电量模型"),
    ):
        trial.add_argument(flag, nargs=2, metavar=("USER", "BATCH"), help=description)
    parser.add_argument(
        "--ev-bands", action="store_true", help="配合 --shift，按普通充换电峰平谷时段比较两小时分配"
    )
    args = parser.parse_args()
    if args.score_only and (args.enable or args.pilot):
        parser.error("--score-only 不能与 --enable 或 --pilot 同用")
    if args.ev_bands and not args.shift:
        parser.error("--ev-bands 需要同时指定 --shift 用户编码 冻结批次")
    if args.publish_report and not args.preview:
        parser.error("--publish-report 需要同时指定 --preview DATE")
    if args.events and (not (args.preview or args.verify_primary) or args.publish_report):
        parser.error("--events 仅用于只读 --preview 或 --verify-primary，不能发布逐户明细")
    if args.cutoff_time is not None and (not args.replay or args.cutoff_time.tzinfo is not None):
        parser.error("--cutoff-time 仅用于 --replay，请填写北京时间，不带时区")
    if args.score_at is not None and (not args.replay or args.score_at.utcoffset() is None):
        parser.error("--score-at 仅用于 --replay，请填写带时区的实绩截止时间")
    if args.primary and any(getattr(args, key) for key in replay_flags):
        parser.error("--primary 不能混用旧版专项试验")
    if args.frozen_only and (not args.primary or not args.replay or args.cutoff_time is not None):
        parser.error("--frozen-only 需要 --replay --primary，不能另设 --cutoff-time")
    if not args.replay:
        for option in (*replay_flags, "leads", "primary"):
            if getattr(args, option):
                parser.error(f"--{option} 仅用于 --replay")
    if args.preview or args.replay or args.verify_primary or args.hourly or args.shift or args.run_hours:
        from . import hainan_shift

        if args.enable or args.pilot:
            parser.error("只读试算不能与留样操作一起使用")
        now = datetime.now(LOCAL)
        if args.score_at is not None:
            if args.score_at > now:
                parser.error("评分实绩截止时间尚未到达")
            now = args.score_at.astimezone(LOCAL)
        dsn = local_connection()
        if args.preview:
            require_synced(dsn, cutoff=now, through=args.preview)
        elif not args.replay and not args.verify_primary:
            user, path = args.hourly or args.shift or args.run_hours
            batch = load_frozen(path)
            delivery = date.fromisoformat(batch["origin"]["day"])
            if delivery >= now.date():
                require_synced(dsn, cutoff=datetime.fromisoformat(batch["origin"]["cutoff"]), through=delivery)
        with read_snapshot(dsn, "hainan") as conn:
            if args.verify_primary:
                verified = [verify_primary(conn, path, now, events=args.events) for path in args.verify_primary]
                if args.events:
                    for row in verified:
                        _print_events(row)
                else:
                    print(frozen_json(verified))
                return
            if args.preview:
                try:
                    preview = trial_row(conn, args.preview, now, primary=True, events=args.events)
                except (NoReference, NoRosterBaseline) as exc:
                    if not args.events:
                        raise
                    tags = "、".join(hainan_events.gap_tags(args.preview, now)) or "常规日"
                    parser.exit(1, f"{args.preview} · {tags}。{exc}。未生成预测，请人工核对名单、参考日及营业安排。\n")
                if args.events:
                    _print_events(preview)
                    return
                if args.publish_report:
                    preview["report_snapshot"] = publish_report_snapshot(
                        HOME / model.VERSION, preview, datetime.now(LOCAL),
                    )
                print(frozen_json(preview))
                return
            if args.replay:
                print(frozen_json(replay(conn, *args.replay, args.leads or LEADS, now,
                                   diagnostics=args.diagnostics, cutoff_time=args.cutoff_time,
                                   primary=args.primary, frozen_only=args.frozen_only,
                                   study_hospitality=args.hospitality, focus=args.focus,
                                   thermal=args.thermal, ablation=args.ablation, cold=args.cold,
                                   behavior=args.behavior)))
                return
            if args.run_hours:
                result = hainan_run_hours.compare(conn, batch, user)
            elif args.hourly:
                result = hainan_hourly.compare(conn, batch, user)
            else:
                result = hainan_shift.compare(conn, batch, user, ev_bands=args.ev_bands)
            print(frozen_json(result))
        return
    check_write_paths(ROOT)
    HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
    with exclusive_lock(HOME / ".lock"):
        now = datetime.now(LOCAL)
        config = HOME / "settings.json"
        if not config.exists():
            if not args.enable:
                parser.error("请先使用 --enable 启用海南研究")
            forward_validation.publish(
                config,
                frozen_json(
                    {
                        "version": model.VERSION,
                        "parameters": model.PARAMETERS,
                        "first_day": now.date(),
                    }
                ),
            )
        settings = json.loads(config.read_text(encoding="utf-8"))
        if (
            settings["version"] != model.VERSION
            or settings["parameters"] != model.PARAMETERS
        ):
            raise ValueError("海南研究定版参数不符")
        root = HOME / model.VERSION
        root.mkdir(exist_ok=True)
        if "day_ahead_from" not in settings and not args.score_only:
            settings["day_ahead_from"] = now.date().isoformat()
            forward_validation.publish(config, frozen_json(settings))
        switch = date.fromisoformat(settings.get("day_ahead_from", now.date().isoformat()))
        cutoff = datetime.combine(now.date(), CLOCK, LOCAL)
        failures = []
        dsn = local_connection()
        if not args.score_only:
            try:
                if args.pilot:
                    failures = capture(root, dsn, now, "pilot")
                elif NOON <= now.time() < DEADLINE:
                    failures = capture(root, dsn, datetime.combine(now.date(), NOON, LOCAL), "day_ahead")
                elif now >= cutoff:
                    failures = capture(root, dsn, cutoff, "daily")
            except RuntimeError as exc:
                # A blocked new delivery must not suppress settlement of prior days.
                failures.append(str(exc))
        with read_snapshot(dsn, "hainan") as conn:
            report(
                root,
                conn,
                datetime.now(LOCAL),
                date.fromisoformat(settings["first_day"]),
                switch,
            )
        if failures:
            raise RuntimeError(
                "海南研究留样部分失败，保留成功批次。" + "，".join(failures)
            )


if __name__ == "__main__":
    try:
        main()
    except StudyInputError as exc:
        raise SystemExit(str(exc)) from None
