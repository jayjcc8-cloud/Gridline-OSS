from datetime import date
from importlib.util import find_spec
from unittest import TestCase, skipUnless
from unittest.mock import patch

from tests.hainan_models import hainan_shift as shift


@skipUnless(find_spec("numpy"), "使用负荷实验环境运行")
class AccountShift(TestCase):
    def setUp(self):
        import numpy as np

        self.history = np.ones((35, 2, 24))
        self.base = [4.0] * 24
        self.accounts = ["a", "b"]

    def predict(self):
        return shift.predict(self.base, self.history, self.accounts)

    def test_five_days_do_not_trigger_six_move_only_one_account_once(self):
        import numpy as np

        self.history[-5:, 0, 0] += 2
        self.history[-5:, 0, 12] -= 1
        self.history[-5:, 0, 13] -= 1
        self.assertEqual(self.predict()["signals"], [])
        self.history[-6] = self.history[-5]
        result = self.predict()
        self.assertEqual(
            result["signals"],
            [
                {"account": "a", "hour": 0, "direction": "up", "days": 6},
                {"account": "a", "hour": 12, "direction": "down", "days": 6},
            ],
        )
        self.assertAlmostEqual(sum(result["shifted"]), sum(self.base))
        self.assertAlmostEqual(result["shifted"][0], 4 + 12 / 7)
        np.testing.assert_allclose(result["delta"][1:12], 0, atol=1e-12)
        self.history[-1] = self.history[0]
        self.assertEqual(self.predict()["signals"], [])

    def test_noisy_week_dampens_only_its_own_shift(self):
        import numpy as np

        # Identical block shifts. Only account a becomes less consistent within blocks.
        self.history[-7:, :, 0] += 2
        self.history[-7:, :, 12:14] -= 1
        noise = np.tile([1, -1, 1, -1, 1, -1, 0], 5) * 0.25
        self.history[:, 0, 1] += noise
        self.history[:, 0, 2] -= noise
        self.history[-7:, 0, 1] += noise[-7:]
        self.history[-7:, 0, 2] -= noise[-7:]
        result = self.predict()
        self.assertAlmostEqual(result["stability"]["a"]["weight"], 0.5)
        self.assertEqual(result["stability"]["b"]["weight"], 1.0)
        np.testing.assert_allclose(
            result["weighted_delta"], np.array(result["delta"]) * 0.75, atol=1e-12
        )
        self.assertAlmostEqual(sum(result["weighted"]), sum(self.base))
        self.assertTrue(min(result["weighted"]) >= 0)

    def test_unstable_shift_from_identical_prior_weeks_reverts_to_regular(self):
        self.history[-7:, 0, 0] += 2
        self.history[-7:, 0, 12:14] -= 1
        self.history[-4:, 0, 1] += 1
        result = self.predict()
        self.assertNotEqual(result["shifted"], result["regular"])
        self.assertEqual(result["weighted"], result["regular"])

    def test_weekday_profile_scale_and_small_accounts(self):
        self.history[::7, :, 0] = 12
        self.history[-7:, 0] *= 2
        self.history[:, 1] *= 0.01
        self.history[-7:, 1, 12] *= 12
        result = self.predict()
        self.assertFalse(result["signals"])
        self.assertEqual(result["weighted"], result["regular"])
        self.assertEqual(result["regular"], result["shifted"])
        self.base = [0] * 24
        self.assertEqual(self.predict()["shifted"], self.base)

    def test_ev_updates_pair_totals_without_changing_the_band_or_hourly_split(self):
        import numpy as np

        self.assertNotIn("ev_bands", self.predict())
        # Move energy between pairs, staying inside the same four-hour block.
        self.history[-7:, :, :4] = [0, 1, 1, 2]
        result = shift.predict(self.base, self.history, self.accounts, ev_summer=False)
        self.assertFalse(result["signals"])
        ev = result["ev_bands"]
        np.testing.assert_allclose(ev["confirmed"], result["regular"])
        # Remove the unchanged workbench half before checking the historical profile.
        two = 2 * np.array(ev["two_hour"]) - self.base
        recent = 2 * np.array(ev["recent"]) - self.base
        np.testing.assert_allclose(recent[:4], [0, 4, 4, 8])
        np.testing.assert_allclose(two[:4], [12 / 7, 16 / 7, 48 / 9, 60 / 9])
        np.testing.assert_allclose(two[4:], 4)
        np.testing.assert_allclose(
            ev["half_step"], np.mean([ev["two_hour"], ev["confirmed"]], axis=0)
        )

    def test_ev_summer_preserves_each_account_and_handles_zero_bands_and_pairs(self):
        import numpy as np

        month = np.ones((3, 24))
        month[2] = 0
        weighted = month.copy()
        weighted[0, 2:4] = 0
        week = month.copy()
        week[0, 2] = 3
        week[0, 0] = 5
        week[1, 16:] = 0
        profiles = shift._ev_profiles(month, weighted, week, summer=True)
        for profile in profiles.values():
            self.assertTrue(np.all(profile >= 0))
            for hours in (range(2, 10), [0, 1, *range(10, 16)], range(16, 24)):
                np.testing.assert_allclose(
                    profile[:, hours].sum(1), month[:, hours].sum(1)
                )
            np.testing.assert_allclose(profile[1, 16:], 1)
        np.testing.assert_allclose(profiles["two_hour"][0, 2:4], [2.4, 0.8])
        np.testing.assert_allclose(profiles["two_hour"][0, :2], [2, 2])

    def test_ev_rejects_cross_season_before_loading_history(self):
        for through, day in [("2026-09-26", "2026-10-01"), ("2027-04-25", "2027-04-30")]:
            cutoff = date.fromisoformat(day) - shift.DAY
            batch = {
                "version": shift.hainan_priority.VERSION,
                "origin": {"day": day, "cutoff": f"{cutoff}T21:00:00+08:00"},
                "load_through": through,
            }
            with self.assertRaisesRegex(ValueError, "同一电价季节"):
                shift.compare(None, batch, "u", ev_bands=True)

    def test_calendar_matched_shift_does_not_use_newer_arrivals(self):
        end = date(2026, 12, 10)
        days = [end - i * shift.DAY for i in range(35)]
        meters = {d: {"a": [1] * 24} for d in days}
        totals = {d: [1] * 24 for d in days}
        batch = {
            "version": shift.hainan_priority.VERSION,
            "origin": {
                "day": "2026-12-15",
                "cutoff": "2026-12-14T21:00:00+08:00",
                "input_revision": 146,
            },
            "load_through": str(end),
            "curves": {"workbench": {"u": self.base}},
        }
        with patch.object(
            shift.hainan_hourly, "history_rows", return_value=(meters, totals)
        ) as read:
            result = shift.compare(None, batch, "u")
            read.assert_called_once_with(None, "u", 146, end, days[-1])
            self.assertEqual((result["lead_days"], result["gap_days"]), (1, 5))
            self.assertFalse(result["signals"])
            del meters[days[3]]
            with self.assertRaisesRegex(ValueError, "不完整"):
                shift.compare(None, batch, "u")
