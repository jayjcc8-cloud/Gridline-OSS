"""Local Hainan adoption. A preview pins the whole decision, never the agent or its conversation."""

from datetime import date, datetime, timedelta
import json
import os
import subprocess
from tempfile import TemporaryDirectory

from . import daily, daily_archive, daily_forecasts, daily_verify
from .forecast import decisions
from .markets import LOCAL
from .runtime import ROOT
from .versions import fingerprint

ACTOR = "Gridline 本机用户"
MODE = {"trial": "保存试算", "official": "正式采用"}


def proposal(dsn, day):
    """A gap outside the candidate branch must neither promote a trial nor suppress it."""
    items = {p["product"]: p for p in day["products"]}
    if (not day["archive"] or not day["candidate_id"] or day["status"] == "failed"
            or any(items[k]["readiness"] != "ready" or items[k]["verification"] not in ("verified", "gaps")
                   for k in ("day_ahead", "forecast"))):
        return None
    state = decisions.draft(dsn, day["candidate_id"])
    now = datetime.now(LOCAL)
    if (state["market"] != "hainan" or state["portfolio"] != daily.HAINAN_PORTFOLIO
            or state["delivery_date"] != day["delivery_date"] or state["candidate_id"] != day["candidate_id"]
            or datetime.fromisoformat(state["cutoff"]) != datetime.fromisoformat(day["cutoff"])
            or state["mode"] not in MODE or len(state["hours"]) != 24 or state["total_mwh"] is None
            or decisions.confirmation_issues(state, now)
            or decisions.delivery_started(state, now)):
        return None
    if state["mode"] == "official" and (day["forecast_trial"] is not False or items["day_ahead"]["status"] != "verified"):
        return None
    current = state["current_adoption_id"]
    previous = decisions.read_adoption(dsn, current) if current else None
    if previous and (previous["candidate_id"], previous["revision"]) == (state["candidate_id"], state["revision"]):
        return None
    return dict(archive=day["archive"], day=day["delivery_date"], cutoff=day["cutoff"], mode=state["mode"],
                candidate=state["candidate_id"], revision=state["revision"], current=current,
                previous=previous["total_mwh"] if previous else None, total=state["total_mwh"],
                hours=[h["adopted_mwh"] for h in state["hours"]], users=len(state["users"]),
                reasons=decisions.trial_reasons(state))


def describe(offer):
    old = f"当前同类版本 {daily._mwh(offer['previous'])} MWh" if offer["current"] else "当前无同类确认记录"
    details = "。".join(offer["reasons"])
    return (f"海南零售 {offer['day']} · {MODE[offer['mode']]}\n"
            f"{daily._mwh(offer['total'])} MWh，{offer['users']} 户，24 小时。{old}。\n"
            f"候选 {offer['candidate'][:13]}，草稿修订 {offer['revision']}。{details}\n"
            "确认后写入本机记录并生成对应日报，不申报、不外发。")


def publish_report(dsn, directory, offer, adoption_id):
    snapshot = daily_forecasts.day_ahead(dsn, market="hainan", portfolio=daily.HAINAN_PORTFOLIO,
                                         delivery_date=date.fromisoformat(offer["day"]),
                                         cutoff=datetime.fromisoformat(offer["cutoff"]), adoption_id=adoption_id)
    if (snapshot["candidate_id"] != offer["candidate"] or snapshot["revision"] != offer["revision"]
            or snapshot["mode"] != offer["mode"] or snapshot["total_mwh"] != offer["total"]
            or [h["adopted_mwh"] for h in snapshot["hours"]] != offer["hours"]):
        raise daily.DeliveryError("确认记录与预览不一致")
    daily_archive.check_directory(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / f"{adoption_id}.csv"
    if path.is_symlink():
        raise daily.DeliveryError("日报路径无效")
    if not path.exists():
        _, text = daily_forecasts.forecast_report(dsn, snapshot)
        with TemporaryDirectory(dir=directory) as tmp:
            staged = directory / tmp / path.name
            daily._write(staged, text)
            staged.chmod(0o600)
            daily_verify._forecast_csv(staged, snapshot)
            try:
                os.link(staged, path)
            except FileExistsError:
                pass  # Concurrent retries must verify the winner below.
    daily_verify._forecast_csv(path, snapshot)
    return path


def human_choice(offer):
    """The local operator can decline. Never infer consent from stdin, a token or a chat message."""
    label = MODE[offer["mode"]]
    hours = "24 段 MWh（从 00 时起）\n" + "\n".join(
        "   ".join(daily._mwh(v) for v in offer["hours"][i:i+6]) for i in range(0, 24, 6))
    message = json.dumps(describe(offer) + "\n" + hours)
    # Pass the text through stdin, keeping business numbers out of process arguments.
    script = f"""const app = Application.currentApplication()
app.includeStandardAdditions = true
const choice = {json.dumps(label)}
app.displayDialog({message}, {{withTitle: "Gridline", buttons: ["取消", choice], defaultButton: "取消",
                              givingUpAfter: 180}}).buttonReturned === choice"""
    result = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-"], input=script,
                            text=True, capture_output=True, timeout=190, check=True)
    return result.stdout.strip() == "true"


def preview(dsn):
    day = datetime.now(LOCAL).date() + timedelta(days=1)
    offer = proposal(dsn, daily.recheck_hainan(day))
    if not offer:
        return dict(status="blocked", errors=["no_eligible_candidate"])
    return dict(status="preview", offer=offer, preview_id=fingerprint(offer))


def confirm(dsn, record):
    if (not isinstance(record, dict) or record.get("command") != "adoption" or record.get("schema_version") != 1
            or record.get("status") != "preview"
            or not isinstance(record.get("offer"), dict) or fingerprint(record["offer"]) != record.get("preview_id")):
        return dict(status="blocked", errors=["invalid_preview"])
    offer = record["offer"]
    request = "gridline-" + record["preview_id"]
    candidate = offer["candidate"]
    # A lost response, report failure or restart reuses the exact database receipt.
    snapshot = decisions.by_request(dsn, candidate, request)
    if snapshot is None:
        if preview(dsn).get("preview_id") != record["preview_id"]:
            return dict(status="blocked", errors=["stale_preview"])
        if not human_choice(offer):
            return dict(status="cancelled")
        if preview(dsn).get("preview_id") != record["preview_id"]:
            return dict(status="blocked", errors=["stale_preview"])
        try:
            snapshot = decisions.confirm(dsn, candidate, expected_revision=offer["revision"],
                                         expected_current=offer["current"], actor=ACTOR,
                                         request_id=request, require_before_delivery=True)
        except decisions.ConfirmationExpired:
            return dict(status="blocked", errors=["delivery_started"])
        except decisions.Conflict:
            return dict(status="blocked", errors=["stale_preview"])
        except Exception:
            return dict(status="failed", errors=["write_outcome_unknown"])
    identifier = snapshot["adoption_id"]
    try:
        report = publish_report(dsn, ROOT / ".local/daily-reports/adoptions", offer, identifier)
    except Exception:
        return dict(status="incomplete", adoption_id=identifier, errors=["report_pending_retry_same_preview"])
    return dict(status="recorded", adoption_id=identifier, mode=offer["mode"], report=str(report))
