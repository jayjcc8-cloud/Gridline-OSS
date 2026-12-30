"""Human-readable CSV views of frozen daily JSON products. No live data reads."""

import csv
from datetime import date, timedelta
from decimal import Decimal
from itertools import zip_longest
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from .amounts import exact_sum


HOURS = list(range(24))
LABELS = {
    "complete": "完整", "zero": "实测全零", "partial": "未齐或待核", "absent": "未到件",
    "scope": "计量口径待核", "no_data": "整批未到", "missing_hours": "缺小时", "daily_check": "日总量待核",
    "invalid": "无效", "negative": "负值", "high": "偏高", "low": "偏低",
    "unavailable": "不可用", "inconsistent": "批次不一致", "compared": "已比对", "no_common_users": "无共同户",
}
LEDGER_LABELS = {**LABELS, "no_data": "本机库无该日可比批次"}


def _cell(value):
    """Protect text fields from spreadsheet formulas, retaining signed decimal readings."""
    if value is None:
        return ""
    text = format(value, "f") if isinstance(value, Decimal) else str(value)
    if re.fullmatch(r"-[0-9]+(?:\.[0-9]+)?", text):
        return text
    if text.startswith(("\t", "\r", "\n")) or re.match(r"^[\s\ufeff\x00-\x1f]*[=+@＝＋＠－-]", text):
        return "'" + text
    return text


def _hours(item):
    if [h["hour"] for h in item["hours"]] != HOURS:
        raise ValueError("小时必须依次为 0 至 23")
    return item["hours"]


def _curve(values):
    if len(values) != 24:
        raise ValueError("逐户曲线必须包含 24 个小时")
    return values


def _flags(item):
    return "、".join(LABELS.get(flag, flag) for flag in item["flags"])


def _actual_header(data):
    yield ["结算实绩", "试算" if data["trial"] else "正式", "到件状态", LABELS[data["summary"]["status"]],
           "名单版本", data["roster_version"], "名单追溯", {True: "是", False: "否", None: ""}[data["roster_retrospective"]],
           "结算快照", data["snapshot_id"], "实绩可用时间", data["available_at"], "时间依据", data["availability_basis"]]


def _arrival(data):
    yield from _actual_header(data)
    s = data["summary"]
    yield ["应到户", "已到户", "完整户", "全零户", "未到户", "口径待核户", "缺失户时", "盘外户", "已到小计", "全盘总量"]
    yield [s[k] for k in ("expected_users", "received_users", "complete_users", "zero_users", "missing_users",
                          "scope_users", "missing_hours", "excluded_users", "observed_mwh", "total_mwh")]
    yield ["小时", *HOURS]
    yield ["已到户数", *(h["users"] for h in _hours(data))]
    yield ["已到小计", *(h["mwh"] for h in data["hours"])]
    ledger = data["ledger"]
    yield ["平台台账（仅比对）", LEDGER_LABELS[ledger["status"]], "批次", ledger.get("batch_id"),
           "盘内到件户", ledger.get("received_users"),
           "可比户", ledger.get("compared_users"), "差异户", ledger.get("different_users"),
           "差异户时", ledger.get("different_hours")]
    missing = set(ledger.get("missing", []))
    differences = {r["user_code"]: r["hours"] for r in ledger.get("differences", [])}
    yield ["用户编号", "结算状态", "待核原因", "缺失小时", "台账缺户或差异小时", *HOURS]
    for u in data["users"]:
        code = u["user_code"]
        diff = "台账缺户" if code in missing else "、".join(map(str, differences.get(code, [])))
        yield [code, LABELS[u["status"]], u["issue"], "、".join(map(str, u["missing_hours"])), diff,
               *_curve(u["values"])]
    for code in data["excluded"]:
        yield ["盘外排除", code]
    checks = data["meter_checks"]
    yield ["收到计量点", checks["received_points"], "读数异常计量点", checks["flagged_points"]]
    yield ["结算原件 SHA256", "盘内计量点", "已确认", "未确认", "其他或未知"]
    for receipt in checks["sources"]:
        yield [receipt[k] for k in ("sha256", "received_points", "confirmed_points", "unconfirmed_points", "unknown_points")]
    if checks["exceptions"]:
        yield ["用户编号", "计量点异常", "已到小时数", "所报日量", "分时小计", "来源行", "原件 SHA256"]
        for point in checks["exceptions"]:
            yield [point["user_code"], _flags(point), point["received_hours"], point["reported_mwh"],
                   point["observed_mwh"], point["source_row"], point["source_sha256"]]


def _anomalies(data):
    yield from _actual_header(data)
    s = data["summary"]
    yield ["标记户", s["flagged_users"], "完整可比户", s["compared_users"], "所需参考日", data["reference_days"],
           "参考不足户", s["insufficient_reference_users"]]
    yield ["用户编号", "结算状态", "异常标记", "参考日", "可比小时数", "实绩日量", "参考日均量", "实绩减参考",
           "绝对偏差率（%）", "可比小时绝对差之和"]
    for u in data["users"]:
        yield [u["user_code"], LABELS[u["status"]], _flags(u), "、".join(u["reference_dates"]), u["compared_hours"],
               u["current_mwh"], u["reference_mwh"], u["difference_mwh"], u["deviation_pct"],
               u["hourly_absolute_difference_mwh"]]
    yield ["用户编号", "逐小时对比", *HOURS]
    for u in data["users"]:
        hours = _hours(u)
        for name, key in (("实绩", "current_mwh"), ("参考均值", "reference_mwh"), ("实绩减参考", "difference_mwh")):
            yield [u["user_code"], name, *(h[key] for h in hours)]
    focus = data.get("focus")
    if not focus:
        return
    peak = focus["peak_hour"]
    yield ["重点监测", "日量和组合逐时变化仅统计完整可比户，均为实绩减各户参考均值。各项按变化绝对值列前三户。"]
    yield ["完整可比户", focus["compared_users"], "同户日量变化", focus["difference_mwh"],
           "组合变化最大小时", peak, "该小时变化", focus["peak_difference_mwh"]]
    yield ["曲线移位量", "在共同有效小时内将参考曲线缩放至实绩小计，取各小时绝对差之和的一半。缺段户仅反映可比时段。"]
    yield ["关注项", "排名", "用户编号", "可比小时数", "日量变化", "曲线移位量", "该户变化最大小时", "该小时变化",
           "该户形状变化最大小时", "该小时形状差", "对组合最大变化小时的贡献", "参考日",
           *data.get("recent_dates", ()), "前三日连续实测全零"]
    users = {u["user_code"]: u for u in data["users"]}
    for key, label in (("daily", "日量变化"), ("shape", "曲线移位"), ("peak_users", "组合重点小时贡献")):
        for rank, code in enumerate(focus[key], 1):
            user = users[code]
            contribution = (user["hours"][peak]["difference_mwh"]
                            if peak is not None and user["difference_mwh"] is not None else None)
            yield [label, rank, code, user["compared_hours"], user["difference_mwh"], user["shape_mwh"],
                   user["peak_hour"], user["peak_difference_mwh"], user["shape_peak_hour"],
                   user["shape_peak_difference_mwh"], contribution, "、".join(user["reference_dates"]),
                   *user.get("recent_mwh", ()), {True: "是", False: "否", None: ""}[user.get("recent_zero")]]
    if weather := data.get("weather"):
        yield ["天气参照", "海南 18 个市县驻地等权格点实况，试算", "截止", weather["cutoff"],
               "权重版本", weather["weight_version"]]
        yield ["日期", "天气状态", "日均气温（℃）", "日降水（mm）", "来源版本", "可用时间"]
        for day in weather["days"]:
            status = {"available": "可用", "partial": "不全", "missing": "缺失"}[day["status"]]
            yield [day["date"], status, day["temperature_c"], day["precipitation_mm"],
                   day["source_version"], day["available_at"]]


def _forecast_users(days):
    yield ["交割日", "用户编号", "口径", "模型缺口", "参考日", "调整或按零依据", "完整日量", *HOURS]
    for day in days:
        for u in day["users"]:
            values = _curve(u.get("final", u["values"]))
            change = u.get("adjustment") or u.get("shutdown") or {}
            basis = "采用逐户值" if day.get("adoption_id") else "调整后" if "final" in u else "模型"
            yield [day.get("date") or day["delivery_date"], u["user_code"], basis,
                   u.get("gap"), "、".join(u["reference_dates"]),
                   change.get("reason") or u.get("zero_basis") or u.get("january_reference", {}).get("basis"),
                   exact_sum(values) if None not in values else None, *values]


def forecast_ledger_rows(data):
    """List only the ledger batches pinned by this forecast or each individual period day."""
    period = "days" in data
    header = ["预测输入台账", "实绩日期", "批次", "用途"]
    rows = []
    for item in data["days"] if period else [data]:
        source = item if period else item.get("reference_source", {}).get("origin", {})
        for day, batch in sorted(source.get("user_hourly_batches", {}).items()):
            try:
                canonical = date.fromisoformat(day).isoformat()
            except (TypeError, ValueError) as exc:
                raise ValueError("预测输入台账实绩日期无效") from exc
            if day != canonical or type(batch) is not int or batch <= 0:
                raise ValueError("预测输入台账日期或批次无效")
            row = ["平台逐户台账", day, str(batch), "仅用于预测输入，不替代结算原件或复盘实绩"]
            rows.append([*row, item["date"]] if period else row)
    if not rows:
        return []
    return [[*header, "交割日"] if period else header, *rows]


def _ahead(data):
    adopted = data.get("adoption_id")
    mode = {"trial": "试算采用", "official": "正式采用"}[data["mode"]] if adopted else "候选试算（未采用）"
    yield ["口径", mode, "候选版本", data["candidate_id"], "采用版本", adopted,
           "调整修订", data.get("revision"), "名单版本", data["roster_version"]]
    yield ["名单户", len(data["users"]), "模型已覆盖小计", data["observed_mwh"], "全盘总量", data["total_mwh"]]
    yield ["小时", *HOURS]
    hours = _hours(data)
    lines = [("模型覆盖户数", "covered"), ("模型已覆盖小计", "observed_mwh"), ("全盘预测", "total_mwh")]
    if adopted:
        lines = [("模型覆盖户数", "model_count"), ("模型已覆盖小计", "model_subtotal_mwh"),
                 ("补估", "estimate_mwh"), ("逐户调整", "user_delta_mwh"), ("逐户小计", "user_mwh"),
                 ("组合调整", "group_delta_mwh"), ("全盘采用量", "adopted_mwh")]
    for label, key in lines:
        yield [label, *(h[key] for h in hours)]
    yield from forecast_ledger_rows(data)
    yield from _forecast_users([data])


def _period(data):
    days = data["days"]
    dates = [d["date"] for d in days]
    first = date.fromisoformat(data["start_date"])
    if (len(days) < 2 or dates != [(first + timedelta(days=i)).isoformat() for i in range(len(days))]
            or dates[-1] != data["end_date"]):
        raise ValueError("多日预测交割日期缺失或顺序错误")
    yield ["多日预测（试算）", data["period_id"], "空白表示缺失，已覆盖小计不能代替全盘"]
    columns = [_hours(d) for d in days]
    for label, key in (("全盘预测", "total_mwh"), ("已覆盖小计", "observed_mwh")):
        yield [label + "（小时）", *dates]
        for hour in HOURS:
            yield [hour, *(column[hour][key] for column in columns)]
        yield ["全天", *(d[key] for d in days)]
    yield ["交割日", "名单户", "已覆盖户", "名单版本"]
    for d in days:
        yield [d["date"], d["members"], d["covered"], d["roster_version"]]
    yield from forecast_ledger_rows(data)
    yield from _forecast_users(days)


def _rows(data, render):
    span = data.get("delivery_date") or f"{data['start_date']} 至 {data['end_date']}"
    cutoff = "名单截止" if data.get("source") == "settlement" else "资料截止"
    header = ["市场", data["market"], "业务盘", data["portfolio"], "交割日", span, "电量单位", data["unit"],
              "结算修订", data["settlement_revision"], cutoff, data["cutoff"]]
    yield list(map(_cell, header))
    for row in render(data):
        yield list(map(_cell, row))


def tables(directory: Path) -> dict[str, int]:
    """Re-read every CSV cell before replacing any views. Return row counts including headers."""
    counts = {}
    with TemporaryDirectory(dir=directory) as scratch:
        for name, render in (("arrival", _arrival), ("anomalies", _anomalies),
                             ("day_ahead", _ahead), ("multi_day", _period)):
            source = directory / f"{name}.json"
            if not source.exists():
                continue
            data = json.loads(source.read_text(encoding="utf-8-sig"), parse_float=Decimal)
            view = Path(scratch) / f"{name}.csv"
            with view.open("w", encoding="utf-8-sig", newline="") as stream:
                csv.writer(stream).writerows(_rows(data, render))
            with view.open(encoding="utf-8-sig", newline="") as stream:
                pairs = zip_longest(csv.reader(stream, strict=True), _rows(data, render))
                for index, (actual, expected) in enumerate(pairs, 1):
                    if actual != expected:
                        raise ValueError(f"{view.name} 第 {index} 行回读内容与导出值不一致")
                counts[view.name] = index
        for filename in counts:
            (Path(scratch) / filename).replace(directory / filename)
    return counts
