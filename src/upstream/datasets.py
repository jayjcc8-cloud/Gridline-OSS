"""Validate and normalize the four reviewed upstream workbooks.

Keep numeric values in source units. Only explicit headers establish a unit.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from io import BytesIO
import json
import warnings


class DatasetFormatError(ValueError):
    """The workbook no longer matches the reviewed column contract."""


@dataclass(frozen=True)
class DatasetSpec:
    key: str
    name: str
    endpoint: str
    product_year: int | None = None


@dataclass(frozen=True)
class DatasetBatch:
    dataset: str
    endpoint: str
    filename: str
    raw_sha256: str
    content_sha256: str
    row_count: int
    date_from: date | None
    date_to: date | None
    checks: dict
    payload: list[dict]


SPECS = (
    DatasetSpec("customer_hourly", "客户分时汇总", "/sys/data-dl/ea"),
    DatasetSpec("market_price_volume", "全市场电价电量", "/sys/data-dl/eap"),
    DatasetSpec("retail_contracts_2026", "2026 零售合同", "/sys/data-dl/retail-contract", 2026),
    DatasetSpec("retail_contracts_2027", "2027 零售合同", "/hn/data-dl/retail-contract-2027", 2027),
)
SPEC_BY_KEY = {spec.key: spec for spec in SPECS}
CONTRACT_YEARS = {spec.key: spec.product_year for spec in SPECS if spec.product_year}
CLOCK = tuple(f"{hour:02d}:00" for hour in range(24))

_EA_HEADERS = ["日期", "总电量", *CLOCK]
_EAP_HEADERS = ["日期", "电价", *CLOCK, "电量", *CLOCK]
_CONTRACT_2026_HEADERS = [
    "售电公司名称", "零售用户名称", "统一社会信用代码", "合同开始日期", "合同结束日期",
    "零售合同编号", "合同名称", "合同状态", "签订日期", "合同申报人", "申报时间", "变更次数",
    "解除状态", "解除生效日期", "零售用户编码", "固定电价", "联动标的", "固价比例", "联动比例",
    "服务费", "服务费比例", "合同电量（兆瓦时）", "现货联动电价模式", "是否参与绿电",
]
_CONTRACT_2027_HEADERS = [
    "售电公司名称", "零售用户编码", "零售用户名称", "统一社会信用代码", "合同开始日期",
    "合同结束日期", "交易总电量", "是否参与绿电", "绿色电力环境价值偏差补偿价格",
    "绿色环境价值偏差补偿比例", "中长期合同价格权重x", "现货市场价格权重y", "固定价格权重z",
    "浮动价差", "固定价格均价", *(f"{hour}时" for hour in range(24)),
    "零售合同编号", "合同名称", "合同状态", "签订日期", "合同申报人", "申报时间", "变更次数",
    "解除状态", "解除生效日期",
]


def _clean_headers(row, expected):
    headers = [str(value).strip() if value is not None else "" for value in row]
    if headers != expected:
        missing = [name for name in expected if name not in headers]
        extra = [name for name in headers if name not in expected]
        raise DatasetFormatError(f"工作簿列结构变更：缺少 {missing[:5]}，多出 {extra[:5]}")
    return headers


def _require_scope(title, fragments, label):
    if not all(fragment in title for fragment in fragments):
        raise DatasetFormatError(f"工作表归属不符：{label} 预期包含 {'、'.join(fragments)}，实际为「{title}」")


def _data_rows(content, *, include=None):
    from openpyxl import load_workbook

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            workbook = load_workbook(BytesIO(content), read_only=True, data_only=True)
    except Exception as error:
        raise DatasetFormatError("无法读取上游 Excel 工作簿") from error
    try:
        if len(workbook.sheetnames) != 1:
            raise DatasetFormatError(f"预期一个工作表，实际 {len(workbook.sheetnames)} 个")
        sheet = workbook.worksheets[0]
        # Some exports omit or understate the dimension. Never silently truncate a snapshot.
        sheet.reset_dimensions()
        rows = []
        for number, row in enumerate(sheet.iter_rows(values_only=True), 1):
            if number > 100_000 or len(row) > 80:
                raise DatasetFormatError("工作簿尺寸超出接入限制")
            if number != 1 and include is not None and not include(row):
                continue
            if number == 1 or any(value not in (None, "") for value in row):
                rows.append(row)
        if not rows:
            raise DatasetFormatError("工作簿为空")
        headers = rows[0]
        if any(len(row) > len(headers) for row in rows[1:]):
            raise DatasetFormatError("工作簿列结构变更：数据行超出表头范围")
        return sheet.title, headers, rows[1:]
    except DatasetFormatError:
        raise
    except Exception as error:
        raise DatasetFormatError("无法读取上游工作表内容") from error
    finally:
        workbook.close()


def _at(row, index):
    return row[index] if index < len(row) else None


def _text(value, label, row_number, *, required=False, limit=500):
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise DatasetFormatError(f"第 {row_number} 行缺少 {label}")
        return None
    if isinstance(value, (datetime, date, bool, float, int)):
        raise DatasetFormatError(f"第 {row_number} 行 {label} 不是文本")
    result = str(value).strip()
    if len(result) > limit:
        raise DatasetFormatError(f"第 {row_number} 行 {label} 超出长度限制")
    return result


def _decimal(value, label, row_number, *, required=True):
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise DatasetFormatError(f"第 {row_number} 行缺少 {label}")
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise DatasetFormatError(f"第 {row_number} 行 {label} 不是数值")
    try:
        number = Decimal(str(value))
    except InvalidOperation as error:
        raise DatasetFormatError(f"第 {row_number} 行 {label} 不是有效数值") from error
    if not number.is_finite():
        raise DatasetFormatError(f"第 {row_number} 行 {label} 不是有限数值")
    return number


def _number(value, label, row_number, *, required=True):
    number = _decimal(value, label, row_number, required=required)
    return None if number is None else float(number)


def _integer(value, label, row_number, *, required=True):
    number = _decimal(value, label, row_number, required=required)
    if number is None:
        return None
    if number != number.to_integral_value():
        raise DatasetFormatError(f"第 {row_number} 行 {label} 必须为整数")
    return int(number)


def _date(value, label, row_number, *, required=True):
    if value is None or value == "":
        if required:
            raise DatasetFormatError(f"第 {row_number} 行缺少 {label}")
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.strip()).date().isoformat()
        except ValueError:
            pass
    raise DatasetFormatError(f"第 {row_number} 行 {label} 不是有效日期")


def _timestamp(value, label, row_number, *, required=False):
    if value is None or value == "":
        if required:
            raise DatasetFormatError(f"第 {row_number} 行缺少 {label}")
        return None
    if isinstance(value, datetime):
        return value.replace(microsecond=0).isoformat()
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time()).isoformat()
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.strip()).replace(microsecond=0).isoformat()
        except ValueError:
            pass
    raise DatasetFormatError(f"第 {row_number} 行 {label} 不是有效时间")


def _missing_dates(rows):
    if not rows:
        return []
    days = [date.fromisoformat(row["date"]) for row in rows]
    present = set(days)
    cursor, last = min(days), max(days)
    missing = []
    while cursor <= last:
        if cursor not in present:
            missing.append(cursor.isoformat())
        if cursor == last:
            break
        cursor += timedelta(days=1)
    return missing


def _batch(spec, content, filename, payload, checks, *, date_from=None, date_to=None):
    canonical = json.dumps(
        {"schema": 1, "dataset": spec.key, "rows": payload},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")
    return DatasetBatch(
        dataset=spec.key, endpoint=spec.endpoint, filename=filename,
        raw_sha256=sha256(content).hexdigest(), content_sha256=sha256(canonical).hexdigest(),
        row_count=len(payload), date_from=date_from, date_to=date_to, checks=checks, payload=payload,
    )


def _parse_customer_hourly(spec, content, filename, title, headers, rows):
    _require_scope(title, ("中能天枢-海南",), "客户分时汇总")
    _clean_headers(headers, _EA_HEADERS)
    payload, seen, gaps = [], set(), []
    for row_number, row in enumerate(rows, 2):
        day = _date(_at(row, 0), "日期", row_number)
        if day in seen:
            raise DatasetFormatError(f"客户分时汇总存在重复日期：{day}")
        seen.add(day)
        total = _decimal(_at(row, 1), "总电量", row_number)
        hours = [_decimal(_at(row, 2 + hour), f"{hour:02d}:00", row_number) for hour in range(24)]
        if total < 0 or any(value < 0 for value in hours):
            raise DatasetFormatError(f"第 {row_number} 行出现负电量")
        difference = abs(total - sum(hours, Decimal(0)))
        gaps.append(difference)
        if difference > max(Decimal("0.0001"), abs(total) * Decimal("1e-9")):
            raise DatasetFormatError(
                f"第 {row_number} 行总电量与 24 段合计不一致（差 {difference}）"
            )
        payload.append({
            "date": day, "total": float(total), "hours": [float(value) for value in hours],
        })
    if not payload:
        raise DatasetFormatError("客户分时汇总没有数据行")
    payload.sort(key=lambda item: item["date"])
    totals = [Decimal(str(item["total"])) for item in payload]
    checks = {
        "sheet": title, "date_from": payload[0]["date"], "date_to": payload[-1]["date"],
        "missing_dates": _missing_dates(payload),
        "duplicate_dates": 0, "complete_24_hour_rows": len(payload),
        "total_matches_hourly_sum": True,
        "max_abs_sum_difference": float(max(gaps)),
        "negative_values": 0, "min_total": float(min(totals)), "max_total": float(max(totals)),
        "unit_status": "NOT_STATED",
        "note": "文件未声明电量单位；原值保留，不换算、不补缺口。",
    }
    return _batch(spec, content, filename, payload, checks,
                  date_from=date.fromisoformat(payload[0]["date"]),
                  date_to=date.fromisoformat(payload[-1]["date"]))


def _parse_market_price_volume(spec, content, filename, title, headers, rows):
    _require_scope(title, ("海南全市场",), "全市场电价电量")
    _clean_headers(headers, _EAP_HEADERS)
    payload, seen = [], set()
    negative_prices = 0
    for row_number, row in enumerate(rows, 2):
        day = _date(_at(row, 0), "日期", row_number)
        if day in seen:
            raise DatasetFormatError(f"全市场电价电量存在重复日期：{day}")
        seen.add(day)
        prices = [_decimal(_at(row, 2 + hour), f"电价 {hour:02d}:00", row_number) for hour in range(24)]
        energy = [_decimal(_at(row, 27 + hour), f"电量 {hour:02d}:00", row_number) for hour in range(24)]
        if any(value < 0 for value in energy):
            raise DatasetFormatError(f"第 {row_number} 行出现负市场电量")
        if any(value is None for value in prices):
            raise DatasetFormatError(f"第 {row_number} 行电价不完整")
        negative_prices += sum(value < 0 for value in prices)
        payload.append({
            "date": day, "prices": [float(value) for value in prices],
            "energy": [float(value) for value in energy],
        })
    if not payload:
        raise DatasetFormatError("全市场电价电量没有数据行")
    payload.sort(key=lambda item: item["date"])
    prices = [Decimal(str(value)) for item in payload for value in item["prices"]]
    energy = [Decimal(str(value)) for item in payload for value in item["energy"]]
    checks = {
        "sheet": title, "date_from": payload[0]["date"], "date_to": payload[-1]["date"],
        "missing_dates": _missing_dates(payload), "duplicate_dates": 0,
        "hourly_price_cells": len(prices), "negative_price_cells": negative_prices,
        "negative_price_share": negative_prices / len(prices),
        "price_min": float(min(prices)), "price_max": float(max(prices)),
        "energy_min": float(min(energy)), "energy_max": float(max(energy)),
        "nonpositive_energy_cells": sum(value <= 0 for value in energy),
        "price_unit_status": "NOT_STATED", "energy_unit_status": "NOT_STATED",
        "note": "电价和电量均保留原始数值；负电价是有效市场观测，不截断。",
    }
    return _batch(spec, content, filename, payload, checks,
                  date_from=date.fromisoformat(payload[0]["date"]),
                  date_to=date.fromisoformat(payload[-1]["date"]))


def _parse_retail_2026(spec, content, filename, title, headers, rows):
    if spec.product_year != 2026:
        raise DatasetFormatError("2026 合同解析器收到错误批次")
    _require_scope(title, ("中能天枢-海南",), "2026 零售合同")
    _clean_headers(headers, _CONTRACT_2026_HEADERS)
    payload, seen = [], set()
    for row_number, row in enumerate(rows, 2):
        contract_no = _text(_at(row, 5), "零售合同编号", row_number, required=True, limit=128)
        if contract_no in seen:
            raise DatasetFormatError(f"2026 零售合同编号重复：{contract_no}")
        seen.add(contract_no)
        item = {
            "contract_no": contract_no,
            "seller": _text(_at(row, 0), "售电公司名称", row_number, required=True),
            "user_name": _text(_at(row, 1), "零售用户名称", row_number, required=True),
            "credit_code": _text(_at(row, 2), "统一社会信用代码", row_number, required=True, limit=64),
            "start_date": _date(_at(row, 3), "合同开始日期", row_number),
            "end_date": _date(_at(row, 4), "合同结束日期", row_number),
            "contract_name": _text(_at(row, 6), "合同名称", row_number),
            "status": _text(_at(row, 7), "合同状态", row_number, required=True, limit=64),
            "sign_date": _timestamp(_at(row, 8), "签订日期", row_number),
            "declared_by": _text(_at(row, 9), "合同申报人", row_number),
            "declared_at": _timestamp(_at(row, 10), "申报时间", row_number),
            "change_count": _integer(_at(row, 11), "变更次数", row_number),
            "release_status": _text(_at(row, 12), "解除状态", row_number),
            "release_date": _date(_at(row, 13), "解除生效日期", row_number, required=False),
            "user_code": _text(_at(row, 14), "零售用户编码", row_number, required=True, limit=128),
            "fixed_price": _number(_at(row, 15), "固定电价", row_number),
            "linked_benchmark": _text(_at(row, 16), "联动标的", row_number),
            "fixed_share": _number(_at(row, 17), "固价比例", row_number),
            "linked_share": _number(_at(row, 18), "联动比例", row_number, required=False),
            "service_fee": _number(_at(row, 19), "服务费", row_number, required=False),
            "service_fee_ratio": _number(_at(row, 20), "服务费比例", row_number, required=False),
            "contract_energy": _number(_at(row, 21), "合同电量（兆瓦时）", row_number),
            "spot_link_mode": _text(_at(row, 22), "现货联动电价模式", row_number),
            "green_power": _text(_at(row, 23), "是否参与绿电", row_number),
        }
        if item["end_date"] < item["start_date"]:
            raise DatasetFormatError(f"第 {row_number} 行合同结束日期早于开始日期")
        payload.append(item)
    if not payload:
        raise DatasetFormatError("2026 零售合同没有数据行")
    payload.sort(key=lambda item: item["contract_no"])
    statuses = {}
    for item in payload:
        statuses[item["status"]] = statuses.get(item["status"], 0) + 1
    prices = [Decimal(str(item["fixed_price"])) for item in payload]
    energies = [Decimal(str(item["contract_energy"])) for item in payload]
    checks = {
        "sheet": title, "status_counts": statuses,
        "fixed_price_min": float(min(prices)), "fixed_price_max": float(max(prices)),
        "contract_energy_sum": float(sum(energies, Decimal(0))),
        "contract_energy_unit": "MWh", "price_unit_status": "NOT_STATED",
        "note": "合同电量表头明确为兆瓦时；电价与费用单位未声明。",
    }
    return _batch(spec, content, filename, payload, checks)


def _parse_retail_2027(spec, content, filename, title, headers, rows):
    if spec.product_year != 2027:
        raise DatasetFormatError("2027 合同解析器收到错误批次")
    _require_scope(title, ("中能天枢-海南",), "2027 零售合同")
    _clean_headers(headers, _CONTRACT_2027_HEADERS)
    payload, seen = [], set()
    for row_number, row in enumerate(rows, 2):
        contract_no = _text(_at(row, 39), "零售合同编号", row_number, required=True, limit=128)
        if contract_no in seen:
            raise DatasetFormatError(f"2027 零售合同编号重复：{contract_no}")
        seen.add(contract_no)
        hourly_prices = [
            _number(_at(row, 15 + hour), f"{hour}时价格", row_number) for hour in range(24)
        ]
        item = {
            "contract_no": contract_no,
            "seller": _text(_at(row, 0), "售电公司名称", row_number, required=True),
            "user_code": _text(_at(row, 1), "零售用户编码", row_number, required=True, limit=128),
            "user_name": _text(_at(row, 2), "零售用户名称", row_number, required=True),
            "credit_code": _text(_at(row, 3), "统一社会信用代码", row_number, required=True, limit=64),
            "start_date": _date(_at(row, 4), "合同开始日期", row_number),
            "end_date": _date(_at(row, 5), "合同结束日期", row_number),
            "contract_energy": _number(_at(row, 6), "交易总电量", row_number),
            "green_power": _text(_at(row, 7), "是否参与绿电", row_number),
            "green_compensation_price": _number(
                _at(row, 8), "绿色电力环境价值偏差补偿价格", row_number, required=False),
            "green_compensation_ratio": _number(
                _at(row, 9), "绿色环境价值偏差补偿比例", row_number, required=False),
            "weight_mid_long": _number(_at(row, 10), "中长期合同价格权重x", row_number),
            "weight_spot": _number(_at(row, 11), "现货市场价格权重y", row_number),
            "weight_fixed": _number(_at(row, 12), "固定价格权重z", row_number),
            "floating_spread": _number(_at(row, 13), "浮动价差", row_number),
            "fixed_average_price": _number(_at(row, 14), "固定价格均价", row_number),
            "hourly_prices": hourly_prices,
            "contract_name": _text(_at(row, 40), "合同名称", row_number),
            "status": _text(_at(row, 41), "合同状态", row_number, required=True, limit=64),
            "sign_date": _timestamp(_at(row, 42), "签订日期", row_number),
            "declared_by": _text(_at(row, 43), "合同申报人", row_number),
            "declared_at": _timestamp(_at(row, 44), "申报时间", row_number),
            "change_count": _integer(_at(row, 45), "变更次数", row_number),
            "release_status": _text(_at(row, 46), "解除状态", row_number),
            "release_date": _date(_at(row, 47), "解除生效日期", row_number, required=False),
        }
        if item["end_date"] < item["start_date"]:
            raise DatasetFormatError(f"第 {row_number} 行合同结束日期早于开始日期")
        payload.append(item)
    if not payload:
        raise DatasetFormatError("2027 零售合同没有数据行")
    payload.sort(key=lambda item: item["contract_no"])
    statuses = {}
    for item in payload:
        statuses[item["status"]] = statuses.get(item["status"], 0) + 1
    prices = [Decimal(str(item["fixed_average_price"])) for item in payload]
    energies = [Decimal(str(item["contract_energy"])) for item in payload]
    checks = {
        "sheet": title, "status_counts": statuses,
        "fixed_average_price_min": float(min(prices)), "fixed_average_price_max": float(max(prices)),
        "contract_energy_sum": float(sum(energies, Decimal(0))),
        "energy_unit_status": "NOT_STATED", "price_unit_status": "NOT_STATED",
        "note": "交易总电量、固定价格均价和 24 段价格均保留原值；文件未声明单位。",
    }
    return _batch(spec, content, filename, payload, checks)


_PARSERS = {
    "customer_hourly": _parse_customer_hourly,
    "market_price_volume": _parse_market_price_volume,
    "retail_contracts_2026": _parse_retail_2026,
    "retail_contracts_2027": _parse_retail_2027,
}


def parse_dataset(key, content, filename):
    try:
        spec = SPEC_BY_KEY[key]
    except KeyError as error:
        raise DatasetFormatError(f"未知数据集：{key}") from error
    if not isinstance(content, (bytes, bytearray)) or not content:
        raise DatasetFormatError("上游文件为空")
    title, headers, rows = _data_rows(bytes(content))
    return _PARSERS[key](spec, bytes(content), filename, title, headers, rows)
