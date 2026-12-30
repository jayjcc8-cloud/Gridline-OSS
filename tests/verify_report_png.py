"""Offline check with synthetic reports and anonymous portfolio tables. Run with python -m tests.verify_report_png."""

from pathlib import Path
from struct import unpack
from tempfile import TemporaryDirectory

from src import daily_png
from src.forecast import report_narrative
from src.forecast.review import hourly_accuracy


def fixture():
    """Create fresh DTOs and approval records in memory, without opening any archive."""
    common = dict(market="hainan", portfolio="海南零售", unit="MWh")
    weather = dict(source="合成气象", temperature_c="28", precipitation_mm="0")
    values = [str(20 - abs(h - 12)) for h in range(24)]
    total = str(sum(map(int, values)))
    reference = dict(date="2035-07-03", hours=values, total_mwh=total, covered_users=2,
                     expected_users=2, status="available", reason=None, weather=weather)
    forecast = dict(
        **common, report_type="forecast", report_status="candidate_preview",
        candidate_id="FC_" + "a" * 64, adoption_id=None, mode=None, delivery_date="2035-07-10",
        cutoff="2035-07-09T11:00:00+08:00", forecast_settlement_revision=1,
        scope="roster", method="reference_pool_v1", expected_users=2, adjustments=[], note=None,
        calendar_basis=None, reference_window_dates=None,
        hours=[dict(hour=h, model_count=2, model_subtotal_mwh=v, model_mwh=v, adopted_mwh=None)
               for h, v in enumerate(values)],
        summary=dict(model_subtotal_mwh=total, model_mwh=total, model_cells=48, expected_cells=48,
                     estimated_cells=None, group_delta_mwh=None, adopted_mwh=None),
        report_context=dict(day_type="工", weather=weather, reference_days=[reference],
                            weather_weight_basis="equal_city_average", weather_weight_gap=None),
    )
    forecast["note_model"] = report_narrative.forecast_model(forecast)

    errors = [-1, 2, 0, 0] * 6
    points = [dict(hour=h, predicted_mwh=str(10 + e), actual_mwh="10", error_mwh=str(e))
              for h, e in enumerate(errors)]
    accuracy = hourly_accuracy(points, True, "error_mwh")
    review = dict(
        **common, report_type="review", algorithm_id="AF_hainan_" + "b" * 64,
        kind="day_ahead", source="v4", primary=True, name="合成测试方案", method="weekend_state",
        method_version="synthetic_v1", branch=None, zeroed=None, delivery_date="2035-07-08",
        cutoff="2035-07-07T12:00:00+08:00", frozen_at="2035-07-07T12:01:00+08:00",
        through="2035-07-06", input_revision=1, settlement_revision=2, status="incomplete",
        roster=3, common=3, coverage=3, forecast=[str(15 + e) for e in errors], total_mwh="366",
        peers={}, note="应被确认文案替换的合成旧注释",
        settled=dict(users=2, hours=points, total_forecast_mwh="246", total_actual_mwh="240",
                     total_error_mwh="6", total_error_rate_pct=accuracy["daily_mean_error_rate_pct"],
                     wape_pct="7.5", rates=accuracy["hourly_error_rates_pct"], bands=accuracy["hourly_bands"]),
        weather=dict(target=weather, observed={**weather, "temperature_c": "29"}, observed_cutoff=None,
                     weight_basis="equal_city_average", weight_gap=None, references=[]),
    )
    review["note_model"] = report_narrative.review_model(review)
    texts = {
        "forecast": "【选日依据】选取合成参考日。\n【负荷判断】中午负荷最高。\n"
                    "【气象对照】两日均温相同。\n【调整与风险】保留候选值。\n  仅供测试。",
        "review": "【全天表现】两户暂评。\n【偏差定位】首小时低估 1 MWh。\n"
                  "【气象偏差】预报低于实况 1°C。\n【改进措施】补齐剩余一户后重评。",
    }
    draft = daily_png.make_draft("synthetic", texts)
    daily_png.confirm(draft, {k: a["id"] for k, a in draft["articles"].items()})
    return {"forecast": forecast, "review": review}, draft


def main():
    reports, draft = fixture()
    context = reports["forecast"]["report_context"]
    ref = context["reference_days"][0]
    days = ["2035-07-03", "2035-06-26", "2035-06-19", "2035-06-12", "2035-06-05", "2035-05-29"]
    context["reference_days"] = [
        dict(ref, date=day, weather=dict(ref["weather"], temperature_c=temp))
        for day, temp in zip(days, ("28", "18.8", "27", "", "33.1", None), strict=True)]
    plans = [dict.fromkeys(days[:4], .25)] * 4 + [{days[4]: .00005, days[0]: .99995}]
    reports["forecast"]["reference_usage"] = daily_png._reference_usage([(plans, []), ([], [days[5]])])
    reports["forecast"]["reference_samples"] = ["合成参考样本" * 64] * 256
    render_pair(reports, draft)
    concise = {kind: "\n".join(row["text"].splitlines()[:2]) for kind, row in draft["articles"].items()}
    compact = daily_png.make_draft("synthetic-compact", concise)
    daily_png.confirm(compact, {k: a["id"] for k, a in compact["articles"].items()})
    render_pair(reports, compact)
    plain = daily_png.make_draft("synthetic-plain", {
        "forecast": "按近期同类日估算，预计午后用电回落。",
        "review": "午后实际用电低于预测，偏差主要来自两户，具体原因尚待核实。"})
    daily_png.confirm(plain, {k: a["id"] for k, a in plain["articles"].items()})
    render_pair(reports, plain)
    verify_reviews()


def verify_reviews():
    from PIL import Image
    from src.forecast.daily_reports import sheet_values
    from src.report_image import render
    from tests.test_hainan_review import BASELINE

    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "review.png"
        for day, gold in BASELINE.items():
            sheet = dict(portfolio="海南零售", date=day, source="原表",
                         **sheet_values("hainan", gold["forecast"], gold["actual"]))
            for article in ("偏差集中在午后。", "验" * 800):
                render(path, sheet, {}, [dict(label="复盘分析", text=article)], "复盘日报", preview=True)
                with Image.open(path) as image:
                    image.load()
                    assert image.width == 2320 and image.height >= 1972
                    # Prose cannot move or repaint data, title, curve or table.
                    fixed = (image.crop((0, 0, 2320, 1218)).tobytes(), image.crop((1356, 322, 2256, 1800)).tobytes())
                    if len(article) == 800:
                        assert fixed == original and image.height > 1972
                    else:
                        original = fixed
            print(f"合成表格和曲线独立于文案 {day}")


def render_pair(reports, draft):
    with TemporaryDirectory(prefix="gridline-synthetic-") as tmp:
        directory = Path(tmp)
        daily_png._render(directory, reports, draft)
        assert {p.name for p in directory.iterdir()} == {
            "海南预测日报_2035-07-10.png", "海南复盘日报_2035-07-08.png",
        }
        for path in sorted(directory.iterdir()):
            with path.open("rb") as stream:
                assert stream.read(16) == b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR", path.name
                width, height = unpack(">II", stream.read(8))
                stream.seek(-12, 2)
                assert stream.read() == bytes.fromhex("00000000 49454e44 ae426082"), path.name  # IEND
            assert width == 2320 and height > width // 2, (path.name, width, height)
            print(f"合成联验通过 {path.name} {width}×{height}")


if __name__ == "__main__":
    main()
