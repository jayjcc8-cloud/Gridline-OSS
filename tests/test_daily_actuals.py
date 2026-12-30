"""Daily monitoring must account for the frozen business portfolio, not just file rows."""

from contextlib import nullcontext
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
import unittest
from unittest.mock import Mock, patch

from src import daily_actuals as daily
from src import daily_tables
from src.markets import LOCAL


DAY = date(2026, 12, 20)
CUTOFF = datetime(2026, 12, 19, 10, tzinfo=LOCAL)
SCOPE = "hainan_user_rollup"


def row(code, values, status="VALID"):
    return {"user_code": code, "record_status": status,
            "amounts": [Decimal(n) if n is not None else None for n in values]}


class DailyActuals(unittest.TestCase):
    def setUp(self):
        self.roster = {
            "members": ["A", "B"], "scopes": {"A": SCOPE, "B": SCOPE}, "conflicts": {},
            "roster_version": "R1", "market": "hainan", "delivery_date": DAY.isoformat(),
            "portfolio": "测试盘", "cutoff": CUTOFF.isoformat(),
            "sources": [{"known_at": CUTOFF.isoformat()}],
        }
        self.context = {
            "meter_scope": SCOPE, "revision": 18, "trial": True, "snapshot_id": "S18",
            "available_at": "2026-12-23T10:00:00+08:00", "availability_basis": "inferred",
            "unit": "MWh", "unit_status": "INFERRED", "interval_status": "INFERRED",
            "interval_semantics": "HOUR_STARTING", "display_timezone": "Asia/Shanghai", "semantics_id": "HN1",
            "source_timezone_status": "NOT_CONFIRMED", "availability_status": "INFERRED", "day_type": "日",
        }
        self.refs = [(DAY - timedelta(days=7*i), [Decimal(10)] * 24) for i in (1, 2, 3)]

    def reports(self, rows, history=None):
        return daily._reports(self.roster, self.context, CUTOFF, rows, history or {})

    def test_same_count_and_amount_cannot_hide_replaced_member(self):
        arrival, anomalies = self.reports([row("A", [6]*24), row("C", [4]*24)])
        summary = arrival["summary"]
        self.assertEqual((summary["expected_users"], summary["received_users"], summary["missing_users"]), (2, 1, 1))
        self.assertEqual(arrival["excluded"], ["C"])
        self.assertEqual(arrival["users"][1]["status"], "absent")
        self.assertEqual(arrival["users"][1]["values"], [None]*24)
        self.assertEqual(arrival["hours"][0], {"hour": 0, "users": 1, "mwh": "6"})
        self.assertEqual(summary["observed_mwh"], "144")
        self.assertIsNone(summary["total_mwh"])
        self.assertEqual(anomalies["summary"]["absent_users"], 1)
        self.assertEqual(anomalies["users"][1]["flags"], ["absent"])

    def test_missing_hours_measured_zero_and_scope_are_distinct(self):
        rows = [row("A", [None] + [0]*23, "PARTIAL"), row("B", [0]*24)]
        arrival, anomalies = self.reports(rows, {"A": self.refs})
        self.assertEqual(arrival["users"][0]["missing_hours"], [0])
        self.assertEqual(arrival["users"][1]["status"], "zero")
        self.assertEqual((arrival["summary"]["zero_users"], arrival["summary"]["missing_hours"]), (1, 1))
        a = next(u for u in anomalies["users"] if u["user_code"] == "A")
        self.assertEqual(a["flags"], ["missing_hours"])
        self.assertEqual(a["compared_hours"], 23)
        self.assertIsNone(a["hours"][0]["difference_mwh"])
        self.assertIsNone(a["difference_mwh"])
        self.roster["scopes"]["B"] = "other"
        arrival, anomalies = self.reports(rows)
        self.assertEqual(arrival["users"][1]["status"], "scope")
        self.assertIsNone(arrival["hours"][0]["mwh"])
        self.assertEqual(arrival["summary"]["scope_users"], 1)
        self.assertEqual(anomalies["users"][1]["flags"], ["scope"])

    def test_total_and_hourly_change_are_separate(self):
        rows = [row("A", [12]*12 + [8]*12), row("B", [12]*24)]
        arrival, anomalies = self.reports(rows, {"A": self.refs, "B": self.refs})
        self.assertEqual(arrival["summary"]["total_mwh"], "528")
        self.assertTrue(arrival["trial"])
        a, b = anomalies["users"]
        self.assertEqual((a["difference_mwh"], a["hourly_absolute_difference_mwh"]), ("0", "48"))
        self.assertEqual(a["hours"][23]["difference_mwh"], "-2")
        self.assertEqual(b["flags"], ["high"])
        self.assertEqual(anomalies["summary"]["flagged_users"], 1)
        self.assertEqual(anomalies["summary"]["compared_users"], 2)
        self.assertEqual((a["shape_mwh"], a["shape_peak_hour"], a["shape_peak_difference_mwh"]), ("24", 0, "2"))
        self.assertEqual((b["shape_mwh"], b["shape_peak_hour"], b["shape_peak_difference_mwh"]), ("0", None, None))
        self.assertEqual(anomalies["focus"], {
            "daily": ["B"], "shape": ["A"], "compared_users": 2, "difference_mwh": "48",
            "peak_hour": 0, "peak_difference_mwh": "4", "peak_users": ["A", "B"],
        })
        json.dumps((arrival, anomalies), allow_nan=False)

    def test_partial_shape_uses_shared_hours_only_and_is_excluded_from_daily_and_peak_contribution(self):
        _, anomalies = self.reports([row("A", [8, None, 12] + [None]*21, "PARTIAL"), row("B", [9]*24)],
                                    {"A": self.refs, "B": self.refs})
        user = next(u for u in anomalies["users"] if u["user_code"] == "A")
        self.assertEqual((user["compared_hours"], user["shape_mwh"], user["shape_peak_hour"]), (2, "2", 0))
        self.assertEqual((user["peak_hour"], user["peak_difference_mwh"]), (0, "-2"))
        self.assertEqual([h["shape_difference_mwh"] for h in user["hours"]], ["-2", None, "2"] + [None]*21)
        self.assertEqual(anomalies["focus"], {
            "daily": ["B"], "shape": ["A"], "compared_users": 1, "difference_mwh": "-24",
            "peak_hour": 0, "peak_difference_mwh": "-1", "peak_users": ["B"],
        })
        table = list(daily_tables._anomalies(anomalies))
        partial = next(r for r in table if r[0] == "曲线移位")
        self.assertEqual(partial[1:6], [1, "A", 2, None, "2"])
        self.assertIsNone(partial[10])

    def test_shape_is_undefined_for_zero_denominator_negative_or_too_little_data(self):
        empty = [(d, [Decimal(0)] * 24) for d, _ in self.refs]
        for values, refs in (([0]*24, self.refs), ([1]*24, empty), ([1]+[None]*23, self.refs),
                             ([-1]+[1]*23, self.refs), ([1]*24, self.refs[:2])):
            self.assertEqual(daily._shape(row("A", values)["amounts"], refs), ([None]*24, None))
        # A repeating three-day mean must not turn a proportional profile into a small apparent change.
        repeating = [(d, [Decimal(x), Decimal(2*x)] + [Decimal(0)]*22)
                     for (d, _), x in zip(self.refs, (1, 1, 2), strict=True)]
        _, shifted = daily._shape(row("A", [3, 6] + [0]*22)["amounts"], repeating)
        self.assertEqual(Decimal(shifted), 0)

    def test_top_three_are_deterministic_and_a_flat_portfolio_has_no_peak(self):
        self.roster.update(members=list("DCBA"), scopes=dict.fromkeys("ABCD", SCOPE))
        rows = [row(code, [11 if code in "AC" else 9] * 24) for code in "DCBA"]
        _, report = self.reports(rows, dict.fromkeys("ABCD", self.refs))
        self.assertEqual(report["focus"], {
            "daily": ["A", "B", "C"], "shape": [], "compared_users": 4, "difference_mwh": "0",
            "peak_hour": None, "peak_difference_mwh": None, "peak_users": [],
        })

    def test_recent_and_weather_use_fixed_dates_and_keep_incomplete_measurements_blank(self):
        _, report = self.reports([row("A", [12]*24)], {"A": self.refs})
        store = Mock()
        store._user_days.return_value = [
            dict(row(code, [0]*24), reading_date=DAY-timedelta(days=i))
            for i in (3, 2, 1) for code in ("A", "B") if not (i == 2 and code == "B")
        ]
        daily._recent(store, Mock(), DAY, {"A", "B"}, report)
        a, b = report["users"]
        self.assertEqual(a["recent_mwh"], ["0"]*3)
        self.assertTrue(a["recent_zero"])
        self.assertEqual(b["recent_mwh"], ["0", None, "0"])
        self.assertIsNone(b["recent_zero"])
        self.assertEqual(report["recent_dates"], ["2026-12-17", "2026-12-18", "2026-12-19"])
        source = {"source_version": "W1", "available_at": self.context["available_at"]}
        cells = {(city, h): (Decimal(24), None, None, None, Decimal(0) if h else None)
                 for city in daily.weather_comparison.CITY_IDS for h in range(24)}
        with patch.object(daily.weather_archive, "weather_batches", return_value=[(DAY, source, cells)]) as compare:
            report["weather"] = daily._weather(report)
        dates = [DAY, *(d for d, _ in self.refs)]
        self.assertEqual(compare.call_args.kwargs["day_cutoffs"],
                         dict.fromkeys(dates, datetime.fromisoformat(self.context["available_at"])))
        self.assertFalse(compare.call_args.kwargs["forecast"])
        point = report["weather"]["days"][0]
        self.assertEqual((point["temperature_c"], point["precipitation_mm"]), ("24", None))
        self.assertIn([str(DAY), "不全", "24", None, "W1", self.context["available_at"]],
                      list(daily_tables._anomalies(report)))
        with patch.object(daily.weather_archive, "weather_batches", side_effect=FileNotFoundError):
            missing = daily._weather(report)
        self.assertIsNone(missing["days"][0]["temperature_c"])
        self.assertEqual(missing["days"][0]["status"], "missing")
        json.dumps(report, allow_nan=False)

    def test_weather_available_upstream_but_received_late_is_not_a_local_observation(self):
        _, report = self.reports([])
        rows = [{"location_id": city, "valid_time": f"{DAY}T{h:02d}:00:00+08:00",
                 "available_at": self.context["available_at"], "ingested_at": "2026-12-23T10:00:01+08:00",
                 "source_version": "W1", "variables_and_units": json.dumps({
                     "model": "local", "temperature_2m": 25, "units": {"temperature_2m": "°C"}})}
                for city in daily.weather_comparison.CITY_IDS for h in range(24)]
        with (patch.object(daily.weather_archive, "_weather_rows", return_value=rows),
              patch.object(daily.weather_archive, "receipt_identity", return_value=None),
              patch.object(daily.weather_archive, "_receipts", return_value=({}, []))):
            self.assertIsNone(daily._weather(report)["days"][0]["temperature_c"])
            for cell in rows:
                cell["ingested_at"] = self.context["available_at"]
            self.assertEqual(daily._weather(report)["days"][0]["temperature_c"], "25")
            # A nonterminating 18-city average distinguishes the archive's hourly precision
            # from rounding each observation to the daily report precision prematurely.
            for cell in rows:
                reading = json.loads(cell["variables_and_units"])
                reading["temperature_2m"] = 39 if cell["location_id"] == rows[0]["location_id"] else 0
                cell["variables_and_units"] = json.dumps(reading)
            self.assertEqual(daily._weather(report)["days"][0]["temperature_c"], "2.166666666666666666666666669")

    def test_missing_day_and_short_history_are_not_zero(self):
        arrival, anomalies = self.reports([])
        self.assertEqual(arrival["summary"]["status"], "no_data")
        self.assertIsNone(arrival["summary"]["observed_mwh"])
        self.assertEqual(anomalies["summary"]["flagged_users"], 0)
        self.assertTrue(anomalies["summary"]["batch_missing"])
        self.assertIsNone(anomalies["focus"]["difference_mwh"])
        self.assertEqual(anomalies["focus"]["daily"], [])
        self.assertEqual(anomalies["summary"]["absent_users"], 0)
        _, anomalies = self.reports([row("A", [1]*24)], {"A": self.refs[:2]})
        self.assertEqual(anomalies["summary"]["insufficient_reference_users"], 2)
        self.assertIsNone(anomalies["users"][0]["hourly_absolute_difference_mwh"])
        with self.assertRaisesRegex(ValueError, "重复"):
            self.reports([row("A", [1]*24)]*2)

    def test_equal_opposite_meter_errors_remain_visible(self):
        store = Mock(MONITOR_HAS_DAILY_TOTAL=True)
        store.monitor_readings.return_value = [
            {**row(code, [1]*24), "source_row": i, "source_sha256": "digest", "status": "未确认",
             "daily_amount": Decimal(reported), "reference_totals": []}
            for i, (code, reported) in enumerate((("A", 25), ("A", 23), ("C", 2)), 1)
        ]
        checks = daily._meter_checks(store, Mock(), self.context, {"A", "B"})
        self.assertEqual((checks["received_points"], checks["flagged_points"]), (2, 2))
        self.assertEqual([r["flags"] for r in checks["exceptions"]], [["daily_check"], ["daily_check"]])
        self.assertEqual(checks["sources"], [dict(sha256="digest", received_points=2, confirmed_points=0,
                                                  unconfirmed_points=2, unknown_points=0)])

    def test_complete_readings_do_not_imply_confirmation(self):
        store = Mock(MONITOR_HAS_DAILY_TOTAL=True)
        store.monitor_readings.return_value = [
            {**row("A", [1]*24), "source_row": i, "source_sha256": digest, "status": state,
             "daily_amount": Decimal(24), "reference_totals": []}
            for i, (digest, state) in enumerate([("b", None), ("a", "已确认"), ("b", "未确认"), ("a", "其他")])
        ]
        checks = daily._meter_checks(store, Mock(), self.context, {"A"})
        self.assertEqual(checks["flagged_points"], 0)
        self.assertEqual(checks["sources"], [
            dict(sha256="a", received_points=2, confirmed_points=1, unconfirmed_points=0, unknown_points=1),
            dict(sha256="b", received_points=2, confirmed_points=0, unconfirmed_points=1, unknown_points=1)])

    def test_late_roster_stays_retrospective_and_wrong_market_is_rejected(self):
        self.roster["sources"].append({"known_at": (CUTOFF + timedelta(seconds=1)).isoformat()})
        arrival, anomalies = self.reports([])
        self.assertTrue(arrival["roster_retrospective"] and anomalies["roster_retrospective"])
        with self.assertRaisesRegex(ValueError, "海南"):
            daily.build_actuals("test", market="guangdong", portfolio="测试盘", delivery_date=DAY,
                                cutoff=CUTOFF, roster_version="R1", settlement_revision=18)

    def test_entrypoint_pins_roster_and_settlement_and_keeps_ledger_separate(self):
        conn = Mock()
        conn.execute.return_value.fetchone.return_value = {"tbl": "user_hourly"}
        conn.execute.return_value.fetchall.return_value = [
            {"user_code": code, "hours_mwh": [Decimal(3)]*24, "batch_id": 19, "row_count": 2,
             "content_sha256": "digest", "fetched_at": CUTOFF + timedelta(days=2), "unit": "MWh"}
            for code in ("A", "B")
        ]
        with (patch.object(daily, "read_snapshot", return_value=nullcontext(conn)),
              patch.object(daily.market_store("hainan"), "monitor_readings", return_value=[]),
              patch.object(daily.market_store("hainan"), "_user_days", return_value=[]),
              patch.object(daily.weather_archive, "weather_batches", side_effect=FileNotFoundError),
              patch.object(daily, "delivery_roster", return_value=self.roster) as freeze,
              patch.object(daily.monitor, "_context", return_value=(self.context, CUTOFF, [])),
              patch.object(daily, "day_facts", return_value=[row("A", [2]*24)]) as read):
            arrival, anomalies = daily.build_actuals("test", market="hainan", portfolio="测试盘",
                delivery_date=DAY, cutoff=CUTOFF, roster_version="R1", settlement_revision=18)
        freeze.assert_called_once_with(conn, "hainan", "测试盘", DAY, CUTOFF, "R1", persist=False)
        self.assertEqual(read.call_args.args[1:], (conn, DAY, 18))
        self.assertEqual(arrival["ledger"]["batch_id"], 19)
        self.assertFalse(arrival["roster_retrospective"])
        self.assertEqual(arrival["ledger"]["different_hours"], 24)
        self.assertEqual(arrival["ledger"]["compared_users"], 1)
        self.assertIsNone(arrival["summary"]["total_mwh"])
        self.assertEqual(anomalies["settlement_revision"], 18)
