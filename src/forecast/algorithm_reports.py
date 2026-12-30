"""Daily sheets from published forward-validation aggregates, independent of adoption."""

import csv
import io
import re
from decimal import Decimal

from ..amounts import display_mwh, exact_sum
from ..local_db import ROOT
from ..markets.registry import ENABLED_MARKETS
from ..modeling import hainan_forward_reports
from ..modeling.forward_reports import reports, report_ids
from . import candidates, report_narrative, report_notes, review
from .reference_weather import default_manual_basis
from .report_context import report_weather_days
from .report_csv import _text, write_weather_rows


def _lookup(algorithm_id):
    match = re.fullmatch(r"AF_(\w+)_[0-9a-f]{64}", algorithm_id)
    errors = []
    if match and match[1] in ENABLED_MARKETS:
        archives, errors = reports(ROOT / ".local/forecast-validation", match[1])
        for archive in archives:
            for row in archive["rows"]:
                for method, identifier in row.get("algorithm_ids", {}).items():
                    if identifier == algorithm_id:
                        return archive, row, method
    try:
        found = (hainan_forward_reports.lookup(ROOT / ".local/hainan-forward", algorithm_id)
                 if "hainan" in ENABLED_MARKETS else None)
    except (OSError, ValueError) as error:
        raise ValueError("V4 研究日报暂不可读，请检查海南研究汇总") from error
    if found is not None:
        return found
    if errors:
        raise ValueError("算法日报暂不可读，请检查前瞻验证汇总") from errors[0]
    raise candidates.VersionNotFound("未找到该算法留样，请重新选择交付日和批次")


def _note_key(identifier, kind, revision):
    return f"algorithm|{identifier}|{kind}|{revision or 'pending'}"


def note_key(identifier, kind, revision):
    _, row, _ = _lookup(identifier)
    expected = row.get("revision") if kind == "review" else None
    if revision != expected:
        raise report_notes.NoteChanged("算法日报结算修订已变化，请刷新后核对")
    return _note_key(identifier, kind, revision)


def _settled(row, method):
    score = row["scores"].get(method)
    if not score:
        return None
    points = score.get("hours", [])
    if [p["hour"] for p in points] != list(range(24)):
        raise ValueError("评分缺少逐时同户电量，无法核对该批次")
    accuracy = review.hourly_accuracy(points, True, "error_mwh")
    return {
        "hours": points, "users": row["covered"], "wape_pct": score["wape"],
        "total_forecast_mwh": exact_sum(p["predicted_mwh"] for p in points),
        "total_actual_mwh": exact_sum(p["actual_mwh"] for p in points),
        "total_error_mwh": exact_sum(p["error_mwh"] for p in points),
        "total_error_rate_pct": accuracy["daily_mean_error_rate_pct"],
        "rates": accuracy["hourly_error_rates_pct"], "bands": accuracy["hourly_bands"],
    }


def daily(dsn, identifier, kind, weather_basis=None):
    archive, row, method = _lookup(identifier)
    market, portfolio = archive["market"], archive["portfolio"]
    compare = kind == "review"
    revision = row.get("revision") if compare else None
    dates = {"similar": row["reference_dates"], "manual": row["manual_dates"],
             "workbench": row["pool_dates"], "pool": row["pool_dates"]}.get(method, [])
    snapshot = {"market": market, "portfolio": portfolio, "scope": "roster", "delivery_date": row["day"],
                "cutoff": row["cutoff"], "shared_reference_dates": dates,
                "params": {"weight_basis": default_manual_basis(market, portfolio, "roster")}}
    weather = report_weather_days(dsn, snapshot, comparison_basis=weather_basis,
                                  observed_at=row.get("available_at") if compare else None)
    methods = report_ids(row)
    # Even a bookmarked research sheet should not compare the algorithm with itself.
    selected = "workbench" if method == "pool" and method not in methods else method
    hours = row["hourly"][method]
    if len(hours) != 24 or any(v is None for v in hours) or exact_sum(hours) != row["totals"][method]:
        raise ValueError("算法分时预测与冻结小计不一致")
    report = {
        "report_type": kind, "algorithm_id": identifier, "method": method, "name": archive["names"][method],
        "method_version": row["methods"].get(method), "market": market, "portfolio": portfolio,
        "delivery_date": row["day"], "cutoff": row["cutoff"], "input_revision": row["input_revision"],
        "frozen_at": row["ml_frozen_at"] if method == "ml" else row["frozen_at"],
        "through": row["through"], "kind": row["kind"], "primary": row["primary"],
        "branch": row["branch"] if method == "ml" else None,
        "zeroed": row["zeroed"] if method == "workbench" else None,
        "ml_zero": row.get("ml_zero") if method == "ml" else None,
        "month_absent": row.get("month_absent", 0) if method != "manual" else None,
        "recent_zero": row["zeroed"] if method == "weekend_state" or (method != "manual" and "workbench" in methods) else None,
        "roster_rule": row.get("roster_rule") if method != "manual" else None,
        "common": row["common"], "roster": row["roster"], "coverage": row["coverage"][method],
        "forecast": hours, "total_mwh": row["totals"][method], "unit": "MWh",
        "peers": {} if compare else {
            k: {"name": archive["names"][k], "hours": row["hourly"][k], "total_mwh": row["totals"][k]}
            for k in methods if k != selected
        },
        "settlement_revision": revision, "status": row["status"] if compare else "frozen",
        "settled": _settled(row, method) if compare else None, "weather": weather,
        "note": report_notes.read(dsn, _note_key(identifier, kind, revision))["note"],
    }
    if archive.get("source") == "v4":
        report["source"] = "v4"
        if method == "weekend_state" and (brief := hainan_forward_reports.event_summary(row)):
            report["event_review"] = brief
    if row.get("user_hourly_batches"):
        report["user_hourly_batches"] = row["user_hourly_batches"]
    if compare and row.get("user_hourly_batch"):
        report["user_hourly_batch"] = row["user_hourly_batch"]
    report["note_model"] = (report_narrative.review_model(report) if compare
                            else report_narrative.forecast_model(report, algorithm=True))
    return report


def csv_text(report):
    stream = io.StringIO(newline="")
    out = csv.writer(stream)
    review_sheet = report["report_type"] == "review"
    origin = ("V4 研究试算（未采用）" if report.get("kind") == "preview" else "前瞻验证（未采用）")
    zero_label = "分时多日加权连续三天实绩全零户数"
    if report.get("method") == "weekend_state":
        origin = "海南即时预测" if report.get("kind") == "preview" else "海南定时预测"
        if review_sheet and report.get("kind") == "day_ahead" and report.get("report_status") == "algorithm_preview":
            origin = "海南午间 D+1 研究留样（未采用）"
            zero_label = "基础选样中连续三天实绩全零户数"
    out.writerow(["复盘日报" if review_sheet else "预测日报", origin, _text(report["name"]),
                  report["market"], _text(report["portfolio"]), report["delivery_date"], report["algorithm_id"]])
    out.writerow(["资料截止", report["cutoff"], "留样时间", report["frozen_at"], "输入修订", report["input_revision"],
                  "算法版本", report["method_version"], "机器学习分支", report["branch"]])
    out.writerow(["交付名单", report["roster"], "方法覆盖", report["coverage"], "同批可比户", report["common"]])
    if report.get("roster_rule"):
        out.writerow(["名单规则", report["roster_rule"], "交付月无实绩按零预测户数", report["month_absent"],
                      zero_label, report["recent_zero"]])
    if model := report.get("ml_zero"):
        out.writerow(["机器学习判定全零并按零预测户数", model["applied"], "回退原因", model["fallback"]])
        for band, counts in model["bands"].items():
            out.writerow(["连续全零天数", band, "本批户数", counts["users"], "历史户日", counts["samples"],
                          "交付日仍全零户日", counts["continued"]])
    settled = report["settled"]
    if review_sheet:
        out.writerow(["结算修订", report["settlement_revision"], "复盘户数", settled["users"] if settled else None,
                      "状态", {"pending":"待实绩", "incomplete":"实绩不全", "scored":"已评分"}[report["status"]]])
    peers = list(report["peers"].values())
    extra = (["同户预测 MWh", "同户实绩 MWh", "偏差 MWh", "偏差率 %"] if review_sheet
             else [_text(p["name"] + " MWh") for p in peers])
    out.writerow(["时段", "冻结预测 MWh", *extra])
    for h, value in enumerate(report["forecast"]):
        cells = [f"{h:02}:00", display_mwh(value)]
        if settled:
            point = settled["hours"][h]
            cells.extend(display_mwh(point[k]) for k in ("predicted_mwh", "actual_mwh", "error_mwh"))
            rate = settled["rates"][h]
            cells.append("-"+rate if rate is not None and Decimal(point["error_mwh"]) < 0 else rate)
        else:
            cells.extend([None] * len(extra) if review_sheet else [display_mwh(p["hours"][h]) for p in peers])
        out.writerow(cells)
    total = ["全天", display_mwh(report["total_mwh"])]
    if settled:
        total.extend(display_mwh(settled[k]) for k in ("total_forecast_mwh", "total_actual_mwh", "total_error_mwh"))
        total.append(settled["total_error_rate_pct"])
    else:
        total.extend([None] * len(extra) if review_sheet else [display_mwh(p["total_mwh"]) for p in peers])
    out.writerow(total)
    if settled:
        out.writerow(["全天偏差率取 24 段绝对偏差率均值", "组合 WAPE %", settled["wape_pct"]])
    out.writerow(["复盘分析" if review_sheet else "预测说明", _text(report["note"] or "")])
    weather = report["weather"]
    rows = [("交付日预报", weather["target"])]
    if review_sheet:
        rows.append(("格点实况", weather["observed"]))
    rows.extend((r["date"], r["weather"]) for r in weather["references"])
    write_weather_rows(out, rows, weather["retrospective_weight_at"])
    return stream.getvalue()
