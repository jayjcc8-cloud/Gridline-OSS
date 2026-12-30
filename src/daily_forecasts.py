"""Read the four forecast products for one portfolio without selecting or adopting a draft."""

import csv
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP, localcontext
from io import StringIO

from . import daily_forward
from .amounts import display_mwh, exact_sum
from .daily_tables import forecast_ledger_rows
from .forecast import algorithm_reports, candidates, daily_reports, decisions, periods
from .forecast import report_csv, report_narrative, review
from .forecast.reference_model import manual_reference_fields
from .local_db import ROOT
from .markets import LOCAL, valid_revision
from .markets.day_types import display_snapshot
from .modeling.forward_archive import Scope, forecast_totals, read_batch
from .versions import fingerprint


def _check_scope(snapshot, market, portfolio):
    if (snapshot["market"], snapshot["portfolio"], snapshot["scope"]) != (market, portfolio, "roster"):
        raise ValueError("预测版本与所选市场、业务盘或代理名单范围不一致")
    if snapshot["unit"] != "MWh":
        raise ValueError("预测电量单位应为 MWh")


def _check_cutoff(snapshot, cutoff):
    if cutoff.utcoffset() is None or datetime.fromisoformat(snapshot["cutoff"]) != cutoff:
        raise ValueError("预测资料截止时间须带时区并与冻结版本一致")


def _check_adoption(snapshot, adoption_id):
    prefix = {"trial": "TR_", "official": "AD_"}.get(snapshot.get("mode"))
    if not prefix or snapshot.get("adoption_id") != adoption_id or not adoption_id.startswith(prefix):
        raise ValueError("采用版本或采用模式不一致")


def read_snapshot(dsn, market, portfolio, delivery_date: date, candidate_id, adoption_id):
    """Only a pre-delivery information cutoff can support a day-ahead forecast or review."""
    if bool(candidate_id) == bool(adoption_id):
        raise ValueError("须明确指定一个候选版本或采用版本")
    if adoption_id:
        snapshot = decisions.read_adoption(dsn, adoption_id)
        _check_adoption(snapshot, adoption_id)
    else:
        snapshot = candidates.read(dsn, candidate_id)
        if snapshot.get("candidate_id") != candidate_id or snapshot.get("adoption_id"):
            raise ValueError("候选版本不一致")
    _check_scope(snapshot, market, portfolio)
    if snapshot["delivery_date"] != delivery_date.isoformat() or not snapshot.get("roster_version"):
        raise ValueError("交付日不一致或缺少冻结名单版本")
    if snapshot.get("purpose") == "historical_replay":
        raise ValueError("历史回放不能充当日前预测或复盘")
    try:
        cutoff = datetime.fromisoformat(snapshot.get("cutoff"))
    except (ValueError, TypeError) as exc:
        raise ValueError("冻结预测缺少有效的资料截止时间") from exc
    if cutoff.utcoffset() is None or cutoff.astimezone(LOCAL).date() >= delivery_date:
        raise ValueError("日前预测资料截止时间须带时区并早于交割日零点（北京时间）")
    return snapshot


def day_ahead(dsn, *, market, portfolio, delivery_date: date, cutoff: datetime,
              candidate_id=None, adoption_id=None):
    """Keep the original user curves, model gaps and any confirmed group adjustment separate."""
    snapshot = read_snapshot(dsn, market, portfolio, delivery_date, candidate_id, adoption_id)
    _check_cutoff(snapshot, cutoff)
    return snapshot


def multi_day(dsn, *, market, portfolio, start_date: date, end_date: date, cutoff: datetime, period_id):
    """Use each day's own frozen membership. A covered subtotal is never a missing portfolio total."""
    period = periods.read(dsn, period_id)
    _check_scope(period, market, portfolio)
    _check_cutoff(period, cutoff)
    size = (end_date - start_date).days + 1
    if (period["period_id"] != period_id or period["horizon"] != "multi_day"
            or period["start_date"] != start_date.isoformat() or period["end_date"] != end_date.isoformat()
            or size < 2 or len(period["days"]) != size):
        raise ValueError("多日预测版本、期限或交付区间不一致")
    days = []
    for index, item in enumerate(period["days"]):
        day = start_date + timedelta(days=index)
        if item["date"] != day.isoformat():
            raise ValueError("多日预测的交付日须连续且不可重复")
        detail = periods.day_detail(dsn, period_id, day)
        if (detail["period_id"] != period_id or detail["date"] != item["date"]
                or detail["roster_version"] != item["roster_version"]
                or detail["settlement_revision"] != period["settlement_revision"]):
            raise ValueError(f"{day} 的多日预测明细与冻结版本不一致")
        days.append(detail)
    return {**period, "days": days}


def _check_report(snapshot, report):
    fields = ("market", "portfolio", "delivery_date", "candidate_id", "roster_version", "cutoff", "method",
              "adoption_id", "mode")
    status = "adopted" if snapshot.get("adoption_id") else "candidate_preview"
    if (report["report_status"] != status or any(report.get(k) != snapshot.get(k) for k in fields)
            or report["forecast_settlement_revision"] != snapshot["settlement_revision"]
            or report["adjustment_revision"] != snapshot.get("revision")):
        raise ValueError("日报与指定预测版本、采用模式或修订不一致")


def _csv_note(report):
    """Keep saved operator notes intact. Drafts stay out of the saved note field."""
    if report["note"]:
        return report["note"]
    return "系统草稿，未经人工确认\n" + report_narrative.serialize_note(report["note_model"]["sections"])


def _frozen_temperatures(snapshot):
    """Summarize the archived six-hour city blocks only. Never refetch weather for a frozen selection."""
    source = snapshot.get("reference_source") or {}
    weights, weather = source.get("city_weights") or {}, source.get("weather") or {}
    if not weights:
        return None
    cutoff = datetime.fromisoformat(snapshot["cutoff"])
    with localcontext(prec=50, rounding=ROUND_HALF_UP):
        totals = [Decimal(0)] * 4
        mass = Decimal(0)
        for city, raw in weights.items():
            records = [r for r in weather.get(city, []) if r["date"] == snapshot["delivery_date"]]
            if len(records) != 1:
                return None
            record = records[0]
            blocks = record.get("blocks") or []
            if len(blocks) != 4 or None in blocks or not record.get("available_at"):
                return None
            available = datetime.fromisoformat(record["available_at"])
            if available.utcoffset() is None or available > cutoff:
                return None
            weight = Decimal(str(raw))
            if not weight.is_finite() or weight < 0:
                return None
            mass += weight
            for index, value in enumerate(blocks):
                totals[index] += Decimal(str(value)) * weight
        if abs(mass - 1) > Decimal("1e-12") or not all(v.is_finite() for v in totals):
            return None
        return "、".join(f"{6*i:02}–{6*i+6:02} 时 {value:.3f}℃" for i, value in enumerate(totals))


def _candidate_note(snapshot, report):
    note = _csv_note(report)
    context = report["report_context"]
    if snapshot["market"] != "hainan" or context.get("weather_weight_basis") != "equal_city_average":
        return note
    note += "\n系统附注，天气对照为地市等权平均（试算），与预测模型的选日权重分列。"
    if temperatures := _frozen_temperatures(snapshot):
        count = len(snapshot["reference_source"]["city_weights"])
        return note + f"按冻结选日权重汇总 {count} 地市气温，{temperatures}。"
    return note + "缺少可核验的冻结分段温度或权重，未列分段加权气温。"


def forecast_report(dsn, snapshot):
    """Render the CSV from the same report context and notes as the JSON attachment."""
    if snapshot.get("adoption_id"):
        _check_adoption(snapshot, snapshot["adoption_id"])
        report = daily_reports.forecast_report(dsn, snapshot["adoption_id"])
    else:
        report = daily_reports.candidate_report(dsn, snapshot["candidate_id"])
    _check_report(snapshot, report)
    return report, _forecast_text(snapshot, report)


def _forecast_text(snapshot, report):
    if snapshot.get("adoption_id"):
        adopted = {**display_snapshot(snapshot), **manual_reference_fields(snapshot), "note": _csv_note(report)}
        text = report_csv.adopted_csv_text(adopted, report["report_context"])
    else:
        text = report_csv.candidate_csv_text({**report, "note": _candidate_note(snapshot, report)})
    if ledger := forecast_ledger_rows(snapshot):
        stream = StringIO(newline="")
        csv.writer(stream).writerows([[], *ledger])
        text += stream.getvalue()
    return text


def legacy_comparison(dsn, snapshot, report):
    """Reproduce a pre-fix archive for byte comparison only. Keep its original input ledger intact."""
    source = snapshot["reference_source"]
    origin = {k: v for k, v in source["origin"].items() if k != "user_hourly_batches"}
    view = {**display_snapshot(snapshot), "reference_source": {**source, "origin": origin}}
    legacy = {**report, "report_context": daily_reports.build_report_context(dsn, view)}
    legacy["note_model"] = report_narrative.forecast_model(legacy)
    return legacy, _forecast_text(snapshot, legacy)


def review_report(dsn, *, market, portfolio, delivery_date: date, revision: int,
                  candidate_id=None, adoption_id=None):
    """Bind the review to an explicit revision and frozen portfolio, never the full-file cache."""
    if not valid_revision(revision):
        raise ValueError("复盘须明确指定有效结算修订号")
    snapshot = read_snapshot(dsn, market, portfolio, delivery_date, candidate_id, adoption_id)
    build = daily_reports.review_report if adoption_id else daily_reports.candidate_review_report
    report = build(dsn, adoption_id or candidate_id, revision, include_users=True, actual_scope="portfolio")
    _check_report(snapshot, report)
    if report["settlement_revision"] != revision or report["actual_scope"] != "portfolio":
        raise ValueError("复盘实绩与指定结算修订或业务盘范围不一致")
    note = _csv_note(report)
    if market == "hainan" and not report["report_context"].get("observed"):
        note += "\n系统附注，本日报未列交付日格点实况。"
    text = report_csv.review_csv_text({**report, "note": note})
    participants = report["participants"]
    if participants["forecast_complete_users"] < participants["forecast_users"]:
        text += "预测覆盖说明,预测缺户段仅展示已覆盖小计，缺项时段和全天不计算本盘偏差。\r\n"
    return report, text


def _algorithm_batch(report):
    """Reproduce the published algorithm id from the frozen pre-delivery curves."""
    scope = Scope(report["market"], report["portfolio"])
    method = report["method"]
    found = []
    now = datetime.now(LOCAL)
    if report["kind"] == "day_ahead":
        day = date.fromisoformat(report["delivery_date"])
        row = daily_forward.noon_primary(ROOT, day, now)
        if (not row or method != daily_forward.NOON_METHOD or row["algorithm_ids"][method] != report["algorithm_id"]
                or row["cutoff"] != report["cutoff"] or row.get("revision") != report["settlement_revision"]
                or row.get("user_hourly_batch") is not None or row.get("covered") != report["settled"]["users"]
                or row["scores"][method]["hours"] != report["settled"]["hours"]):
            raise ValueError("午间复盘须使用唯一的 D+1 研究留样及其结算评分")
        found.append(daily_forward.check_noon_row(ROOT, day, row))
    else:
        for folder in scope.folders(ROOT / ".local/forecast-validation", "batches"):
            for path in (folder / report["delivery_date"]).glob("*/forecast.json.gz"):
                batch = read_batch(path, now)
                origin = batch["origin"]
                if (batch["kind"] != "daily" or method not in batch["curves"]
                        or batch["market"] != scope.market or batch["portfolio"] != scope.portfolio
                        or origin["day"] != report["delivery_date"] or origin["cutoff"] != report["cutoff"]):
                    continue
                common, hourly, _ = forecast_totals(batch)
                key = fingerprint([scope.portfolio, origin, batch["kind"], batch["frozen_at"], method, hourly[method]])
                if report["algorithm_id"] == f"AF_{scope.market}_{key}":
                    found.append((batch, common, hourly[method]))
    if len(found) != 1:
        raise ValueError("未找到唯一匹配算法编号的日前逐户留样")
    batch, common, hourly = found[0]
    frozen_at = batch["ml_frozen_at"] if method == "ml" else batch["frozen_at"]
    if (hourly != report["forecast"] or frozen_at != report["frozen_at"]
            or batch["origin"]["input_revision"] != report["input_revision"]
            or batch["methods"].get(method) != report["method_version"]
            or len(common) != report["common"] or batch["members"] != report["roster"]
            or len(batch["curves"][method]) != report["coverage"]):
        raise ValueError("日前逐户留样与冻结汇总、批次或名单不一致")
    return batch, common


def _algorithm_attribution(report, arrival):
    batch, common = _algorithm_batch(report)
    members = set(batch["curves"][batch.get("baseline", "similar")]) | set(batch["missing"])
    if (any(arrival[k] != report[k] for k in ("market", "portfolio", "delivery_date", "unit", "settlement_revision"))
            or arrival["source"] != "settlement" or arrival["meter_scope"] != batch["source"]["meter_scope"]
            or arrival["roster_version"] != batch["origin"]["roster_version"]
            or datetime.fromisoformat(arrival["cutoff"]) != datetime.fromisoformat(report["cutoff"])
            or len(arrival["users"]) != len(members) or {u["user_code"] for u in arrival["users"]} != members):
        raise ValueError("复盘实绩与冻结预测的结算来源或逐户名单不一致")
    actuals = {u["user_code"]: u["values"] for u in arrival["users"]
               if u["user_code"] in common and u["status"] in ("complete", "zero")}
    if (len(actuals) != report["settled"]["users"] or any(len(values) != 24 or None in values
                                                         for values in actuals.values())):
        raise ValueError("复盘完整实绩与同户评分覆盖不一致")
    curves = batch["curves"][report["method"]]
    users = [{"user_code": code, "values": list(map(str, curves[code])), "reference_dates": []}
             for code in sorted(common)]
    points = report["settled"]["hours"]
    hourly = review.hourly_attribution({"users": users, "hours": points}, actuals, model_codes=actuals.keys())
    for i, (item, point) in enumerate(zip(hourly, points, strict=True)):
        predicted = exact_sum(str(curves[code][i]) for code in actuals)
        actual = exact_sum(values[i] for values in actuals.values())
        if (Decimal(predicted) != Decimal(point["predicted_mwh"]) or Decimal(actual) != Decimal(point["actual_mwh"])
                or Decimal(item["error_mwh"]) != Decimal(point["error_mwh"])):
            raise ValueError("逐户预测、实绩或偏差加总与同户评分不一致")
    # Aggregate each user's day before ranking so opposite hourly errors cancel within that user.
    daily_users = [{**u, "values": [exact_sum(u["values"])]} for u in users]
    daily_actuals = {code: [exact_sum(values)] for code, values in actuals.items()}
    daily = review.hourly_attribution({"users": daily_users, "hours": [{"hour": 0}]},
                                      daily_actuals, model_codes=actuals.keys())[0]
    daily.pop("hour")
    if Decimal(daily["error_mwh"]) != Decimal(report["settled"]["total_error_mwh"]):
        raise ValueError("逐户全天净偏差与同户评分不一致")
    return hourly, daily


def _algorithm_contributions(report):
    stream = StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow([])
    writer.writerow(["时段偏差归因（MWh）", "仅比较同户完整结算实绩。预测减实绩，低估与高估各列前三户，全天按逐户日净偏差重排。"])
    writer.writerow(["时段起", "可比户", "排除户", "低估户", "低估合计", "高估户", "高估合计", "同户预测", "同户实绩", "同户偏差"])
    settled = report["settled"]
    rows = [(f"{p['hour']:02}:00", a, p["predicted_mwh"], p["actual_mwh"])
            for p, a in zip(settled["hours"], report["error_attribution"], strict=True)]
    rows.append(("全天", report["daily_attribution"], settled["total_forecast_mwh"], settled["total_actual_mwh"]))
    for label, item, predicted, actual in rows:
        writer.writerow([label, item["paired_users"], item["excluded_users"], item["under_users"],
                         display_mwh(item["under_mwh"]), item["over_users"], display_mwh(item["over_mwh"]),
                         display_mwh(predicted), display_mwh(actual), display_mwh(item["error_mwh"])])
    writer.writerow(["时段起", "主要贡献户", "方向", "预测电量", "实绩电量", "偏差"])
    for label, item, _, _ in rows:
        for user in item["contributors"]:
            writer.writerow([label, report_csv._text(user["user_code"]),
                             "低估" if Decimal(user["error_mwh"]) < 0 else "高估",
                             *(display_mwh(user[k]) for k in ("forecast_mwh", "actual_mwh", "error_mwh"))])
    return stream.getvalue()


def algorithm_review(dsn, *, market, portfolio, delivery_date: date, revision: int, algorithm_id, arrival):
    """Review an explicitly requested forward sample on its scored cohort. Never imply adoption."""
    if not algorithm_id or not valid_revision(revision):
        raise ValueError("算法复盘须指定留样编号和有效结算修订号")
    report = algorithm_reports.daily(dsn, algorithm_id, "review")
    if (report["algorithm_id"] != algorithm_id or report["market"] != market or report["portfolio"] != portfolio
            or report["delivery_date"] != delivery_date.isoformat() or report["settlement_revision"] != revision):
        raise ValueError("算法留样与所选市场、业务盘、交付日或结算修订不一致")
    if report.get("user_hourly_batch") is not None:
        raise ValueError("算法实绩来自逐户台账，不能充当结算原件复盘")
    settled = report["settled"]
    noon = market == "hainan" and daily_forward.uses_noon(ROOT, portfolio, delivery_date)
    if noon:
        primary = report.get("source") == "v4" and report["kind"] == "day_ahead"
    else:
        primary = report["kind"] == "daily" and report["primary"]
    if (not primary or report["unit"] != "MWh" or not settled
            or not 0 < settled["users"] <= report["common"] <= report["coverage"] <= report["roster"]):
        raise ValueError("须选择具有同户评分的日前主批留样")
    missing = report["common"] - settled["users"]
    if report["status"] != ("incomplete" if missing else "scored"):
        raise ValueError("同户评分状态与复盘户数不一致")
    hourly, daily = _algorithm_attribution(report, arrival)
    report = {**report, "actual_scope": "common", "report_status": "algorithm_preview",
              "error_attribution": hourly, "daily_attribution": daily}
    text = algorithm_reports.csv_text({**report, "note": _csv_note(report)})
    if noon:
        text += "评分来源,结算原件\r\n"
    scope = "覆盖未齐" if settled["users"] < report["roster"] else "同户覆盖完整"
    text += (f"复盘口径,同户试算（{scope}），未采用。{report['common']} 户共同预测中仅按"
             f" {settled['users']} 户完整实绩计算偏差，排除 {missing} 户。\r\n")
    return report, text + _algorithm_contributions(report)
