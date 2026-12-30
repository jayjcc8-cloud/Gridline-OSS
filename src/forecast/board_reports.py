"""Daily sheet for the board. Only the local commentary can be revised."""

from datetime import date, datetime
from decimal import Decimal
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from ..amounts import exact_sum, input_mwh
from ..local_db import ROOT, local_connection, read_snapshot
from ..markets import LOCAL, market_store
from ..markets.monitor import get_day
from ..markets.registry import Market
from ..runtime import check_write_paths, exclusive_lock, save_json
from ..versions import fingerprint
from . import report_notes, schedule
from .daily_reports import sheet_values
from .report_context import reference_dates

HOME = ROOT / ".local/daily-reports/board"
Kind = Literal["forecast", "review"]


def _scheduled(dsn, market, day, portfolio):
    with read_snapshot(dsn, "forecast") as conn:
        return schedule.report_candidate(conn, ROOT, market, day, portfolio)


def _clock(h):
    return f"{h:02d}:00"


def _current(market, kind, day, portfolio, actual=None):
    dsn = local_connection()
    if kind == "review":
        actual = actual or get_day(dsn, day, market=market)
        if actual["summary"]["status"] == "no_data":
            raise LookupError(f"{actual['date']} 实绩未到账，暂不能复盘")
        if actual["summary"]["status"] != "complete":
            raise LookupError(f"{actual['date']} 实绩有缺段或无效记录，暂不能复盘")
        day = date.fromisoformat(str(actual["date"]))
    snapshot = _scheduled(dsn, market, day, portfolio)
    cutoff = datetime.fromisoformat(snapshot["cutoff"]).astimezone(LOCAL)
    generated = datetime.fromisoformat(snapshot["generated_at"]).astimezone(LOCAL)
    hours, coverage = snapshot["hours"], snapshot["coverage"]
    if [h["hour"] for h in hours] != list(range(24)) or not coverage["members"] or coverage["missing"]:
        raise LookupError("定时预测覆盖不全，请在看板核查缺户")
    forecast = [h["total_mwh"] for h in hours]
    if any(v is None for v in forecast) or Decimal(exact_sum(forecast)) != Decimal(snapshot["total_mwh"]):
        raise ValueError("预测分时电量与总量不一致")
    source = f"{cutoff:%m-%d %H:%M} 截止，{generated:%m-%d %H:%M} 生成，预测 {coverage['members']} 户"
    data = dict(market=market, date=snapshot["delivery_date"], portfolio=snapshot["portfolio"],
                candidate_id=snapshot["candidate_id"], forecast=forecast)
    sample = snapshot.get("reference_source") or {}
    last = (sample.get("origin") or {}).get("last")
    references = reference_dates(snapshot)
    if references:
        span = "、".join(f"{d.month}月{d.day}日" for d in reversed(references[:3]))
        basis = f"本次预测按户参考{span}{'等' if len(references) > 3 else ''}的用电曲线，逐时汇总。"
    else:
        basis = "没有可核实的参考日记录。"
    if gd := (snapshot.get("similar_days") or {}).get("guangdong"):
        if gd.get("fallback"):
            basis += f"采用相似日基准（{gd['fallback']}）。"
        else:
            basis += "按温区混合模型校正。"
        loss = exact_sum(r["added"] for r in gd["losses"].values())
        if loss and Decimal(loss) > 0:
            basis += f"含高供低计变损 {Decimal(loss):.3f} MWh。"
    if not actual:
        lo, hi = min(range(24), key=lambda h: Decimal(forecast[h])), max(range(24), key=lambda h: Decimal(forecast[h]))
        if last:
            source += f"，当时可见实绩截至 {last}"
        text = "全天各时段预测持平。" if lo == hi else f"预计负荷在{_clock(lo)}最低，在{_clock(hi)}达到高峰。"
        return dict(data, source=source+"。", text=basis+text)
    codes = {u["user_code"] for u in actual["users"]}
    predicted = {u["user_code"]: u["values"] for u in snapshot["users"]}
    if not codes or not codes <= predicted.keys():
        raise ValueError("实绩含预测名单外用户，请核实名单后复盘")
    batch = actual.get("user_hourly_batch")
    origin = f"逐户批次 {batch}" if batch else f"结算修订 {actual['revision']}"
    observed = [h["mwh"] for h in actual["hours"]]
    missing = len(predicted.keys() - codes)
    source += f"。{origin}，完整实绩 {len(codes)} 户"
    if missing:
        source += f"，另 {missing} 户未报。按全盘预测减已到电量计算，差额含缺报影响"
    deltas = list(map(Decimal, sheet_values(market, forecast, observed)["errors"]))
    peak = max(range(24), key=lambda h: abs(deltas[h]))
    text = "各时段实绩与预测一致。"
    if deltas[peak]:
        direction = "低于" if deltas[peak] > 0 else "高于"
        text = f"{_clock(peak)}开始的一小时偏差最大，实绩{direction}预测。"
        detail = get_day(dsn, day, actual["revision"], market=market, actuals_at=actual.get("actuals_at"),
                         hour=peak, include_unflagged=True)
        contributions = {u["user_code"]: Decimal(predicted[u["user_code"]][peak]) - Decimal(u["current_mwh"])
                         for u in detail["users"]}
        same = [k for k, v in contributions.items() if v * deltas[peak] > 0]
        if same:
            code = max(same, key=lambda k: abs(contributions[k]))
            names = market_store(market).get_user_names(dsn, actual["revision"])["names"]
            text += f"已到件用户中，{names.get(code) or code}在这一时段的同向偏差最大。"
        if missing:
            text += "部分用户尚未报送，暂不能把差额全部归因于用电变化。"
    return dict(data, actual=observed, source=source+"。", text=basis+text)


def _sheet(market, kind, day, portfolio):
    # A trader-supplied historical table has its own forecast, actuals and rounding.
    actual = None
    if kind == "review" and day is None:
        actual = get_day(local_connection(), market=market)
        day = date.fromisoformat(str(actual["date"]))
    original = HOME / market / f"{day}.json"
    if original.resolve() != original:
        raise ValueError("日报目录或原表不能是链接")
    if kind == "review" and original.is_file():
        data = json.loads(original.read_text(encoding="utf-8"))
        if data["market"] != market or data["date"] != str(day) or portfolio and portfolio != data["portfolio"]:
            raise ValueError("原表的日期、市场或业务盘不符")
        data["historical"] = True
    else:
        data = _current(market, kind, day, portfolio, actual)
    data["kind"] = kind
    # Rewording an automatic draft must not unpin a trader's saved text.
    version = fingerprint(data if data.get("historical") else {k: v for k, v in data.items() if k != "text"})
    values = [data["forecast"]] + ([data["actual"]] if kind == "review" else [])
    for curve in values:
        if len(curve) != 24:
            raise ValueError("日报需要完整的 24 段电量")
        for item in curve:
            input_mwh(item)
    numbers = sheet_values(market, *values)
    if any(numbers[k] != data[k] for k in ("forecast", "actual") if k in numbers):
        version = fingerprint([version, "hourly_mwh_3dp_v1"])
    data.update(numbers)
    path = HOME / market / f"{data['date']}-{kind}-{version}.json"
    if path.is_symlink():
        raise ValueError("日报修订不能是链接")
    revised = path.is_file()
    article = json.loads(path.read_text(encoding="utf-8")) if revised else {"text": data["text"], "confirmed_at": None}
    if (not isinstance(article, dict) or set(article) != {"text", "confirmed_at"}
            or not isinstance(article["text"], str) or not article["text"].strip()):
        raise ValueError("日报文案记录异常")
    report_notes.check_confirmation(article["confirmed_at"])
    return {**data, **article, "version": version, "expected": fingerprint([version, article]),
            "revised": revised}, path


def read(market, kind, day, portfolio):
    return _sheet(market, kind, day, portfolio)[0]


class Edit(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    market: Market
    kind: Kind
    day: date
    portfolio: str = Field(min_length=1)
    expected: str = Field(pattern=r"^[0-9a-f]{64}$")
    text: str = Field(min_length=1, max_length=800)
    confirm: StrictBool = False


def edit(command: Edit):
    check_write_paths(ROOT)
    if HOME.resolve() != HOME:
        raise ValueError("日报目录不能是链接")
    HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
    with exclusive_lock(HOME / ".lock"):
        sheet, path = _sheet(command.market, command.kind, command.day, command.portfolio)
        if command.expected != sheet["expected"]:
            raise report_notes.NoteChanged("数据或文案已有更新，请刷新后重新核对")
        if sheet["confirmed_at"]:
            raise report_notes.NoteChanged("这份日报已确认，不能覆盖")
        if command.confirm and (command.text != sheet["text"] or sheet.get("historical") and not sheet["revised"]):
            raise report_notes.NoteChanged("请先保存修订，核对文案后再确认本日定稿")
        if not command.confirm and command.text == sheet["text"]:
            return sheet
        path.parent.mkdir(mode=0o700, exist_ok=True)
        article = {"text": command.text, "confirmed_at": datetime.now(LOCAL).isoformat() if command.confirm else None}
        save_json(path, article)
        return {**sheet, **article, "expected": fingerprint([sheet["version"], article]), "revised": True}
