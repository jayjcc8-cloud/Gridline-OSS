from datetime import datetime
from decimal import Decimal
from unittest import TestCase
from unittest.mock import Mock

from src.markets import LOCAL
from src.modeling import settlement_clock, similar_tie
from src.modeling.load_patterns import DAY


class DeliveryTests(TestCase):
    def setUp(self):
        self.start = datetime(2026, 12, 16, tzinfo=LOCAL)

    def test_receipt_events_deduplicate_simultaneous_imports_and_keep_both_limits(self):
        conn = Mock()
        start, end = self.start, self.start+4*DAY
        conn.execute.return_value.fetchall.return_value = [{"t": start+DAY}]*3
        for market in ("guangdong", "hainan"):
            self.assertEqual(settlement_clock.receipt_times(market, conn, start, end), [start, start+DAY, end])
            self.assertEqual(conn.execute.call_args.args[1], (start, end, start, end))
        for t in (end+DAY, end.replace(tzinfo=None)):
            with self.assertRaises(ValueError):
                settlement_clock.receipt_times("hainan", conn, t, end)


class TieTests(TestCase):
    def test_total_distance_includes_flat_cost_and_chooses_cheapest_hours(self):
        # A single cheap hour has insufficient capacity. Activating the costly third hour is unnecessary.
        hours = [(Decimal(hi), Decimal(lo), Decimal(0), Decimal(0)) for hi, lo in ((3, 1), (6, 2), (11, 10))]
        result = similar_tie._radius(hours)
        self.assertEqual(result["interval_saved_mwh"], [7, 7])
        self.assertEqual(result["tie_mwh"], Decimal("5.5"))
        self.assertEqual(similar_tie._radius([(-a, -b, -hi, -lo) for a, b, lo, hi in hours]), result)

    def test_signed_tie_zero_ambiguity_and_large_precision(self):
        v = Decimal("0.12345678901234567890123456789999")
        actual = {"a": [0]*24}
        one = {"a": [v]+[0]*23, "b": [0]*24}
        two = {"a": [0]*24, "b": [0]*24}
        def check(a, b):
            return similar_tie.sensitivity({"manual": a, "similar": b}, actual)
        self.assertEqual(check(one, two)["tie_mwh"], Decimal("0.061728394506172839450617283949995"))
        self.assertEqual(check(two, one)["direction"], "manual")
        self.assertEqual(check(one, one)["direction"], "identical")
        two["b"][0] = -1
        self.assertEqual(check(one, two)["direction"], "ambiguous")
        with self.assertRaises(ValueError):
            check(one, actual)
