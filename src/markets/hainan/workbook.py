"""Decode native Hainan hourly cells for archive inspection and versioned imports."""

from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO
from zipfile import BadZipFile

ID_FIELDS = ("电力用户编码", "电力用户名称", "户号编码", "计量点编码", "计量点名称")
HOURS = tuple(f"{hour}时" for hour in range(24))
_REQUIRED = ("结算日期", *ID_FIELDS, "确认状态", "结算批次号", "日电量", *HOURS)


@contextmanager
def _sheet_rows(content, suffix, sheet_name):
    if suffix == ".xlsx":
        from openpyxl import load_workbook
        with BytesIO(content) as source:
            try:
                book = load_workbook(source, read_only=True, data_only=True)
            except (BadZipFile, KeyError, OSError) as error:
                raise ValueError("海南原件无法解析为 XLSX 工作簿") from error
            try:
                if sheet_name not in {sheet.title for sheet in book.worksheets}:
                    raise ValueError(f"未找到归档主表 {sheet_name}")
                sheet = book[sheet_name]
                sheet.reset_dimensions()
                yield sheet.values
            finally:
                book.close()
    elif suffix == ".xls":
        import xlrd
        try:
            book = xlrd.open_workbook(file_contents=content, on_demand=True)
        except xlrd.XLRDError as error:
            raise ValueError("海南原件无法解析为 XLS 工作簿") from error
        with book:
            if sheet_name not in book.sheet_names():
                raise ValueError(f"未找到归档主表 {sheet_name}")
            sheet = book.sheet_by_name(sheet_name)
            def rows():
                if not sheet.nrows:
                    return
                header = sheet.row_values(0)
                yield header
                column = header.index("结算日期")
                for i in range(1, sheet.nrows):
                    row = sheet.row_values(i)
                    if sheet.cell_type(i, column) == xlrd.XL_CELL_DATE:
                        row[column] = xlrd.xldate_as_datetime(row[column], book.datemode)
                    yield row
            yield rows()
    else:
        raise ValueError("海南原件须为 XLS 或 XLSX 工作簿")


def _text(value):
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _amount(value, decimal):
    if value is None or isinstance(value, bool):
        return None
    text = _text(value).strip()
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    return (number if decimal else text) if number.is_finite() else None


def readings(content, suffix, sheet_name, *, day=None, decimal=False):
    with _sheet_rows(content, suffix, sheet_name) as rows:
        header = next(rows, ())
        if any(header.count(field) != 1 for field in _REQUIRED):
            raise ValueError("原件的主表列与归档字段不符，请核对原件")
        columns = [header.index(field) for field in _REQUIRED]
        for index, row in enumerate(rows, 2):
            if not any(value is not None and str(value).strip() for value in row):
                continue
            raw_date, user, name, account, meter, meter_name, status, batch, daily, *hours = (
                row[col] if col < len(row) else None for col in columns
            )
            try:
                reading_date = (raw_date.date() if isinstance(raw_date, datetime) else
                                datetime.fromisoformat(_text(raw_date).strip()).date())
            except ValueError as exc:
                raise ValueError(f"第 {index} 行结算日期无效：{raw_date!r}") from exc
            if day is None or reading_date == day:
                yield {"reading_date": reading_date, "source_row": index,
                       "user_code": _text(user), "user_name": _text(name), "account": _text(account),
                       "meter": _text(meter), "meter_name": _text(meter_name), "status": _text(status),
                       "batch": _text(batch), "daily_raw": _amount(daily, decimal),
                       "hours": [_amount(v, decimal) for v in hours]}
