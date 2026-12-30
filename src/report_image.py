"""Offline rendering of the two Hainan reports, including legacy weather sections."""

from datetime import date
from math import ceil, floor, hypot, log10
from decimal import Decimal, ROUND_HALF_UP, localcontext
from functools import lru_cache
from pathlib import Path
import os

from PIL import Image, ImageDraw, ImageFont

from .daily_archive import DeliveryError

INK, MUTED, GRID = "#133145", "#486173", "#dce7e9"
BLUE, GREEN = "#2157b6", "#00785d"


def font_file():
    custom = os.environ.get("GRIDLINE_FONT")
    paths = [custom] if custom else [
        "/System/Library/Fonts/Hiragino Sans GB.ttc", "/System/Library/Fonts/STHeiti Light.ttc",
        "C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/simhei.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    ]
    for path in paths:
        if Path(path).is_file():
            return path
    raise DeliveryError("请安装中文字体或设置 GRIDLINE_FONT 指向本机中文字体")


def _number(value, digits=3, signed=False):
    if value in (None, ""):
        return "—"
    n = Decimal(str(value))
    with localcontext() as ctx:
        ctx.rounding = ROUND_HALF_UP
        return ("+" if signed and n > 0 else "") + f"{n:,.{digits}f}"


def _weather(report):
    weather = report.get("weather") or {}
    context = report.get("report_context") or {}
    target = context.get("weather") or weather.get("target") or {}
    base = target.get("temperature_c")
    usage = report.get("reference_usage")
    yield ["日期", "气温 °C", "较预报 °C", "降水 mm"] + (["参考户数", "权重"] if usage else [])
    day = report["delivery_date"]
    rows = [(day, "预报", target)]
    if weather:
        rows.append((day, "实况", weather.get("observed")))
    for ref in context.get("reference_days", weather.get("references", [])):
        rows.append((ref["date"], "参考", ref.get("weather")))
    for date, kind, data in rows:
        data = data or {}
        temp = data.get("temperature_c")
        delta = None
        if kind != "预报" and temp not in (None, "") and base not in (None, ""):
            delta = Decimal(str(temp)) - Decimal(str(base))
        row = [date + "   " + kind, _number(temp), _number(delta, 2, True), _number(data.get("precipitation_mm"))]
        if usage:
            weight = usage["weights"].get(date)
            rate = "—" if not weight else "<0.01%" if weight < .0001 else f"{weight * 100:.2f}%"
            row.extend([str(usage["users"].get(date, 0)), rate])
        yield row


def _rate(value, *, signed=False):
    return "—" if value is None else _number(value, 2, signed=signed) + "%"


def _direction(value):
    if value is None or not Decimal(value):
        return INK
    return "#b82c36" if Decimal(value) > 0 else GREEN


def _plot(draw, text, sheet, peak):
    # A padded, rounded axis keeps both curves legible even on a nearly flat day.
    curves = [(sheet["forecast"], GREEN), (sheet["actual"], "#bd520d")]
    values = [float(v) for points, _ in curves for v in points if v is not None] or [0.]
    low, high = min(values), max(values)
    step = max((high - low) / 5, abs(high) / 100, .001)
    unit = 10 ** floor(log10(step))
    step = next(k * unit for k in (1, 2, 2.5, 5, 10) if k * unit >= step)
    bottom = floor(low / step - .25)
    top = ceil(high / step + .25)
    if low >= 0:
        bottom = max(0, bottom)
    left, right, base, height = 168, 1218, 993, 445
    dx, dy = (right - left) / 23, height / (top - bottom)
    for i in range(bottom, top + 1):
        y = base - (i - bottom) * dy
        draw.line((left, y, right, y), GRID, 2)
        text(left - 20, y, f"{i * step:g}", 26, MUTED, 112, "rm")
    for h in (0, 4, 8, 12, 16, 20, 23):
        text(left + h * dx, base + 44, f"{h:02}:00", 25, MUTED, 92, "mm")
    if peak is not None:
        x = left + peak * dx
        draw.rounded_rectangle((x - 18, base - height, x + 18, base), 10, "#fff0da")
    for points, color in curves:
        last = None
        for h, v in enumerate(points):
            if v is None:
                last = None
                continue
            x, y = left + h * dx, base - (float(v) / step - bottom) * dy
            if last is not None:
                a, b = last
                if color == GREEN:
                    length = hypot(dx, y - b)
                    for start in range(0, ceil(length), 23):
                        segment = [(a + dx * t, b + (y - b) * t)
                                   for t in (start / length, min(1., (start + 15) / length))]
                        draw.line(segment, color, 6)
                else:
                    draw.line([last, (x, y)], color, 6)
            radius = 9 if h == peak else 3
            draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=color)
            last = x, y


def _review(draw, text, sheet, lines, footer, preview):
    day = date.fromisoformat(sheet["date"])
    draw.rectangle((64, 44, 2256, 54), "#00614f")
    text(64, 127, "海南复盘", 54, width=1250, bold=True)
    if preview:
        draw.rounded_rectangle((1430, 92, 1650, 162), 12, "#ffebcf")
        text(1540, 127, "待审预览", 32, "#954211", 200, "mm", bold=True)
    text(2256, 127, f"{day}   星期{'一二三四五六日'[day.weekday()]}", 37, MUTED, 570, "rm", bold=True)
    draw.rectangle((64, 193, 2256, 279), "#e9f4f1")
    text(92, 236, sheet["portfolio"], 32, "#00614f", width=1150, bold=True)
    accuracy = sheet["accuracy"]
    for x, t in ((1340, 5), (1700, 10)):
        count = accuracy[f"within_{t}_hours"]
        text(x, 236, f"±{t}% 以内    {count} / {accuracy['eligible_hours']}", 30, "#265d56", 330)
    text(2228, 236, "单位   MWh", 30, "#265d56", 200, "rm")
    draw.line((1310, 322, 1310, footer - 34), GRID, 2)
    totals = [_number(sheet["forecast_total"]), _number(sheet["actual_total"]), _number(sheet["net"], signed=True),
              _rate(accuracy["daily_mean_error_rate_pct"])]
    for i, (x, label) in enumerate(zip((64, 390, 718, 1032), ("预测电量", "实际电量", "全天净偏差", "平均绝对偏差率"))):
        text(x, 346, label, 29, MUTED)
        text(x, 402, totals[i], 46, _direction(sheet["net"]) if i == 2 else INK, 290 if i < 3 else 240, bold=True)

    text(64, 486, "分时曲线", 37, bold=True)
    for x in range(880, 941, 23):
        draw.line((x, 486, x + 15, 486), GREEN, 6)
    text(960, 486, "预测", 28, MUTED)
    draw.line((1082, 486, 1146, 486), "#bd520d", 6)
    text(1162, 486, "实绩", 28, MUTED)
    errors = sheet["errors"]
    peak = max((h for h, e in enumerate(errors) if e is not None and Decimal(e)),
               key=lambda h: abs(Decimal(errors[h])), default=None)
    _plot(draw, text, sheet, peak)
    if peak is not None:
        draw.rounded_rectangle((64, 1092, 1260, 1172), 12, "#f4f7f8")
        text(94, 1132, "最大绝对偏差时段", 28, MUTED)
        text(430, 1132, f"{peak:02}:00 – {peak + 1:02}:00", 30, bold=True)
        text(1230, 1132, _number(errors[peak], signed=True) + " MWh", 31,
             _direction(errors[peak]), 480, "rm", bold=True)
    draw.line((64, 1218, 1260, 1218), GRID, 2)
    for i, (line, color) in enumerate(lines):
        text(64, 1282 + i * 60, line, 36 if color == GREEN else 35, INK, 1196, bold=color == GREEN)

    text(1356, 346, "分时电量对比", 37, bold=True)
    text(2256, 346, "正值高估    负值低估", 27, MUTED, 420, "rm")
    for i in range(26):
        y, h = 396 + 54 * i, i - 1
        edge = i in (0, 25)
        color, band = INK, None
        if edge:
            draw.rectangle((1356, y, 2256, y + 54), "#e9f1f3")
            row = ["时段起", "预测", "实绩", "偏差", "偏差率"] if not i else ["全天", *totals]
        else:
            if h == peak:
                draw.rectangle((1356, y, 1364, y + 54), "#ce7511")
            color = _direction(errors[h])
            band = accuracy["hourly_bands"][h]
            if band in ("within_10", "over_10"):
                shades = ("#eaf7f3", "#c8ede0") if color == GREEN else ("#fff1ee", "#ffd6d6")
                draw.rectangle((2070, y, 2256, y + 54), shades[band == "over_10"])
            row = [f"{h:02}:00", _number(sheet["forecast"][h]), _number(sheet["actual"][h]),
                   _number(errors[h], signed=True), _rate(sheet["signed_hourly_rates_pct"][h], signed=True)]
        for j, (x, w, value) in enumerate(zip((1374, 1670, 1868, 2056, 2240), (110, 170, 180, 170, 160), row)):
            text(x, y + 27, value, 29, color if j >= 3 else INK, w, "lm" if not j else "rm",
                 bold=edge or (j == 4 and band == "over_10"))
        draw.line((1356, y + 54, 2256, y + 54), GRID, 2)
    draw.line((64, footer, 2256, footer), GRID, 2)
    text(64, footer + 45, sheet["source"], 26, MUTED, 2192)
    text(64, footer + 91, "偏差为预测减实绩。全天偏差率取 24 段绝对偏差率的均值。实绩为零或缺失时，该时段及全天偏差率留空。",
         25, MUTED, 2192)


def render(path, sheet, report, sections, title, *, preview):
    face = font_file()

    @lru_cache(maxsize=20)
    def font(size):
        return ImageFont.truetype(face, size, index=2 if face.endswith("NotoSansCJK-Regular.ttc") else 0)

    compact = sheet.get("actual") is not None and len(sections) < 4
    lines = []
    for part in sections:
        if len(part["text"]) > 4000 or any(ord(c) < 32 and c != "\n" for c in part["text"]):
            raise DeliveryError("日报文案格式无效")
        lines.append(("复盘分析" if compact and len(sections) == 1 else part["label"], GREEN))
        for para in part["text"].split("\n"):
            row = ""
            for char in para:
                if font(35 if compact else 31).getlength(row + char) > 1190:
                    # Keep closing punctuation off the next line without losing a character.
                    split = len(row) - int(len(row) > 1 and (char in "，。！？、；：）】”" or row[-1] in "（【“"))
                    lines.append((row[:split], INK))
                    row = row[split:]
                row += char
            lines.append((row, INK))
    weather = list(_weather(report)) if len(sections) == 4 else []
    if len(lines) > 160:
        raise DeliveryError("文案换行过多，无法出图")
    end = max(1490, 860 + len(lines) * 49)
    footer = max(1834, 1286 + len(lines) * 60)
    height = footer + 138 if compact else end + len(weather) * 52 + 166
    image = Image.new("RGB", (2320, height), "white")
    draw = ImageDraw.Draw(image)

    def text(x, y, value, size=31, color=INK, width=1160, anchor="lm", *, bold=False):
        value = str(value)
        while size > 16 and font(size).getlength(value) > width:
            size -= 1
        if font(size).getlength(value) > width:
            raise DeliveryError("日报字段过长，请核对原始数据")
        draw.text((x, y), value, font=font(size), fill=color, anchor=anchor,
                  stroke_width=1 if bold else 0)

    forecast, actual = sheet["forecast"], sheet.get("actual")
    if len(forecast) != 24 or (actual is not None and len(actual) != 24):
        raise DeliveryError("日报需要完整的 24 个时段")
    if compact:
        _review(draw, text, sheet, lines, footer, preview)
        image.save(path, format="PNG")
        return
    review = actual is not None
    draw.rectangle((0, 0, 2320, 142), INK)
    text(66, 73, f"{sheet['portfolio']}   /   {title}", 51, "white")
    text(2250, 73, ("待审预览     " if preview else "") + sheet["date"], 43,
         "#ffce8a" if preview else "white", 850, "rm")
    totals = ["全天", _number(sheet["forecast_total"])]
    headers = ["时段起", "日前预测"]
    if review:
        accuracy = sheet["accuracy"]
        rate = accuracy["daily_mean_error_rate_pct"]
        headers += ["实绩", "偏差", "偏差率"]
        totals += [_number(sheet["actual_total"]), _number(sheet["net"], signed=True),
                   "—" if rate is None else _number(rate, 2) + "%"]
    for i, label in enumerate(headers[1:]):
        x = 70 + i * 310
        text(x, 210, label + ("  MWh" if label != "偏差率" else ""), 27, MUTED)
        text(x, 270, totals[i + 1], 42, INK, 290)
    series = [(forecast, BLUE)] + ([(actual, GREEN)] if review else [])
    values = [float(v) for points, _ in series for v in points if v is not None]
    low, high = min([0, *values]), max([0, *values])
    span = high - low or 1
    for i in range(5):
        y = 700 - 84 * i
        draw.line([(225, y), (1250, y)], GRID, 2)
        text(209, y, _number(low + span * i / 4, 2), 24, MUTED, 156, "rm")
    for h in (0, 4, 8, 12, 16, 20, 23):
        text(225 + h * 44, 740, f"{h:02}:00", 24, MUTED, 100, "mm")
    for points, color in series:
        previous = None
        for h, value in enumerate(points):
            if value is None:
                previous = None
                continue
            x, y = 225 + 44 * h, 700 - 336 * (float(value) - low) / span
            if previous:
                draw.line([previous, (x, y)], color, 5)
            draw.ellipse((x - 6, y - 6, x + 6, y + 6), fill=color)
            previous = (x, y)
    text(224, 796, "●  日前预测", 27, BLUE)
    if review:
        text(448, 796, "●  实绩", 27, GREEN)
        text(670, 796, "    ".join(f"±{n}% 以内   {accuracy['within_'+str(n)+'_hours']} / {accuracy['eligible_hours']}"
                                  for n in (5, 10)), 25, MUTED)
    for i, (line, color) in enumerate(lines):
        text(70, 876 + i * 49, line, 31, color, 1200)

    def table(rows, left, top, step, widths):
        for i, row in enumerate(rows):
            y = top + i * step
            if i == 0 or row[0] == "全天" or i % 2 == 0:
                draw.rectangle((left, y, left + sum(widths), y + step), "#e3f2ef" if i == 0 or row[0] == "全天" else "#f2f6f8")
            x = left
            for j, (value, width) in enumerate(zip(row, widths, strict=True)):
                x += width
                text(x - 14, y + step // 2, value, 27, GREEN if i == 0 else INK, width - 22, "rm")

    rows = [headers]
    for h, prediction in enumerate(forecast):
        row = [f"{h:02}:00", _number(prediction)]
        if review:
            rate = sheet["signed_hourly_rates_pct"][h]
            row += [_number(actual[h]), _number(sheet["errors"][h], signed=True),
                    "—" if rate is None else _number(rate, 2, signed=True) + "%"]
        rows.append(row)
    table([*rows, totals], 1310, 184, 49, [132, 210, 210, 210, 184] if review else [370, 576])
    if weather:
        table(weather, 65, end, 52, [490] + [1700 // (len(weather[0]) - 1)] * (len(weather[0]) - 1))
    text(70, image.height - 100, sheet["source"] + "   时段按起始小时列示，单位 MWh。", 26, MUTED, 2180)
    if review:
        text(70, image.height - 53, "偏差为预测减实绩，全天偏差率取分时绝对偏差率均值。零实绩或缺失时段不计偏差率。", 26, MUTED)
    image.save(path, format="PNG")
