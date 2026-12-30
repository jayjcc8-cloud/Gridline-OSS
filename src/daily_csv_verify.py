"""Independently check the four operator tables against the audited frozen records.

Read in the order of the frozen roster and calendar. Every expected record consumes
exactly one CSV row, so substitutions, duplicate keys, missing rows and trailing
data cannot be hidden by totals or by materializing a dict of the CSV records.
"""

import csv
from decimal import Decimal
import re

from .amounts import exact_sum


_HOURS = range(24)
_STATUS = {
    "complete": "完整", "zero": "实测全零", "partial": "未齐或待核", "absent": "未到件",
    "scope": "计量口径待核", "no_data": "整批未到", "missing_hours": "缺小时", "daily_check": "日总量待核",
    "invalid": "无效", "negative": "负值", "high": "偏高", "low": "偏低",
}
_LEDGER = {"unavailable": "不可用", "inconsistent": "批次不一致", "compared": "已比对",
           "no_common_users": "无共同户", "no_data": "本机库无该日可比批次"}
_YES_NO = {True: "是", False: "否", None: ""}
_FORMULA = re.compile(r"[\t\n\r]|[\s\ufeff\x00-\x1f]*[=+＠@＝＋－-]")
_NEGATIVE = re.compile(r"-[0-9]+(?:\.[0-9]+)?")


class TableMismatch(ValueError):
    """Report positions only. Never include the customer's identity or cell contents."""


def _text(value):
    if value is None:
        return ""
    text = format(Decimal(str(value)), "f") if isinstance(value, (float, Decimal)) else str(value)
    if _FORMULA.match(text) and not _NEGATIVE.fullmatch(text):
        return "'" + text
    return text


class _Table:
    def __init__(self, stream, name):
        self.rows = csv.reader(stream, strict=True)
        self.name = name
        self.index = 0

    def expect(self, *columns):
        self.index += 1
        actual = next(self.rows, None)
        if actual is None or len(actual) != len(columns):
            raise TableMismatch(f"{self.name} 第 {self.index} 行缺失或列数不符")
        for i, (cell, expected) in enumerate(zip(actual, columns, strict=True), 1):
            if cell != _text(expected):
                raise TableMismatch(f"{self.name} 第 {self.index} 行第 {i} 列与冻结记录不符")

    def finish(self):
        if next(self.rows, None) is not None:
            raise TableMismatch(f"{self.name} 末尾有多余行")


def ledger_notes(source):
    multi = "days" in source
    header = ["预测输入台账", "实绩日期", "批次", "用途"] + (["交割日"] if multi else [])
    expected = []
    for item in source["days"] if multi else [(source.get("reference_source") or {}).get("origin", {})]:
        for stamp, batch in sorted(item.get("user_hourly_batches", {}).items()):
            expected.append(["平台逐户台账", stamp, str(batch), "仅用于预测输入，不替代结算原件或复盘实绩"]
                            + ([item["date"]] if multi else []))
    return [header, *expected] if expected else []


def _ahead(table, data):
    adopted = data.get("adoption_id")
    label = {"trial": "试算采用", "official": "正式采用"}[data["mode"]] if adopted else "候选试算（未采用）"
    table.expect("口径", label, "候选版本", data["candidate_id"], "采用版本", adopted,
                 "调整修订", data.get("revision"), "名单版本", data["roster_version"])
    table.expect("名单户", len(data["users"]), "模型已覆盖小计", data["observed_mwh"], "全盘总量", data["total_mwh"])
    table.expect("小时", *_HOURS)
    lines = ({"模型覆盖户数": "model_count", "模型已覆盖小计": "model_subtotal_mwh", "补估": "estimate_mwh",
              "逐户调整": "user_delta_mwh", "逐户小计": "user_mwh", "组合调整": "group_delta_mwh", "全盘采用量": "adopted_mwh"}
             if adopted else {"模型覆盖户数": "covered", "模型已覆盖小计": "observed_mwh", "全盘预测": "total_mwh"})
    for label, key in lines.items():
        table.expect(label, *(data["hours"][hour][key] for hour in _HOURS))


def _period(table, data):
    days = data["days"]
    table.expect("多日预测（试算）", data["period_id"], "空白表示缺失，已覆盖小计不能代替全盘")
    for label, field in (("全盘预测（小时）", "total_mwh"), ("已覆盖小计（小时）", "observed_mwh")):
        table.expect(label, *(day["date"] for day in days))
        for hour in _HOURS:
            table.expect(hour, *(day["hours"][hour][field] for day in days))
        table.expect("全天", *(day[field] for day in days))
    table.expect("交割日", "名单户", "已覆盖户", "名单版本")
    for day in days:
        table.expect(day["date"], day["members"], day["covered"], day["roster_version"])


def _forecasts(table, data):
    for row in ledger_notes(data):
        table.expect(*row)
    table.expect("交割日", "用户编号", "口径", "模型缺口", "参考日", "调整或按零依据", "完整日量", *_HOURS)
    for day in data.get("days", [data]):
        stamp = day["date"] if "days" in data else data["delivery_date"]
        for user in day["users"]:
            curve = user.get("final", user["values"])
            amount = None if None in curve else exact_sum(curve)
            mode = "采用逐户值" if data.get("adoption_id") else "调整后" if "final" in user else "模型"
            reason = (user.get("adjustment") or user.get("shutdown") or {}).get("reason") or user.get("zero_basis")
            if not reason and "january_reference" in user:
                reason = user["january_reference"]["basis"]
            table.expect(stamp, user["user_code"], mode, user.get("gap"), "、".join(user["reference_dates"]),
                         reason, amount, *curve)


def _flags(item):
    return "、".join(_STATUS.get(key, key) for key in item["flags"])


def _arrival(table, data):
    table.expect("应到户", "已到户", "完整户", "全零户", "未到户", "口径待核户", "缺失户时", "盘外户", "已到小计", "全盘总量")
    table.expect(*(data["summary"][key] for key in ("expected_users", "received_users", "complete_users", "zero_users",
                    "missing_users", "scope_users", "missing_hours", "excluded_users", "observed_mwh", "total_mwh")))
    table.expect("小时", *_HOURS)
    for label, field in (("已到户数", "users"), ("已到小计", "mwh")):
        table.expect(label, *(data["hours"][hour][field] for hour in _HOURS))
    ledger = data["ledger"]
    table.expect("平台台账（仅比对）", _LEDGER[ledger["status"]], "批次", ledger.get("batch_id"),
                 "盘内到件户", ledger.get("received_users"), "可比户", ledger.get("compared_users"),
                 "差异户", ledger.get("different_users"), "差异户时", ledger.get("different_hours"))
    notes = {r["user_code"]: "、".join(map(str, r["hours"])) for r in ledger.get("differences", ())}
    notes.update(dict.fromkeys(ledger.get("missing", ()), "台账缺户"))
    table.expect("用户编号", "结算状态", "待核原因", "缺失小时", "台账缺户或差异小时", *_HOURS)
    for user in data["users"]:
        code = user["user_code"]
        table.expect(code, _STATUS[user["status"]], user["issue"], "、".join(map(str, user["missing_hours"])),
                     notes.get(code), *user["values"])
    for code in data["excluded"]:
        table.expect("盘外排除", code)
    checks = data["meter_checks"]
    table.expect("收到计量点", checks["received_points"], "读数异常计量点", checks["flagged_points"])
    table.expect("结算原件 SHA256", "盘内计量点", "已确认", "未确认", "其他或未知")
    for record in checks["sources"]:
        table.expect(record["sha256"], record["received_points"], record["confirmed_points"],
                     record["unconfirmed_points"], record["unknown_points"])
    if checks["exceptions"]:
        table.expect("用户编号", "计量点异常", "已到小时数", "所报日量", "分时小计", "来源行", "原件 SHA256")
        for record in checks["exceptions"]:
            table.expect(record["user_code"], _flags(record), record["received_hours"], record["reported_mwh"],
                         record["observed_mwh"], record["source_row"], record["source_sha256"])


def _anomalies(table, data):
    summary = data["summary"]
    table.expect("标记户", summary["flagged_users"], "完整可比户", summary["compared_users"],
                 "所需参考日", data["reference_days"], "参考不足户", summary["insufficient_reference_users"])
    table.expect("用户编号", "结算状态", "异常标记", "参考日", "可比小时数", "实绩日量", "参考日均量", "实绩减参考",
                 "绝对偏差率（%）", "可比小时绝对差之和")
    for user in data["users"]:
        table.expect(user["user_code"], _STATUS[user["status"]], _flags(user), "、".join(user["reference_dates"]),
                     user["compared_hours"], user["current_mwh"], user["reference_mwh"], user["difference_mwh"],
                     user["deviation_pct"], user["hourly_absolute_difference_mwh"])
    table.expect("用户编号", "逐小时对比", *_HOURS)
    for user in data["users"]:
        for label, field in (("实绩", "current_mwh"), ("参考均值", "reference_mwh"), ("实绩减参考", "difference_mwh")):
            table.expect(user["user_code"], label, *(user["hours"][hour][field] for hour in _HOURS))
    focus = data["focus"]
    peak = focus["peak_hour"]
    table.expect("重点监测", "日量和组合逐时变化仅统计完整可比户，均为实绩减各户参考均值。各项按变化绝对值列前三户。")
    table.expect("完整可比户", focus["compared_users"], "同户日量变化", focus["difference_mwh"],
                 "组合变化最大小时", peak, "该小时变化", focus["peak_difference_mwh"])
    table.expect("曲线移位量", "在共同有效小时内将参考曲线缩放至实绩小计，取各小时绝对差之和的一半。缺段户仅反映可比时段。")
    table.expect("关注项", "排名", "用户编号", "可比小时数", "日量变化", "曲线移位量", "该户变化最大小时", "该小时变化",
                 "该户形状变化最大小时", "该小时形状差", "对组合最大变化小时的贡献", "参考日",
                 *data["recent_dates"], "前三日连续实测全零")
    users = {u["user_code"]: u for u in data["users"]}
    for label, group in (("日量变化", "daily"), ("曲线移位", "shape"), ("组合重点小时贡献", "peak_users")):
        for rank, code in enumerate(focus[group], 1):
            user = users[code]
            contribution = None if peak is None or user["difference_mwh"] is None else user["hours"][peak]["difference_mwh"]
            table.expect(label, rank, code, user["compared_hours"], user["difference_mwh"], user["shape_mwh"],
                         user["peak_hour"], user["peak_difference_mwh"], user["shape_peak_hour"],
                         user["shape_peak_difference_mwh"], contribution, "、".join(user["reference_dates"]),
                         *user["recent_mwh"], _YES_NO[user["recent_zero"]])
    if weather := data.get("weather"):
        table.expect("天气参照", "海南 18 个市县驻地等权格点实况，试算", "截止", weather["cutoff"],
                     "权重版本", weather["weight_version"])
        table.expect("日期", "天气状态", "日均气温（℃）", "日降水（mm）", "来源版本", "可用时间")
        status = {"available": "可用", "partial": "不全", "missing": "缺失"}
        for day in weather["days"]:
            table.expect(day["date"], status[day["status"]], day["temperature_c"], day["precipitation_mm"],
                         day["source_version"], day["available_at"])


def verify_view(root, name, data):
    path = root / name
    if not path.is_file():  # The stand-alone verifier also accepts the six core files alone.
        return
    actual = name in ("arrival.csv", "anomalies.csv")
    span = f"{data['start_date']} 至 {data['end_date']}" if name == "multi_day.csv" else data["delivery_date"]
    with path.open(encoding="utf-8-sig", newline="") as stream:
        table = _Table(stream, name)
        table.expect("市场", "hainan", "业务盘", data["portfolio"], "交割日", span, "电量单位", data["unit"],
                     "结算修订", data["settlement_revision"], "名单截止" if actual else "资料截止", data["cutoff"])
        if actual:
            table.expect("结算实绩", "试算" if data["trial"] else "正式", "到件状态", _STATUS[data["summary"]["status"]],
                         "名单版本", data["roster_version"], "名单追溯", _YES_NO[data["roster_retrospective"]],
                         "结算快照", data["snapshot_id"], "实绩可用时间", data["available_at"], "时间依据", data["availability_basis"])
            (_arrival if name == "arrival.csv" else _anomalies)(table, data)
        else:
            (_ahead if name == "day_ahead.csv" else _period)(table, data)
            _forecasts(table, data)
        table.finish()
