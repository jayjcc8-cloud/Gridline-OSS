import unittest
from datetime import date

from src.modeling import (
    direct_load,
)
from src.modeling.load_patterns import DAY


class ThermalTests(unittest.TestCase):
    def setUp(self):
        self.end = date(2026, 12, 9)
        self.calendar, self.temps, self.curves = {}, {}, {}
        for i in range(84):
            d = self.end-i*DAY
            work = d.weekday() < 5
            self.calendar[d] = "一工工工工六日"[d.weekday()]
            t = 18+i%13
            self.temps[d] = [t]*4
            self.curves[d] = [10+max(0, t-24)*(3 if work else 0)]*24
        self.cache = {}

    def fit(self, target, forecast, interaction=True):
        return direct_load.predict(self.curves, self.calendar, self.end, target, self.temps, forecast,
                                   self.cache, interaction=interaction)

    def test_day_slopes_share_baseline_and_keep_cache_separate(self):
        for kind, sign in (("工", 1), ("日", -1)):
            self.cache.clear()
            f = {"blocks": [29]*4}
            original = self.fit(kind, f, False)
            enhanced = self.fit(kind, f)
            self.assertEqual(original["stages"], {m: enhanced["stages"][m] for m in direct_load.STAGES})
            self.assertNotIn("interaction", original["blocks"][0])
            p = enhanced["stages"]
            self.assertGreater(sign*(float(p["thermal"][0])-float(p["direct"][0])), 0)

    def test_no_extrapolation_and_no_holiday_inference(self):
        for label, forecast in [("法1", {"blocks": [21]*4}), ("六", {"blocks": [35]*4}), ("工", None)]:
            self.cache.clear()
            result = self.fit(label, forecast)
            self.assertEqual(result["stages"]["direct"], result["stages"]["thermal"])
            self.assertFalse(any(b["interaction"] for b in result["blocks"]))

    def test_low_temperature_range_and_per_block_support(self):
        for day in self.temps:
            if day.weekday() >= 5:
                self.temps[day][0] = 20
        fit = self.fit("工", {"blocks": [23]*4})
        self.assertEqual([b["interaction"] for b in fit["blocks"]], [False, True, True, True])
        self.assertEqual(fit["stages"]["direct"][:6], fit["stages"]["thermal"][:6])
