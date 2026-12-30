"""Structured, editable narrative drafts shared by daily-report entry points."""

import json
import re
from pathlib import Path
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from .reference_segments import format_segment_dates

_METHOD_NAMES = json.loads(Path(__file__).with_name("method_names.json").read_text(encoding="utf-8"))

_FORECAST_SECTIONS = (
    ("selection_basis", "选日依据"),
    ("load_judgement", "负荷判断"),
    ("weather_comparison", "气象对照"),
    ("adjustments_risks", "调整与风险"),
)

_ALGORITHM_FORECAST_SECTIONS = (("forecast_evidence", "预测依据"), *_FORECAST_SECTIONS[1:])

_REVIEW_SECTIONS = (
    ("day_performance", "全天表现"),
    ("deviation_focus", "偏差定位"),
    ("weather_difference", "气象偏差"),
    ("follow_up", "改进措施"),
)


def _decimal(value):
    if value is None or value == "":
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return number if number.is_finite() else None


def _rounded(value, places, *, grouping=False):
    number = _decimal(value)
    if number is None:
        return "—"
    quantum = Decimal(1).scaleb(-places)
    rounded = number.quantize(quantum, rounding=ROUND_HALF_UP)
    if rounded.is_zero():
        rounded = abs(rounded)
    if grouping:
        return f"{rounded:,.{places}f}"
    return f"{rounded:.{places}f}"


def _mwh(value, *, signed=False):
    number = _decimal(value)
    if number is None:
        return "—"
    text = _rounded(value, 3, grouping=True)
    if signed and number > 0 and text != "0.000":
        return "+" + text
    return text


def _rate(value, *, signed=False, band=None):
    number = _decimal(value)
    if number is None:
        return "—"
    text = _rounded(abs(number), 2)
    if text == "0.00":
        return "0.00%"
    direction = "-" if number < 0 else "+" if signed and number > 0 else ""
    above = (band == "within_10" and text == "5.00") or (band == "over_10" and text == "10.00")
    limit = ("<" if direction == "-" else ">") if above else ""
    return f"{limit}{direction}{text}%"


def _difference(left, right, *, suffix=""):
    first, second = _decimal(left), _decimal(right)
    if first is None or second is None:
        return "—"
    delta = first - second
    if abs(delta) < Decimal("0.005"):
        text = "0.00"
    else:
        text = ("+" if delta > 0 else "-") + _rounded(abs(delta), 2)
    return text + suffix


def _weather_text(target, references):
    if not isinstance(target, dict):
        return "交付日气温与降水资料不足"
    parts = []
    if _decimal(target.get("temperature_c")) is not None:
        parts.append("预报均温 " + _rounded(target.get("temperature_c"), 2) + " °C")
    if _decimal(target.get("precipitation_mm")) is not None:
        parts.append("日降水 " + _rounded(target.get("precipitation_mm"), 2) + " mm")
    if len(references) == 1:
        reference_weather = references[0].get("weather") or {}
        delta = _difference(target.get("temperature_c"), reference_weather.get("temperature_c"), suffix=" °C")
        if delta != "—":
            parts.append("均温较参考日 " + delta)
    return "，".join(parts) or "交付日气温与降水资料不足"


def _review_weather_text(target, observed):
    comparisons = []
    for label, field, unit in (
        ("均温预报", "temperature_c", " °C"),
        ("日降水预报", "precipitation_mm", " mm"),
    ):
        delta = _difference((target or {}).get(field), (observed or {}).get(field))
        if delta != "—":
            comparisons.append(f"{label}较实况 {delta}{unit}")
    return "，".join(comparisons) or "预报或实况不足，暂无法对照"


def _saved_sections(note, drafts):
    sections = [dict(row) for row in drafts]
    if not note:
        return sections, False, False
    parts = re.split(r"\n(?=【)", note)
    labels = [row["label"] for row in sections]
    valid = len(parts) == len(labels) and all(
        part.startswith(f"【{label}】") for part, label in zip(parts, labels, strict=True)
    )
    if not valid:
        sections[-1]["text"] = note
        sections[-1]["edited"] = note != sections[-1]["draft"]
        return sections, False, True
    for row, part, label in zip(sections, parts, labels, strict=True):
        row["text"] = part[len(label) + 2:].replace("\n  ", "\n")
        row["edited"] = row["text"] != row["draft"]
    return sections, True, False


def _model(kind, drafts, note):
    saved = bool(note)
    sections, parsed, legacy = _saved_sections(note, drafts)
    return {
        "version": 1,
        "kind": kind,
        "title": "预测说明" if kind == "forecast" else "复盘分析",
        "action": "说明" if kind == "forecast" else "分析",
        "saved": saved,
        "parsed": parsed,
        "legacy": legacy,
        "sections": sections,
    }


def serialize_note(sections):
    """Serialize editable sections to the existing report/CSV text contract."""
    return "\n".join(
        "【" + section["label"] + "】" + (section.get("text") or "").replace("\n", "\n  ")
        for section in sections
    )


def _draft_sections(labels, texts):
    return [
        {"key": key, "label": label, "draft": text, "text": text, "edited": False}
        for (key, label), text in zip(labels, texts, strict=True)
    ]


def _numeric_points(values):
    return [
        {"index": index, "value": value, "number": number}
        for index, value in enumerate(values)
        if (number := _decimal(value)) is not None
    ]


def _peak_and_valley(values):
    points = _numeric_points(values)
    if not points:
        return "暂无可核对的分时电量"
    high = max(points, key=lambda point: point["number"])
    low = min(points, key=lambda point: point["number"])
    prefix = "有值时段内，" if len(points) < 24 else ""
    if high["number"] == low["number"]:
        return f"{prefix}各时段均为 {_mwh(high['value'])} MWh"
    return (
        f"{prefix}峰值 {high['index']:02d}:00 为 {_mwh(high['value'])}，"
        f"谷值 {low['index']:02d}:00 为 {_mwh(low['value'])} MWh"
    )


def forecast_draft(report, *, algorithm=False):
    """Build forecast narrative sections from frozen report facts and context."""
    context = report.get("report_context") or {}
    weather = report.get("weather") or {}
    references = (weather.get("references") if algorithm else context.get("reference_days")) or []
    target_weather = weather.get("target") if algorithm else context.get("weather")
    dates = [row["date"] for row in references]
    if algorithm:
        selection = " · ".join(part for part in (report.get("name"), *dates) if part)
        if report.get("method") == "weekend_state":
            selection = "温敏户在周末参考气温更接近的周六或周日，运行状态波动户优先参考与近 3 个结算日电量接近的日期。"
            if report.get("method_version") == "hn_layered_v1+weekend_state_v3":
                selection += "对近 42 天温度响应稳定的用户，按当地 5 个时段分别选日，时段均温相差超过 2°C 时降低该参考日的优先级。"
        prediction = report.get("forecast") or []
    else:
        method = _METHOD_NAMES.get(report.get("method"), report.get("method") or "")
        if report.get("reference_segments"):
            selected = format_segment_dates(report["reference_segments"], separator=" / ")
        else:
            selected = "、".join(dates)
        selection = " · ".join(part for part in (
            method, selected, report.get("reference_basis"),
            report.get("calendar_basis") if report.get("january_reference") else None,
        ) if part)
        draft = report.get("report_status") == "candidate_preview"
        prediction = [
            row.get("model_subtotal_mwh") if draft else row.get("adopted_mwh")
            for row in report.get("hours") or []
        ]
    summary = report.get("summary") or {}
    if algorithm:
        purpose = "仅用于研究试算，未写入留样" if report.get("kind") == "preview" else "仅用于前瞻验证"
        if report.get("method") == "weekend_state":
            purpose = "即时预测，未计入定时复盘" if report.get("kind") == "preview" else "按交付前冻结的预测复盘"
        adjustment = (
            f"覆盖 {report.get('coverage')} 户，同批可比 {report.get('common')}/{report.get('roster')} 户，"
            + purpose
        )
    else:
        expected_cells = summary.get("expected_cells") or 0
        model_cells = summary.get("model_cells") or 0
        gap = max(expected_cells - model_cells, 0)
        candidate = report.get("report_status") == "candidate_preview"
        parts = [f"模型缺 {gap:,} 户段" if gap else "模型覆盖全部户段"]
        if candidate:
            parts.append("小计不含缺失户段" if gap else "候选稿待确认")
        else:
            parts.append(
                f"人工补估 {summary.get('estimated_cells') if summary.get('estimated_cells') is not None else '—'} 户段，"
                f"组合调整 {_mwh(summary.get('group_delta_mwh'), signed=True)} MWh"
            )
        adjustments = report.get("adjustments") or []
        if adjustments:
            parts.append(adjustments[-1].get("reason") or "")
        adjustment = "，".join(part for part in parts if part)
    labels = _ALGORITHM_FORECAST_SECTIONS if algorithm else _FORECAST_SECTIONS
    weather_text = _weather_text(target_weather, references)
    if not algorithm and context.get("retrospective_weight_at"):
        weather_text = "回算 · " + weather_text
    texts = (
        selection,
        _peak_and_valley(prediction),
        weather_text,
        adjustment,
    )
    return _draft_sections(labels, texts)


def _curve_errors(curve):
    errors = curve.get("error") or []
    provisional = curve.get("provisional_error") or []
    length = len(errors) if errors else len(provisional)
    return [
        errors[index] if index < len(errors) and errors[index] is not None
        else provisional[index] if index < len(provisional) else None
        for index in range(length)
    ]


def _ranked_curve_errors(curve):
    return sorted(
        _numeric_points(_curve_errors(curve)),
        key=lambda point: point["number"].copy_abs(),
        reverse=True,
    )


def _ranked_focus_users(report):
    users = []
    for row in report.get("users") or []:
        hour = row.get("hour")
        error = _decimal(row.get("error_mwh"))
        if isinstance(hour, int) and 0 <= hour < 24 and error is not None:
            users.append((abs(error), hour, str(row.get("user_code") or ""), row))
    users.sort(key=lambda item: (-item[0], item[1], item[2]))
    return [item[-1] for item in users]


def _review_curve_focus(report, nonzero, users, *, has_values):
    people = "、".join(
        f"{row.get('user_name') or row.get('user_code')}（{row['hour']:02d}:00，"
        f"{_mwh(row.get('error_mwh'), signed=True)} MWh）"
        for row in users[:3]
    )
    pieces = []
    if nonzero:
        largest = nonzero[0]
        direction = "高估" if largest["number"] > 0 else "低估"
        pieces.append(
            f"{largest['index']:02d}:00 偏差最大，{direction} {_mwh(abs(largest['number']))} MWh"
        )
        remaining = nonzero[1:3]
        if remaining:
            pieces.append("其余重点时段：" + "、".join(
                f"{point['index']:02d}:00 {_mwh(point['value'], signed=True)} MWh"
                for point in remaining
            ))
    elif has_values:
        pieces.append("可计算时段净偏差均为 0.000 MWh")
    if people:
        pieces.append("重点用户：" + people)
    if not pieces:
        comparable = report.get("comparable_users")
        return f"{comparable} 户可比，未发现超限时段" if comparable else "暂无可比时段或用户"
    if not people and report.get("comparable_users"):
        pieces.append(f"可比 {report['comparable_users']} 户，未发现超过 {report.get('threshold_pct', 10)}% 的用户时段")
    return "；".join(pieces)


def _review_draft_from_report(report):
    participants = report.get("participants") or {}
    curve = report.get("curve") or {}
    scoped = report.get("actual_scope") == "portfolio"
    file_present = participants.get("settlement_users") is not None
    expected = participants.get("forecast_users") if scoped else participants.get("settlement_users")
    complete_users = participants.get("settlement_complete_users") or 0
    partial = file_present and expected is not None and complete_users < expected
    total_delta = curve.get("total_error_mwh")
    if total_delta is None:
        total_delta = curve.get("provisional_total_error_mwh")
    total_rate = curve.get("total_error_rate_pct")
    if total_rate is None:
        total_rate = curve.get("provisional_total_error_rate_pct")
    provisional = curve.get("provisional_total_error_mwh") is not None
    if total_delta is not None:
        summary = "，".join(part for part in (
            f"{'暂计' if provisional else '全天'}偏差 {_mwh(total_delta, signed=True)} MWh",
            f"平均绝对偏差率 {_rate(total_rate)}" if total_rate is not None else "",
            f"齐备 {complete_users}/{expected} 户" if provisional else "",
        ) if part)
    elif not file_present:
        summary = "暂无匹配实绩，暂不计算全天偏差"
    elif partial:
        summary = (
            f"{complete_users} / {expected} 户实绩完整，"
            "暂不计算全天偏差"
        )
    else:
        summary = "预测或实绩不完整，暂不计算全天偏差"

    ranked = _ranked_curve_errors(curve)
    nonzero = [point for point in ranked if not point["number"].is_zero()]
    users = _ranked_focus_users(report)
    focus = _review_curve_focus(report, nonzero, users, has_values=bool(ranked))
    if partial:
        follow_up = f"核对 {expected - complete_users} 户缺失记录，补齐实绩后复算"
    elif not file_present:
        follow_up = "核对结算文件和名单，待实绩到齐后复算"
    elif total_delta is None:
        follow_up = "核对预测与实绩的时段覆盖，确认可比范围"
    elif nonzero:
        follow_up = f"核查 {nonzero[0]['index']:02d}:00 的负荷变化与参考日选择"
    elif users:
        user = users[0]
        follow_up = f"核查 {user['user_name'] or user['user_code']} 在 {user['hour']:02d}:00 的分户偏差"
    else:
        follow_up = "当前无显著偏差，继续跟踪后续实绩"
    return summary, focus, follow_up


def _algorithm_review_draft(report):
    settled = report.get("settled")
    partial = report.get("status") == "incomplete"
    peak = None
    if settled:
        summary = (
            ("暂评 " if partial else "")
            + f"{settled['users']} 户，偏差 {_mwh(settled['total_error_mwh'], signed=True)} MWh，"
            + f"组合 WAPE {_rate(settled.get('wape_pct'))}"
        )
        points = _numeric_points([point.get("error_mwh") for point in settled.get("hours") or []])
        peak = max((point for point in points if not point["number"].is_zero()),
                   key=lambda point: point["number"].copy_abs(), default=None)
        if peak:
            rate = (settled.get("rates") or [None] * 24)[peak["index"]]
            band = (settled.get("bands") or [None] * 24)[peak["index"]]
            focus = (
                f"{peak['index']:02d}:00 偏差 {_mwh(peak['value'], signed=True)} MWh，"
                f"偏差率 {_rate(rate, signed=True, band=band)}"
            )
        elif points:
            focus = "可评时段偏差均为 0.000 MWh"
        else:
            focus = "待同户实绩到件后定位"
    else:
        summary = "尚无同批可比户到齐 24 段实绩" if partial else "等待交付日结算实绩"
        focus = "待同户实绩到件后定位"
    follow_up = (
        "到件后按同批可比户复核" if not settled
        else f"核对剩余 {report.get('common', 0) - settled['users']} 户实绩" if partial
        else "核查最大偏差时段的负荷变化" if peak
        else "当前无显著偏差，继续跟踪后续实绩"
    )
    return summary, focus, follow_up


def review_model(report):
    """Attach a structured review model to a trader or algorithm report."""
    if report.get("report_type") == "review" and "algorithm_id" in report:
        summary, focus, follow_up = _algorithm_review_draft(report)
    else:
        summary, focus, follow_up = _review_draft_from_report(report)
    weather = report.get("weather") or {}
    comparison = _review_weather_text(weather.get("target"), weather.get("observed"))
    drafts = _draft_sections(_REVIEW_SECTIONS, (summary, focus, comparison, follow_up))
    return _model("review", drafts, report.get("note"))


def forecast_model(report, *, algorithm=False):
    return _model("forecast", forecast_draft(report, algorithm=algorithm), report.get("note"))
