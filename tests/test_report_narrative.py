import unittest

from src.forecast import report_narrative as narrative


class ReportNarrativeTest(unittest.TestCase):
    def test_local_temperature_explanation_only_for_new_primary(self):
        for version in (1, 2, 3):
            report = dict(method="weekend_state", method_version=f"hn_layered_v1+weekend_state_v{version}")
            draft = narrative.forecast_model(report, algorithm=True)["sections"][0]["draft"]
            self.assertEqual("超过 2°C" in draft, version == 3)

    def test_forecast_model_keeps_sections_data_driven_and_weather_signed(self):
        report = {
            "report_status": "candidate_preview",
            "method": "manual_reference_days_v1",
            "reference_basis": "检修后负荷回落",
            "reference_segments": [
                {"start_hour": 0, "end_hour": 8, "reference_dates": ["2026-12-10"]},
                {"start_hour": 8, "end_hour": 18, "reference_dates": ["2026-12-11"]},
                {"start_hour": 18, "end_hour": 24, "reference_dates": ["2026-12-10"]},
            ],
            "hours": [
                {"model_subtotal_mwh": "10" if hour == 7 else "30" if hour == 18 else "20",
                 "adopted_mwh": None}
                for hour in range(24)
            ],
            "summary": {"expected_cells": 48, "model_cells": 46, "estimated_cells": None,
                        "group_delta_mwh": None},
            "adjustments": [],
            "report_context": {
                "reference_days": [{"date": "2026-12-10",
                                    "weather": {"temperature_c": "12", "precipitation_mm": "0"}}],
                "weather": {"temperature_c": "10", "precipitation_mm": "3"},
                "retrospective_weight_at": None,
            },
        }
        model = narrative.forecast_model(report)
        self.assertEqual(model["title"], "预测说明")
        self.assertEqual([row["label"] for row in model["sections"]],
                         ["选日依据", "负荷判断", "气象对照", "调整与风险"])
        self.assertIn("人工选日逐时均值", model["sections"][0]["draft"])
        self.assertIn("08:00–18:00 2026-12-11", model["sections"][0]["draft"])
        self.assertIn("峰值 18:00 为 30.000，谷值 07:00 为 10.000", model["sections"][1]["draft"])
        self.assertIn("均温较参考日 -2.00 °C", model["sections"][2]["draft"])
        self.assertIn("模型缺 2 户段", model["sections"][3]["draft"])

    def test_saved_note_round_trips_and_legacy_text_stays_in_last_section(self):
        report = {
            "report_status": "adopted", "method": "manual_reference_days_v1", "hours": [],
            "summary": {"expected_cells": 0, "model_cells": 0, "estimated_cells": 0, "group_delta_mwh": "0"},
            "report_context": {"reference_days": [], "weather": None},
        }
        draft = narrative.forecast_model(report)
        text = narrative.serialize_note([
            {"label": row["label"], "text": "人工修订\n【负荷判断】仍是正文" if index == 1 else row["draft"]}
            for index, row in enumerate(draft["sections"])
        ])
        report["note"] = text
        saved = narrative.forecast_model(report)
        self.assertTrue(saved["saved"])
        self.assertTrue(saved["parsed"])
        self.assertFalse(saved["legacy"])
        self.assertEqual(saved["sections"][1]["text"], "人工修订\n【负荷判断】仍是正文")
        self.assertTrue(saved["sections"][1]["edited"])

        report["note"] = "旧版自由文本\n保留换行"
        legacy = narrative.forecast_model(report)
        self.assertTrue(legacy["legacy"])
        self.assertEqual(legacy["sections"][-1]["text"], report["note"])
        self.assertEqual(legacy["sections"][0]["text"], legacy["sections"][0]["draft"])

    def test_forecast_constant_and_missing_data_do_not_invent_extremes(self):
        report = {
            "report_status": "candidate_preview",
            "method": "manual_reference_days_v1",
            "hours": [{"model_subtotal_mwh": "12"} for _ in range(24)],
            "summary": {"expected_cells": 48, "model_cells": 48},
            "report_context": {"reference_days": [], "weather": None},
        }
        constant = narrative.forecast_model(report)
        self.assertIn("各时段均为 12.000 MWh", constant["sections"][1]["draft"])
        self.assertNotIn("峰值", constant["sections"][1]["draft"])
        self.assertFalse(constant["saved"])
        self.assertFalse(constant["parsed"])
        self.assertFalse(constant["legacy"])

        report["hours"] = []
        report["summary"] = {"expected_cells": 48, "model_cells": 0}
        empty = narrative.forecast_model(report)
        self.assertEqual(empty["sections"][1]["draft"], "暂无可核对的分时电量")
        self.assertEqual(empty["sections"][2]["draft"], "交付日气温与降水资料不足")
        self.assertIn("模型缺 48 户段", empty["sections"][3]["draft"])

    def test_review_focus_quantifies_periods_and_users_without_interpretation_errors(self):
        errors = [None] * 24
        errors[18] = "12"
        errors[7] = "-5"
        report = {
            "actual_scope": "portfolio",
            "participants": {"forecast_users": 10, "settlement_users": 10,
                             "settlement_complete_users": 10},
            "curve": {
                "error": errors, "provisional_error": [None] * 24,
                "total_error_mwh": "7", "provisional_total_error_mwh": None,
                "total_error_rate_pct": "8.5", "provisional_total_error_rate_pct": None,
            },
            "users": [
                {"user_name": "甲", "user_code": "A", "hour": 18, "error_mwh": "8"},
                {"user_name": "", "user_code": "B", "hour": 7, "error_mwh": "-4"},
            ],
            "comparable_users": 10,
            "threshold_pct": 10,
            "weather": {
                "target": {"temperature_c": "9", "precipitation_mm": "2"},
                "observed": {"temperature_c": "10", "precipitation_mm": "3"},
            },
            "note": None,
        }
        model = narrative.review_model(report)
        focus = model["sections"][1]["draft"]
        self.assertIn("18:00 偏差最大，高估 12.000 MWh", focus)
        self.assertIn("其余重点时段：07:00 -5.000 MWh", focus)
        self.assertIn("重点用户：甲（18:00，+8.000 MWh）、B（07:00，-4.000 MWh）", focus)
        self.assertIn("均温预报较实况 -1.00 °C", model["sections"][2]["draft"])
        self.assertIn("日降水预报较实况 -1.00 mm", model["sections"][2]["draft"])

        report["users"] = [{"user_code": "A", "meter_scope": "meter:test", "actuals": ["1"] * 24}]
        full = narrative.review_model(report)
        self.assertNotIn("重点用户", full["sections"][1]["draft"])

    def test_review_zero_and_offsetting_errors_do_not_invent_a_peak(self):
        report = {
            "actual_scope": "portfolio",
            "participants": {"forecast_users": 10, "settlement_users": 10,
                             "settlement_complete_users": 10},
            "curve": {
                "error": ["0"] * 24, "provisional_error": [],
                "total_error_mwh": "0", "provisional_total_error_mwh": None,
                "total_error_rate_pct": "0", "provisional_total_error_rate_pct": None,
            },
            "users": [],
            "comparable_users": 10,
            "threshold_pct": 10,
            "weather": {"target": None, "observed": None},
            "note": None,
        }
        zero = narrative.review_model(report)
        self.assertEqual(
            zero["sections"][1]["draft"],
            "可计算时段净偏差均为 0.000 MWh；可比 10 户，未发现超过 10% 的用户时段",
        )
        self.assertEqual(zero["sections"][3]["draft"], "当前无显著偏差，继续跟踪后续实绩")

        report["users"] = [
            {"user_name": "小误", "user_code": "B", "hour": 7, "error_mwh": "-1"},
            {"user_name": "大误", "user_code": "A", "hour": 18, "error_mwh": "3"},
        ]
        offsetting = narrative.review_model(report)
        self.assertIn(
            "重点用户：大误（18:00，+3.000 MWh）、小误（07:00，-1.000 MWh）",
            offsetting["sections"][1]["draft"],
        )
        self.assertEqual(offsetting["sections"][3]["draft"], "核查 大误 在 18:00 的分户偏差")

        report["users"] = []
        report["curve"] = {
            "error": [None, "-2"], "provisional_error": ["1"],
            "total_error_mwh": None, "provisional_total_error_mwh": "1",
            "total_error_rate_pct": None, "provisional_total_error_rate_pct": "10",
        }
        provisional = narrative.review_model(report)
        self.assertEqual(
            provisional["sections"][1]["draft"],
            "01:00 偏差最大，低估 2.000 MWh；其余重点时段：00:00 +1.000 MWh；"
            "可比 10 户，未发现超过 10% 的用户时段",
        )
        self.assertEqual(provisional["sections"][3]["draft"], "核查 01:00 的负荷变化与参考日选择")

    def test_review_keeps_saved_note_when_tied_hourly_errors_arrive(self):
        note = "【全天表现】待核\n【偏差定位】交接\n  【夜班】检查\n【气象偏差】\n【改进措施】跟进"
        report = {"curve": {"error": [None] * 24}, "note": note}
        missing = narrative.review_model(report)["sections"]
        self.assertEqual(missing[1]["draft"], "暂无可比时段或用户")
        self.assertEqual(missing[3]["draft"], "核对结算文件和名单，待实绩到齐后复算")

        report["participants"] = {"settlement_users": 1, "settlement_complete_users": 1}
        report["curve"] = {"error": ["0", "-2", "2"] + ["0"] * 21, "total_error_mwh": "0"}
        sections = narrative.review_model(report)["sections"]
        self.assertEqual(sections[1]["draft"], "01:00 偏差最大，低估 2.000 MWh；其余重点时段：02:00 +2.000 MWh")
        self.assertEqual(sections[3]["draft"], "核查 01:00 的负荷变化与参考日选择")
        self.assertEqual(sections[1]["text"], "交接\n【夜班】检查")
        self.assertEqual(narrative.serialize_note(sections), note)

    def test_algorithm_models_use_algorithm_labels_and_frozen_weather(self):
        forecast = {
            "report_type": "forecast", "algorithm_id": "AF_test", "name": "相似日分时加权",
            "coverage": 20, "common": 18, "roster": 20, "forecast": ["10"] * 24,
            "weather": {
                "target": {"temperature_c": "20", "precipitation_mm": "1"},
                "references": [{"date": "2026-12-10", "weather": {"temperature_c": "18"}}],
            },
            "note": None,
        }
        model = narrative.forecast_model(forecast, algorithm=True)
        self.assertEqual(model["sections"][0]["label"], "预测依据")
        self.assertIn("2026-12-10", model["sections"][0]["draft"])
        self.assertIn("同批可比 18/20 户", model["sections"][3]["draft"])

        review = {
            "report_type": "review", "algorithm_id": "AF_test", "common": 3,
            "status": "scored",
            "settled": {
                "users": 2, "total_error_mwh": "1", "wape_pct": "10.0001",
                "hours": [{"error_mwh": "1" if hour == 5 else "0"} for hour in range(24)],
                "rates": ["10.0001"] * 24, "bands": ["over_10"] * 24,
            },
            "weather": {"target": None, "observed": None},
            "note": None,
        }
        review_model = narrative.review_model(review)
        self.assertEqual(review_model["title"], "复盘分析")
        self.assertIn("组合 WAPE 10.00%", review_model["sections"][0]["draft"])
        self.assertIn("05:00 偏差 +1.000 MWh，偏差率 >+10.00%", review_model["sections"][1]["draft"])

        review["settled"]["hours"] = [{"error_mwh": "0"} for _ in range(24)]
        zero = narrative.review_model(review)
        self.assertEqual(zero["sections"][1]["draft"], "可评时段偏差均为 0.000 MWh")
        self.assertEqual(zero["sections"][3]["draft"], "当前无显著偏差，继续跟踪后续实绩")


if __name__ == "__main__":
    unittest.main()
