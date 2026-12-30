"""Publish a reviewed Hainan sheet or an archive pair. No forecast or adoption writes."""

from collections import Counter
from contextlib import nullcontext
from datetime import date, datetime
from math import isclose, isfinite
from pathlib import Path
from tempfile import TemporaryDirectory

from psycopg.conninfo import make_conninfo

from . import daily, daily_archive, daily_forecasts
from .daily_archive import DeliveryError
from .forecast import report_narrative as narrative, report_notes
from .markets import LOCAL
from .forecast.daily_reports import sheet_values
from .modeling import similar_convergence as pool
from .runtime import READ_ONLY, ROOT, check_write_paths, exclusive_lock, save_json
from .versions import fingerprint

HOME = ROOT / ".local/daily-reports"
SECTIONS = {"forecast": narrative._FORECAST_SECTIONS, "review": narrative._REVIEW_SECTIONS}
TITLES = {"forecast": "预测日报", "review": "复盘日报"}
LAYOUT = "daily-v6"


def _sections(kind, text):
    if not isinstance(text, str) or len(text) > 4000 or any(ord(c) < 32 and c != "\n" for c in text):
        raise DeliveryError("日报文案格式无效")
    if text and text == text.strip() and len(text) <= 800 and "【" not in text:
        if kind == "review" and "\n" in text:
            first, rest = text.split("\n", 1)
            return [dict(label="全天表现", text=first), dict(label="偏差定位", text=rest)]
        return [dict(label="全天表现" if kind == "review" else "预测思路", text=text)]
    # Archived two- and four-section approvals keep their exact wording.
    labels = SECTIONS[kind][:2] if text.count("\n【") == 1 else SECTIONS[kind]
    rows, parsed, _ = narrative._saved_sections(
        text, [dict(label=label, draft="") for _, label in labels])
    if not parsed or not all(r["text"].strip() for r in rows) or narrative.serialize_note(rows) != text:
        raise DeliveryError("请提交一段完整分析或保留原有的完整分栏文案")
    return [dict(label=r["label"], text=r["text"]) for r in rows]


def make_draft(archive, texts, previous=None):
    if not isinstance(texts, dict) or texts.keys() != SECTIONS.keys():
        raise DeliveryError("需同时提交预测分析和复盘分析")
    articles = {}
    for kind, text in texts.items():
        _sections(kind, text)
        key = fingerprint([archive, kind, text])
        old = previous["articles"][kind] if previous and previous["archive"] == archive else {}
        same = (old.get("id"), old.get("text")) == (key, text)
        articles[kind] = dict(id=key, text=text, confirmed_at=old.get("confirmed_at") if same else None)
    return dict(archive=archive, articles=articles)


def _validate(draft):
    articles = draft["articles"]
    original = make_draft(draft["archive"], {key: row["text"] for key, row in articles.items()}, draft)
    if draft != original:
        raise DeliveryError("文案或版本与确认记录不符")
    for row in articles.values():
        report_notes.check_confirmation(row["confirmed_at"])


def confirm(draft, ids):
    """The agent supplies only IDs explicitly accepted by the user after showing full text."""
    _validate(draft)
    articles = draft["articles"]
    if not isinstance(ids, dict) or not ids or any(
            key not in articles or articles[key]["id"] != value for key, value in ids.items()):
        raise DeliveryError("文案版本已变化或未指定确认项")
    stamp = datetime.now(LOCAL).isoformat()
    for key in ids:
        if not articles[key]["confirmed_at"]:
            articles[key]["confirmed_at"] = stamp


def ready(draft):
    _validate(draft)
    return all(row["confirmed_at"] for row in draft["articles"].values())


def _sources(folder):
    manifest = daily_archive.validate(folder)
    target = manifest["target"]
    if (target["market"] != "hainan" or target["portfolio"] != daily.HAINAN_PORTFOLIO
            or not all(k + ".csv" in manifest["files"] for k in SECTIONS)):
        raise DeliveryError("请指定同时含海南预测日报和复盘日报的本机归档")
    return target


def _reference_usage(samples):
    """Count a household once per date. Only segmented households enter the average weight."""
    users, hours = Counter(), Counter()
    weighted = 0
    for plans, fallback in samples:
        if not any(plans):
            users.update(set(fallback))
            continue
        if len(plans) != len(pool.SEGMENTS) or not all(plans):
            raise DeliveryError("参考日分时权重不完整")
        for plan in plans:
            weights = [float(v) for v in plan.values()]
            if not all(isfinite(v) and v >= 0 for v in weights) or not isclose(sum(weights), 1):
                raise DeliveryError("参考日分时权重异常")
        dates = set()
        for i, (start, end) in enumerate(pool.SEGMENTS):
            for h in range(start, end):
                sources = pool.hour_plans(plans, i, h)
                for plan in sources:
                    for day, weight in plan.items():
                        if float(weight) > 0:
                            dates.add(day)
                            hours[day] += float(weight) / len(sources)
        users.update(dates)
        weighted += 1
    return dict(users=dict(users), weighted_users=weighted,
                weights={day: value / (weighted * 24) for day, value in hours.items()})


def _review_usage(report, arrival):
    if report.get("method") != "workbench" or report.get("method_version") != pool.VERSION:
        return None
    batch, common = daily_forecasts._algorithm_batch(report)
    scored = {u["user_code"] for u in arrival["users"] if u["status"] in ("complete", "zero")} & common
    if len(scored) != report["settled"]["users"]:
        raise DeliveryError("参考日与复盘范围不一致")
    samples = []
    for code in sorted(scored - set(batch["zeroed"]) - set(batch["month_absent"])):
        if code in batch.get("january_references", {}) or code not in batch["details"]:
            return None
        plans = batch["details"][code][pool.PRIMARY]
        dates = batch["reference_dates"]
        fills = batch["sample_fallbacks"].get(code)
        if not any(plans) and fills:
            # A partial replacement does not identify which shared date survived.
            if len(fills) != len(dates):
                return None
            dates = fills
        samples.append((plans, dates))
    return _reference_usage(samples)


def _reports(folder, target):
    dsn = make_conninfo(daily.hainan_connection(), options="-c default_transaction_read_only=on")
    result = daily.recheck(dsn, folder, source_root=ROOT)
    if result["status"] == "failed" or result["errors"]:
        raise DeliveryError("归档复验失败")
    forecast = daily_forecasts.day_ahead(
        dsn, market=target["market"], portfolio=target["portfolio"],
        delivery_date=date.fromisoformat(target["delivery_date"]), cutoff=datetime.fromisoformat(target["cutoff"]),
        candidate_id=target["candidate_id"])
    reports = {}
    arrival = daily_archive.read(folder, "arrival.json")
    for kind, (report, text) in (
        ("forecast", daily_forecasts.forecast_report(dsn, forecast)),
        ("review", daily.frozen_review(dsn, target, arrival)),
    ):
        archived = (folder / (kind + ".csv")).read_bytes()
        if (kind == "forecast" and forecast["market"] == "hainan"
                and (forecast.get("reference_source") or {}).get("origin", {}).get("user_hourly_batches")
                and archived != text.lstrip("\ufeff").encode("utf-8-sig")):
            report, text = daily_forecasts.legacy_comparison(dsn, forecast, report)
        if archived != text.lstrip("\ufeff").encode("utf-8-sig"):
            raise DeliveryError("日报内容与原归档不一致，停止出图")
        reports[kind] = report
    if forecast["method"] == pool.VERSION:
        reports["forecast"]["reference_usage"] = _reference_usage(
            (u.get("reference_weights", ()), u["reference_dates"]) for u in forecast["users"]
            if not u.get("gap") and not u.get("zeroed"))
    reports["review"]["reference_usage"] = _review_usage(reports["review"], arrival)
    # An individual fallback need not be present in the group-level weather export.
    weather = reports["review"]["weather"]["references"]
    usage = reports["review"]["reference_usage"]
    if usage:
        missing = usage["users"].keys() - {r["date"] for r in weather}
        weather.extend(dict(date=d, weather=None) for d in sorted(missing, reverse=True))
    return reports


def _filename(kind, day, preview):
    return f"海南{TITLES[kind]}_{day}{'_待审预览' if preview else ''}.png"


def _sheet(report):
    actual = None
    if report["report_type"] == "forecast":
        forecast = [h["model_subtotal_mwh"] for h in report["hours"]]
        summary = report["summary"]
        source = f"预测名单 {report['expected_users']} 户。"
        if summary["model_cells"] != summary["expected_cells"]:
            source += "覆盖不全，仅列已有预测小计。"
    elif report.get("algorithm_id"):
        settled = report["settled"]
        forecast = [h["predicted_mwh"] for h in settled["hours"]]
        actual = [h["actual_mwh"] for h in settled["hours"]]
        source = f"算法留样，{settled['users']} 户可比，名单 {report['roster']} 户。"
    else:
        curve, users = report["curve"], report["participants"]
        forecast, actual = curve["forecast"], curve["actual"]
        source = f"预测 {users['forecast_users']} 户，完整实绩 {users['settlement_complete_users']} 户。"
    return dict(kind=report["report_type"], portfolio=report["portfolio"], date=report["delivery_date"],
                source=source, **sheet_values(report["market"], forecast, actual))


def _render(directory, reports, draft, *, preview=False):
    if not ready(draft) and not preview:
        raise DeliveryError("两篇原文尚未全部确认，不能出图")
    from .report_image import render
    _validate(draft)
    for kind in SECTIONS:
        report = reports[kind]
        if report["market"] != "hainan" or report["report_type"] != kind:
            raise DeliveryError("日报与确认记录不符")
        sections = _sections(kind, draft["articles"][kind]["text"])
        path = directory / _filename(kind, report["delivery_date"], preview)
        render(path, _sheet(report), report, sections, TITLES[kind], preview=preview)


def _publish(home, folder, target, draft, *, preview=False):
    if not ready(draft) and not preview:
        raise DeliveryError("两篇原文尚未全部确认，不能出图")

    def paint(staging):
        _render(staging, _reports(folder, target), draft, preview=preview)
        _sources(folder)

    expected = {_filename("forecast", target["delivery_date"], preview),
                _filename("review", target["review_date"], preview)}
    return _images(home, draft, preview, expected, paint)


def _images(home, draft, preview, expected, paint):
    """Publish atomically under the caller's lock. A changed file is never overwritten."""
    dest = home / (("preview-" if preview else "") + fingerprint([LAYOUT, draft])[:20])
    daily_archive.check_directory(dest)
    if not dest.exists():
        with TemporaryDirectory(dir=home) as tmp:
            staging = Path(tmp)
            paint(staging)
            files = daily_archive.hashes(staging)
            if files.keys() != expected:
                raise DeliveryError("日报图片不全")
            save_json(staging / "manifest.json", dict(draft=draft, files=files))
            staging.rename(dest)
    record = daily_archive.read(dest, "manifest.json")
    files = daily_archive.hashes(dest)
    if record != dict(draft=draft, files=files) or files.keys() != expected:
        raise DeliveryError("图片或确认记录变化，拒绝覆盖")
    return [str(dest / name) for name in sorted(files)]


def board_review(day, portfolio, expected, *, preview):
    """A single Hainan board review has its own data, article, and approval."""
    from .forecast import board_reports
    from .report_image import render

    def current():
        sheet = board_reports.read("hainan", "review", day, portfolio)
        if sheet["expected"] != expected:
            raise report_notes.NoteChanged("数据或文案已有更新")
        return sheet

    check_write_paths(board_reports.ROOT)
    home = board_reports.HOME
    daily_archive.check_directory(home)
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    with exclusive_lock(home / ".lock"):
        sheet = current()
        if not preview and not sheet["confirmed_at"]:
            return dict(status="blocked", errors=["board_confirmation_required"])
        name = _filename("review", day, preview)
        stamp = dict(basis="board", date=str(day), expected=expected, confirmed_at=sheet["confirmed_at"])

        def paint(staging):
            sections = [dict(label="复盘分析", text=sheet["text"])]
            render(staging / name, sheet, {}, sections, TITLES["review"], preview=preview)
            current()  # The upstream original may change independently of the article lock.

        directory = home / "hainan" / "images"
        daily_archive.check_directory(directory)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        paths = _images(directory, stamp, preview, {name}, paint)
        return dict(status="ok", **stamp, **{"preview_png" if preview else "png": paths})


def run(action, archive, data=None):
    check_write_paths(ROOT)
    if not archive or Path(archive).name != archive or archive in (".", ".."):
        raise DeliveryError("须指定单个归档目录名")
    folder = daily.hainan_output() / archive
    target = _sources(folder)
    home = HOME / archive
    daily_archive.check_directory(home)
    if action == "draft":
        home.mkdir(parents=True, mode=0o700, exist_ok=True)
    path = home / "analysis.json"
    if action != "draft" and not path.exists():
        raise DeliveryError("尚无待审文案")
    # save_json atomically replaces the whole draft. A read-only status check needs no lock file.
    reading = action == "status" and READ_ONLY.get()
    with nullcontext() if reading else exclusive_lock(home / "analysis.lock"):
        draft = daily_archive.read(home, path.name) if path.exists() else None
        if draft is not None:
            _validate(draft)
            if draft["archive"] != archive:
                raise DeliveryError("文案指向其他归档")
        if action == "draft":
            draft = make_draft(archive, data, draft)
            save_json(path, draft)
        elif action == "confirm":
            confirm(draft, data)
            save_json(path, draft)
        elif action not in ("status", "render", "preview"):
            raise DeliveryError("操作无效")
        pending = [k for k, item in draft["articles"].items() if not item["confirmed_at"]]
        result = dict(**draft, pending=pending)
        if action == "preview":
            result["preview_png"] = _publish(home, folder, target, draft, preview=True)
        elif action == "render" or (action == "confirm" and not pending):
            result["png"] = _publish(home, folder, target, draft)
        return result
