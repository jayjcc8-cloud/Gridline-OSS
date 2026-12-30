from importlib.util import find_spec
from unittest import TestCase, skipUnless

from src.modeling import hainan_recovery as recovery


@skipUnless(find_spec("numpy"), "使用负荷实验环境运行")
class Recovery(TestCase):
    def setUp(self):
        import numpy as np

        self.on = np.ones(84, dtype=bool)

    def test_weekday_uses_settlement_gap_and_both_hourly_profiles(self):
        import numpy as np

        history = np.full((42, 24), 0.1)
        history[::7, 8:12] = 0.7
        history[6:21:7, 8:12] = 0.7
        baseline = [0.3] * 24
        for gap, count in [(1, 6), (8, 6), (6, 0), (7, 3), (14, 3)]:
            result = recovery.weekday_trial(history, 0.5, gap, baseline)
            self.assertEqual(result["running_weeks"], count)
            self.assertEqual(result["weeks"], 6)
            expected = np.full(24, 0.2)
            expected[8:12] += 0.3 * count / 6
            np.testing.assert_allclose(result["candidate"], expected)

    def test_weekday_preserves_zero_long_reduction_and_single_state(self):
        import numpy as np

        history = np.ones((42, 24))
        base = [0.3] * 24
        self.assertFalse(recovery.weekday_trial(history, 0.5, 6, base)["changed"])
        history[::7] = 0.1
        self.assertFalse(recovery.weekday_trial(history, 0.5, 6, [0] * 24)["changed"])
        history[-7:] = 0.1
        self.assertFalse(recovery.weekday_trial(history, 0.5, 6, base)["changed"])
        with self.assertRaises(ValueError):
            recovery.weekday_trial(history[1:], 0.5, 6, base)

    def test_rest_can_become_a_prolonged_reduction_without_relabeling_the_past(self):
        self.on[::7] = False
        self.on[-7:] = False
        self.assertEqual(recovery.episode(self.on, 77), ("rest", 1))
        self.assertEqual(recovery.episode(self.on, 80), ("short", 4))
        self.assertEqual(recovery.episode(self.on, 83), ("long", 7))
        self.on[:] = False
        self.assertEqual(recovery.episode(self.on, 83), ("long", 84))

    def test_restart_during_gap_does_not_imply_operation_on_delivery(self):
        self.on[6::7] = False
        self.on[-7:] = False
        p = recovery.probabilities(self.on, 7)
        self.assertEqual(p["matched_spells"], 0)
        # Ten of eleven complete weeks had activity, all ended on a rest day.
        self.assertAlmostEqual(p["by_delivery"], 10 / 11)
        self.assertEqual(p["on_delivery"], 0)

    def test_only_completed_followup_windows_count_and_each_spell_counts_once(self):
        self.on[:2] = False  # left censored
        self.on[14:18] = False
        self.on[30:33] = False
        self.on[78:80] = False  # unresolved delivery outcome
        self.on[-2:] = False
        result = recovery.probabilities(self.on, 6)
        self.assertEqual(result["matched_spells"], 2)
        self.assertEqual(result["age_days"], 2)
        self.assertLessEqual(result["on_delivery"], result["by_delivery"])

    def test_blend_uses_delivery_status_even_if_a_restart_is_certain(self):
        import numpy as np

        self.on[6::7] = False
        history = np.repeat(np.where(self.on, 1.0, 0.1)[:, None], 24, axis=1)
        result = recovery.trial(history, 0.5, 7, [0.6] * 24, 42)
        self.assertEqual(result["state"], "rest")
        self.assertEqual(result["by_delivery"], 1)
        self.assertEqual(result["on_delivery"], 0)
        np.testing.assert_allclose(result["candidate"], 0.35)

    def test_last_three_run_hours_are_still_low_and_long_spells_are_untouched(self):
        import numpy as np

        history = np.ones((84, 24))
        history[-1, 3:] = 0.1
        base = [0.6] * 24
        result = recovery.trial(history, 0.5, 6, base, 42)
        self.assertEqual(result["state"], "short")
        self.assertTrue(result["changed"])
        self.assertFalse(recovery.trial(history, 0.5, 6, [0] * 24, 42)["changed"])
        history[-7:] = 0.1
        result = recovery.trial(history, 0.5, 6, base, 42)
        self.assertEqual(result["state"], "long")
        self.assertEqual(result["candidate"], base)
        history[-1, :4] = 0.5
        self.assertEqual(recovery.trial(history, 0.5, 6, base, 42)["state"], "running")
