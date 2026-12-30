"""Render frozen forecast and settlement reports for spreadsheet readers."""

import csv
import io

from ..amounts import display_mwh
from .amounts import forecast_totals
from .reference_segments import format_segment_dates, format_segment_span


def _text(value):
    """Keep operator-entered labels and notes literal when Excel opens the CSV."""
    text = str(value)
    if text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r", "\n")):
        return "'" + text
    return text


def write_weather_selection(writer, report):
    weather = report.get("weather_selection")
    if weather is None:
        return
    writer.writerow(["交付日型", _text(report["day_type"]) if report.get("day_type") else None])
    writer.writerow(["全组共用参考日", "、".join(weather["selected_dates"])])
    writer.writerow(["气象选样状态", weather["status"], _text(weather["reason"]) if weather.get("reason") else None])
    writer.writerow(["气象版本", weather.get("weather_version")])
    if target := weather.get("target"):
        writer.writerow(["目标日天气预报批次", target["source_version"], target["available_at"]])
    for day in weather.get("ranked_days", []):
        if day["selected"]:
            writer.writerow(["入选天气实况", day["date"], "气象距离", day["distance"], day["source_version"]])
    if weights := weather.get("weights"):
        basis = "公开各市用电量（试算）" if weights.get("basis") == "published_city_consumption" else "组合最近完整实绩"
        writer.writerow(["城市权重口径", basis])
        if weights.get("source"):
            writer.writerow(["城市权重来源", _text(weights["source"]), weights.get("version")])
        if weights.get("source_url"):
            writer.writerow(["权重来源网址", _text(weights["source_url"])])
        if weights.get("observation_date"):
            writer.writerow(["权重实绩日期", weights["observation_date"]])
        for city, value in sorted((weights.get("cities") or {}).items()):
            writer.writerow(["城市权重原值", _text((weights.get("city_names") or {}).get(city, city)),
                             display_mwh(value) if weights.get("unit") in {"MWh", "亿千瓦时"} else value, weights.get("unit")])


def _user_reference_text(user):
    segments = user.get("reference_segments")
    text = format_segment_dates(segments) if segments else "、".join(user["reference_dates"])
    if user.get("zeroed"):
        return f"按零预测（{user.get('zero_basis') or '交易员确认'}） {text}"
    if ref := user.get("january_reference"):
        return " · ".join(s for s in (ref["basis"], text) if s)
    return text


def write_reference_selection(writer, report):
    if "reference_basis" in report:
        if segments := report.get("reference_segments"):
            for segment in segments:
                writer.writerow(["分段参考日", format_segment_span(segment), "、".join(segment["reference_dates"])])
        else:
            writer.writerow(["人工选择的参考日", "、".join(report["shared_reference_dates"])])
        if report["reference_basis"]:
            writer.writerow(["选日说明", _text(report["reference_basis"])])
    else:
        write_weather_selection(writer, report)
    evidence = report.get("reference_weather") or {}
    if stopped := evidence.get("shutdown_users"):
        writer.writerow(["天气加权剔除停产户", len(stopped), *map(_text, stopped)])
        weights = evidence["weights"]
        writer.writerow(["停产调整后城市权重", weights.get("version"), weights.get("observation_date"),
                         _text(evidence.get("weight_gap") or "")])


def adoption_label(report):
    if report["mode"] != "trial":
        return "正式采用"
    selection = report.get("reference_weather") or report.get("weather_selection") or {}
    if (selection.get("weights") or {}).get("basis") == "published_city_consumption":
        return "公开权重试算"
    return "历史试算"


def write_report_context(writer, context):
    previous = context["previous_month"]
    writer.writerow([])
    writer.writerow(["日型", context["day_type"], "比较范围", context["coverage_basis"]])
    writer.writerow(["上月同型日", "、".join(previous["dates"]), "未到件同型日", "、".join(previous["missing_dates"])])
    writer.writerow(["比较曲线", "日期或月份", "日型", "可比户数", "冻结户数", "日电量（MWh）",
                     *(f"{hour:02}:00" for hour in range(24)), "缺项说明"])
    writer.writerow(["同范围模型", "", context["day_type"], context["covered_users"], context["expected_users"],
                     display_mwh(context["comparable_forecast_total_mwh"]), *map(display_mwh, context["comparable_forecast_hours"]), None])
    for name, day in [("上月同型日均值", previous), *(("参考日", d) for d in context["reference_days"])]:
        writer.writerow([name, day.get("date") or day.get("month"), day["day_type"], day["covered_users"],
                         day["expected_users"], display_mwh(day["total_mwh"]), *map(display_mwh, day["hours"]), day.get("reason")])
    weather_rows = [("交付日", context.get("weather")), *((d["date"], d.get("weather")) for d in context["reference_days"])]
    write_weather_rows(writer, weather_rows, context.get("retrospective_weight_at"))


def write_weather_rows(writer, weather_rows, retrospective_weight_at=None):
    writer.writerow([])
    if retrospective_weight_at:
        writer.writerow(["按截止后城市权重回算", "权重可用时间", retrospective_weight_at])
    writer.writerow(["天气日期", "体感温度（℃）", "气温（℃）", "日降水量（mm）", "日辐射量（MJ/m²）", "湿度（%）",
                     "平均短波辐射（W/m²）", "天气来源", "来源版本", "资料可用时间", "城市权重口径", "权重版本", "天气缺项",
                     "起报时间", "可用时间依据", "历史补录时间", "来源网址"])
    for day, weather in weather_rows:
        if not weather:
            writer.writerow([day, *([None] * 11), "缺少可核验的归档批次或可用时间", None, None, None, None])
        else:
            writer.writerow([day, weather.get("apparent_temperature_c"), weather.get("temperature_c"),
                             weather.get("precipitation_mm"), weather.get("radiation_mj_m2"),
                             weather.get("relative_humidity_pct"), weather.get("shortwave_radiation_w_m2"),
                             _text(weather["source"]) if weather.get("source") else None,
                             _text(weather["source_version"]) if weather.get("source_version") else None,
                             weather.get("available_at"), weather.get("weight_basis"), weather.get("weight_version"),
                             _text(weather["reason"]) if weather.get("reason") else None,
                             weather.get("issued_at"), weather.get("availability_basis"), weather.get("retrieved_at"),
                             weather.get("source_url")])


def _write_metadata(writer, report, extra_fields):
    common_fields = (
        ("market", "市场"), ("portfolio", "组合"), ("delivery_date", "交付日"), ("unit", "单位"),
        ("candidate_id", "候选版本"), ("roster_version", "冻结范围版本"), ("expected_users", "冻结用户数"),
        ("cutoff", "预测资料截止时间"), ("method", "预测方法"), ("forecast_settlement_revision", "预测输入结算修订"),
        ("adoption_id", "采用版本"), ("actor", "确认人"), ("confirmed_at", "确认时间"),
    )
    for field, title in (*common_fields, *extra_fields):
        value = report[field]
        writer.writerow([title, _text(value) if value is not None else None])
    source = report["forecast_input"]
    writer.writerow(["预测输入结算快照", _text(source["snapshot_id"]) if source.get("snapshot_id") else None])
    writer.writerow(["范围性质", "代理名单"])
    write_reference_selection(writer, report)


def candidate_csv_text(report):
    summary = report["summary"]
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(["预测日报", "候选模型稿"])
    writer.writerow(["预测说明", _text(report.get("note") or "")])
    _write_metadata(writer, report, (("generated_at", "生成时间"),))
    if "reference_basis" not in report:
        writer.writerow(["参考日依据", _text(report["calendar_basis"]) if report["calendar_basis"] else None])
        writer.writerow(["参考日窗口", "、".join(report["reference_window_dates"] or [])])
    writer.writerow([])
    writer.writerow(["时段起", "时段止", "应有户段", "模型覆盖户段", "模型缺口户段",
                     "完整模型量", "模型已覆盖小计", "采用量"])
    for h in report["hours"]:
        writer.writerow([h["interval_start"], h["interval_end"], report["expected_users"], h["model_count"],
                         h["missing"], *(display_mwh(h[k]) for k in ("model_mwh", "model_subtotal_mwh", "adopted_mwh"))])
    writer.writerow(["全日合计", "", summary["expected_cells"], summary["model_cells"], summary["missing_cells"],
                     *(display_mwh(summary[k]) for k in ("model_mwh", "model_subtotal_mwh", "adopted_mwh"))])
    writer.writerow([])
    writer.writerow(["冻结用户", "计量范围", "模型覆盖时段数", "合格参考日"])
    for user in report["reference_samples"]:
        writer.writerow([_text(user["user_code"]), _text(user["meter_scope"]),
                         user["model_hours"], _user_reference_text(user)])
    writer.writerow([])
    writer.writerow(["模型缺口户号", "缺口时段起", "原因"])
    starts = {h["hour"]: h["interval_start"] for h in report["hours"]}
    for gap in report["model_gaps"]:
        writer.writerow([_text(gap["user_code"]), "、".join(starts[h] for h in gap["missing_model_hours"]),
                         _text(gap["reason"]) if gap["reason"] else None])
    write_report_context(writer, report["report_context"])
    return buffer.getvalue()


_STATUS_NAMES = {"complete": "全部到件", "partial": "部分到件", "no_data": "暂无有效实绩"}

# These columns have the same measurement scope at hourly and daily grain.
_REVIEW_AMOUNTS = (
    ("arrived_mwh", "已到账实绩小计"), ("actual_mwh", "全组实绩"), ("adopted_mwh", "全组采用量"),
    ("adopted_error_mwh", "全组采用偏差"), ("group_delta_mwh", "组合未分摊调整量"),
    ("comparable_actual_mwh", "可比分户实绩"), ("comparable_user_mwh", "可比分户调整后小计"),
    ("comparable_error_mwh", "可比分户偏差"), ("model_comparable_actual_mwh", "模型可比实绩"),
    ("comparable_model_mwh", "可比模型量"), ("model_error_mwh", "模型偏差"),
    ("model_comparable_user_mwh", "模型可比户段的分户调整后小计"),
    ("user_improvement_mwh", "分户调整绝对误差改善量"), ("group_improvement_mwh", "组合调整绝对误差改善量"),
)


def focus_csv_text(report):
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["复盘日报", report["market"], report["delivery_date"], "MWh"])
    writer.writerow(["复盘说明", _text(report.get("note") or "")])
    writer.writerow(["预测版本", report["adoption_id"] or report["candidate_id"], "结算修订", report["settlement_revision"]])
    if report.get("reference_segments"):
        write_reference_selection(writer, report)
    _write_file_comparison(writer, report)
    writer.writerow(["可比户数", report["comparable_users"], "分时偏差阈值（%）", report["threshold_pct"], "最多列示户数", report["limit"]])
    writer.writerow(["异常重点用户", "户号", "异常时段起", "分户预测", "结算实绩", "偏差（预测减实绩）"])
    for row in report["users"]:
        writer.writerow([_text(row["user_name"]), _text(row["user_code"]), f"{row['hour']:02d}:00",
                         *(display_mwh(row[k]) for k in ("forecast_mwh", "actual_mwh", "error_mwh"))])
    if any(row["edits"] for row in report["users"]):
        writer.writerow(["重点用户调整依据", "异常时段起", "模型量", "调整方式", "调整值", "已记录的理由", "依据来源"])
        for row in report["users"]:
            for edit in row["edits"]:
                writer.writerow([_text(row["user_code"]), f"{row['hour']:02d}:00", display_mwh(row["model_mwh"]),
                                 "补估" if edit["kind"] == "estimate" else "用户目标值", display_mwh(edit["value"]),
                                 _text(edit["reason"]), _text(edit["source"])])
    for day in report["curve"]["reference_days"]:
        writer.writerow(["参考日 " + day["date"], *map(display_mwh, day["hours"]), day["reason"], display_mwh(day["total_mwh"])])
    weather = report["weather"]
    writer.writerow(["格点实况资料截止", weather["observed_cutoff"], "城市权重口径", weather["weight_basis"]])
    weather_rows = [("交付日预报", weather["target"]), ("交付日格点实况", weather["observed"]),
                    *((row["date"], row["weather"]) for row in weather["references"])]
    write_weather_rows(writer, weather_rows, weather.get("retrospective_weight_at"))
    return output.getvalue()


def _write_file_comparison(writer, report):
    curve, participants = report["curve"], report["participants"]
    scoped = report.get("actual_scope") == "portfolio"
    writer.writerow(["业务盘", _text(report["portfolio"]), "实绩范围", "本盘冻结名单" if scoped else "结算文件全量"])
    writer.writerow(["预计户数", participants["forecast_users"], "有全天预测量户数", participants["forecast_complete_users"],
                     "本盘到件户数" if scoped else "结算文件户数", participants["settlement_users"], "两边均有户数", participants["shared_users"]])
    if scoped or participants["settlement_users"] is not None:
        for key, label in (("only_forecast", "仅预测名单"), ("only_settlement", "仅结算文件")):
            if scoped and key == "only_settlement":
                continue
            rows = participants[key]
            writer.writerow([label, len(rows), "已知电量（MWh）", display_mwh(participants[key + "_mwh"])])
            for row in rows:
                writer.writerow([label, _text(row["user_code"]), "有量时段", row["hours"], "MWh", display_mwh(row["mwh"])])
    writer.writerow([])
    writer.writerow(["分时曲线（MWh）", *(f"{hour:02d}:00" for hour in range(24)), "口径或缺项", "全天"])
    for key, label, note in (("forecast", "采用预测" if report["adoption_id"] else "原版模型预测", "预测日报的冻结电量"),
                             ("actual", "结算实绩", ("本盘冻结名单" if scoped else "本修订文件全部用户") + "，缺段列已到账小计"),
                             ("error", "偏差（预测减实绩）", "全天偏差 = 全天预测 − 全天实绩")):
        writer.writerow([label, *map(display_mwh, curve[key]), note, display_mwh(curve[f"total_{key}_mwh"])])
    if any(value is not None for value in curve["provisional_error"]) or curve["provisional_total_error_mwh"] is not None:
        writer.writerow(["暂计偏差（预测减已到实绩小计）", *map(display_mwh, curve["provisional_error"]),
                         "仅列实绩未齐时的差额，不计入考核", display_mwh(curve["provisional_total_error_mwh"])])
        writer.writerow(["暂计分时绝对偏差率（%）", *curve["provisional_error_rates_pct"],
                         "全天取完整段和暂计段共 24 段的绝对偏差率均值，不计入考核", curve["provisional_total_error_rate_pct"]])
    writer.writerow(["分时结算有量户数", *curve["actual_users"]])
    accuracy = curve["accuracy"]
    writer.writerow(["分时绝对误差率（%）", *accuracy["hourly_error_rates_pct"], "全天为 24 个分时绝对偏差率的算术平均",
                     curve["total_error_rate_pct"]])
    band_labels = {"within_5": "≤5%", "within_10": ">5% 且 ≤10%", "over_10": ">10%"}
    writer.writerow(["误差区间", *(band_labels.get(band) for band in accuracy["hourly_bands"])])
    writer.writerow(["分时平均绝对偏差（MWh）", display_mwh(accuracy["mean_absolute_error_mwh"]), "有效电量偏差数", accuracy["error_hours"]])
    writer.writerow(["分时平均绝对偏差率（%）", accuracy["mean_error_rate_pct"], "有效误差率数", accuracy["eligible_hours"]])


def review_csv_text(report: dict) -> str:
    audit = report["frozen_scope"]
    summary = audit["summary"]
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    candidate = report["report_status"] == "candidate_preview"
    writer.writerow(["复盘日报", "候选模型试算（未采用）" if candidate else adoption_label(report)])
    _write_metadata(writer, report, (
        ("adjustment_revision", "调整修订"), ("review_id", "复盘版本"),
        ("settlement_revision", "复盘结算修订"), ("snapshot_id", "复盘结算快照"),
        ("available_at", "结算资料可用时间"), ("availability_basis", "可用时间依据"),
        ("interval_semantics", "时段口径"), ("semantics_version", "时段口径版本"), ("display_timezone", "显示时区"),
        ("source_timezone_status", "来源时区状态"),
    ))
    writer.writerow(["到件状态", _STATUS_NAMES[report["status"]]])
    _write_file_comparison(writer, report)
    writer.writerow(["复盘说明", _text(report.get("note") or "")])
    writer.writerow(["偏差口径", "预测减实绩，正值为高估，负值为低估。"])
    accuracy = report["curve"]["accuracy"]
    writer.writerow(["误差率口径", "分时偏差率 = |预测 − 实绩| ÷ |实绩| × 100%。全天偏差率取 24 个分时偏差率的算术平均，缺段或任一段实绩为零时留空。"])
    writer.writerow(["可评价时段", accuracy["eligible_hours"], "±5%以内时段", accuracy["within_5_hours"],
                     "±10%以内时段", accuracy["within_10_hours"]])
    writer.writerow(["±5%命中率（%）", accuracy["within_5_pct"], "±10%命中率（%）", accuracy["within_10_pct"]])
    writer.writerow(["分户诊断", "以下按冻结名单核对同户调整与误差"])
    writer.writerow(["冻结范围完整时段", summary["complete_hours"], "应有时段", summary["expected_hours"]])
    writer.writerow(["冻结范围缺失户段", summary["missing_cells"]])
    if candidate:
        _write_candidate_comparison(writer, {**audit, "comparison": report["comparison"]})
    else:
        _write_adopted_comparison(writer, {**audit, "largest_comparable_error_hour": report["largest_comparable_error_hour"]})
    _write_attribution(writer, report)
    writer.writerow([])
    writer.writerow(["时段起", "缺少有效实绩的冻结户号"])
    for point in audit["hours"]:
        if point["missing_users"]:
            writer.writerow([point["interval_start"], _text("、".join(point["missing_users"]))])
    writer.writerow(["范围外到件户数", len(report["outside_scope_users"])])
    for code in report["outside_scope_users"]:
        writer.writerow(["范围外到件户号", _text(code)])
    write_report_context(writer, report["report_context"])
    return buffer.getvalue()


def _write_attribution(writer, report):
    writer.writerow([])
    writer.writerow(["时段偏差归因（MWh）", "低估与高估按全部可比户汇总，主要贡献各列前三户"])
    writer.writerow(["时段起", "可比户", "排除户", "低估户", "低估合计", "高估户", "高估合计",
                     "可比户人工改量", "分户净偏差", "未分摊组合调整", "同口径最终偏差"])
    for hour, entry in zip(report["hours"], report["error_attribution"], strict=True):
        writer.writerow([hour["interval_start"], entry["paired_users"], entry["excluded_users"], entry["under_users"],
                         display_mwh(entry["under_mwh"]), entry["over_users"], *(display_mwh(entry[k]) for k in
                         ("over_mwh", "user_adjustment_mwh", "user_error_mwh", "group_delta_mwh", "error_mwh"))])
    writer.writerow(["时段起", "主要贡献户", "冻结模型", "分户预测", "结算实绩", "偏差", "参考日期"])
    for hour, entry in zip(report["hours"], report["error_attribution"], strict=True):
        for row in entry["contributors"]:
            writer.writerow([hour["interval_start"], _text(row["user_code"]),
                             *(display_mwh(row[k]) for k in ("model_mwh", "forecast_mwh", "actual_mwh", "error_mwh")),
                             "、".join(row["reference_dates"])])
    writer.writerow(["时段起", "调整对象", "类型", "调整值", "调整修订", "记录的理由", "依据来源"])
    kinds = {"group_delta": "组合增减", "estimate": "分户补估", "user_target": "分户目标值"}
    for hour, entry in zip(report["hours"], report["error_attribution"], strict=True):
        for edit in entry["group_edits"] + entry["user_edits"]:
            writer.writerow([hour["interval_start"], _text(edit.get("user_code") or edit.get("adjustment_key")),
                             kinds[edit["kind"]], display_mwh(edit["value"]), edit["revision"], _text(edit["reason"]),
                             _text(edit["source"])])


def _write_candidate_comparison(writer, report):
    comparison, summary = report["comparison"], report["summary"]
    accuracy = comparison["accuracy"]
    writer.writerow(["固定可比范围", "冻结范围内，候选模型和本修订结算实绩均有完整 24 段的同一批用户。"])
    writer.writerow(["固定可比户数", comparison["covered_users"], "冻结户数", comparison["expected_users"]])
    writer.writerow(["固定可比户号", _text("、".join(comparison["user_codes"]))])
    writer.writerow([])
    writer.writerow(["时段起", "时段止", "应到户段", "已到户段", "冻结范围实绩", "可比模型预测",
                     "可比实绩", "模型偏差", "绝对误差率（%）"])
    for actual, pair, rate in zip(report["hours"], comparison["hours"], accuracy["hourly_error_rates_pct"], strict=True):
        writer.writerow([actual["interval_start"], actual["interval_end"], actual["expected_users"], actual["arrived_users"],
                         display_mwh(actual["actual_mwh"]), *(display_mwh(pair[k]) for k in
                         ("forecast_mwh", "actual_mwh", "error_mwh")), rate])
    writer.writerow(["全日合计", "", summary["expected_cells"], summary["arrived_cells"], display_mwh(summary["actual_mwh"]),
                     *(display_mwh(comparison[k]) for k in ("forecast_mwh", "actual_mwh", "error_mwh")),
                     accuracy["daily_mean_error_rate_pct"]])


def _write_adopted_comparison(writer, report):
    accuracy, summary = report["accuracy"], report["summary"]
    writer.writerow(["改善量口径", "调整前的绝对误差减调整后的绝对误差。"])
    for key, metric, name in (
        ("largest_absolute_error_hour", "adopted_error_mwh", "到齐时段中全组绝对偏差最大的时段"),
        ("largest_comparable_error_hour", "comparable_error_mwh", "可比分户绝对偏差最大的时段"),
    ):
        peak = report[key]
        writer.writerow([name, peak["interval_start"] if peak else None,
                         "该段有符号偏差", display_mwh(peak[metric]) if peak else None])
    writer.writerow([])
    writer.writerow(["时段起", "时段止", "应到户段", "已到户段", "分户可比户段", "模型可比户段",
                     *(title for _, title in _REVIEW_AMOUNTS), "绝对误差率（%）"])
    for point, rate in zip(report["hours"], accuracy["hourly_error_rates_pct"], strict=True):
        writer.writerow([point["interval_start"], point["interval_end"], point["expected_users"], point["arrived_users"],
                         point["comparable_cells"], point["model_comparable_cells"],
                         *(display_mwh(point[key]) for key, _ in _REVIEW_AMOUNTS), rate])
    writer.writerow(["全日合计", "", summary["expected_cells"], summary["arrived_cells"], summary["comparable_cells"],
                     summary["model_comparable_cells"], *(display_mwh(summary[key]) for key, _ in _REVIEW_AMOUNTS),
                     accuracy["daily_mean_error_rate_pct"]])

def adopted_csv_text(report, context):
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["预测日报", adoption_label(report)])
    writer.writerow(["预测说明", _text(report.get("note") or "")])
    for key, label in (
        ("market", "市场"), ("portfolio", "组合"), ("delivery_date", "交付日"), ("adoption_id", "采用版本"),
        ("candidate_id", "候选版本"), ("roster_version", "冻结范围版本"), ("revision", "调整修订"),
        ("settlement_revision", "预测输入结算修订"), ("cutoff", "资料截止时间"), ("method", "预测方法"),
        ("actor", "确认人"), ("confirmed_at", "确认时间"),
    ):
        writer.writerow([label, _text(report[key])])
    writer.writerow(["范围性质", "代理名单"])
    writer.writerow(["冻结户数", len(report["users"])])
    writer.writerow(["单位", report["unit"]])
    write_reference_selection(writer, report)
    writer.writerow([])
    columns = {"model_mwh": "完整模型量", "model_subtotal_mwh": "模型已覆盖小计", "estimate_mwh": "补估量",
               "user_delta_mwh": "用户调整量", "user_mwh": "分户调整后小计", "group_delta_mwh": "组合未分摊调整量",
               "adopted_mwh": "采用量"}
    writer.writerow(["时段起", "时段止", *columns.values()])
    hours = report["hours"]
    for hour in hours:
        writer.writerow([hour["interval_start"], hour["interval_end"], *(display_mwh(hour[k]) for k in columns)])
    summary = forecast_totals(hours)
    writer.writerow(["全日合计", "", *(display_mwh(summary[k]) for k in columns)])
    writer.writerow([])
    writer.writerow(["调整修订", "操作人", "操作时间", "用户或组合", "时段起", "调整方式", "本次输入量", "理由", "依据"])
    kind_labels = {"estimate": "缺口补估", "user_target": "调整后目标", "group_delta": "组合增减"}
    for edit in report["adjustments"]:
        actor = [edit["revision"], _text(edit["actor"]), edit["edited_at"]]
        evidence = [_text(edit["reason"]), _text(edit["source"])]
        if shutdown := edit.get("shutdown"):
            for code in shutdown["user_codes"]:
                writer.writerow([*actor, _text(code), "交付日全天", "停产剔除" if shutdown["stopped"] else "恢复预测",
                                 "0" if shutdown["stopped"] else None, *evidence])
        for item in edit["items"]:
            writer.writerow([*actor, _text(item.get("user_code") or "全组合"), hours[item["hour"]]["interval_start"],
                             kind_labels[item["kind"]], display_mwh(item["value"]), *evidence])
    writer.writerow([])
    writer.writerow(["冻结用户", "计量范围", "有模型的时段数", "已补估时段数", "合格参考日"])
    for user in report["users"]:
        writer.writerow([_text(user["user_code"]), _text(user["meter_scope"]), sum(v is not None for v in user["values"]),
                         sum(v is not None for v in user["estimates"]), _user_reference_text(user)])
    write_report_context(writer, context)
    return output.getvalue()
