from datetime import date, datetime
from importlib.util import find_spec
from unittest import TestCase, skipUnless
from unittest.mock import patch

from src.markets import LOCAL
from tests.hainan_models import hainan_shape_bias as study


@skipUnless(find_spec("numpy"), "使用负荷实验环境运行")
class ShapeBias(TestCase):
    def setUp(self):
        import numpy as np

        self.np = np
        self.pred = np.arange(1., 25.)
        self.actual = self.pred.copy()
        self.actual[6:10] += 6
        self.actual[10:15] -= 4.8
        self.history = [(self.pred, self.actual * scale) for scale in [0.5, 1., 2.]]

    def test_capped_transfer_preserves_total_and_within_band_shape(self):
        x = study.adjust(list(map(str, self.pred)), self.history)
        self.assertAlmostEqual(x.sum(), self.pred.sum())
        self.assertAlmostEqual((x - self.pred)[6:10].sum(), self.pred.sum() * 0.02)
        for a, b in study.SEGMENTS:
            ratios = x[a:b] / self.pred[a:b]
            self.np.testing.assert_allclose(ratios, ratios[0])
        self.assertIsNone(study.adjust(self.actual, self.history, strategy="bounded"))

    def test_missing_or_zero_day_interrupts_confirmation_and_reversals_cancel(self):
        for gap in [None, [0] * 24, [1] * 23, [float("nan")] * 24, [-1.] + [1.] * 23]:
            interrupted = self.history[:2] + [(self.pred, gap)] + self.history
            self.assertIsNone(study.adjust(self.pred, interrupted))
        self.assertIsNone(study.adjust(self.pred, self.history[:2] + [(self.actual, self.pred)]))
        self.assertIsNone(study.adjust([0] * 24, self.history))

    def test_morning_requires_noon_excess(self):
        actual = self.pred.copy()
        actual[6:10] += 3
        actual[18:] -= 2
        history = [(self.pred, actual)] * 4
        self.assertIsNotNone(study.adjust(self.pred, history))
        self.assertIsNone(study.adjust(self.pred, history, strategy="morning"))

    def test_replay_observes_cutoff_then_scores_and_preserves_missing(self):
        target = date(2026, 12, 19)
        cutoff = datetime(2026, 12, 16, 21, tzinfo=LOCAL)
        now = datetime(2026, 12, 23, 12, tzinfo=LOCAL)
        through = date(2026, 12, 12)
        user = study.SITE_A
        calls = []

        def forecast(conn, day, lead):
            if day < through - 2 * study.DAY:
                raise study.forward.NoReceipt("无可用历史")
            self.assertEqual(lead, 3 if day == target else 1)
            time = cutoff if day == target else cutoff - (target - day)
            return (dict(cutoff=time.isoformat(), input_revision=148), str(through),
                    {user: self.pred, "absent": self.pred}, "hainan_user_rollup")

        def labels(conn, market, day, at, scope, users):
            calls.append((day, at))
            return {"revision": 148}, {user: self.actual}, {"absent": "未到件"}

        with patch.object(study, "_forecast", forecast), patch.object(study, "received_labels", labels):
            row, = study.replay(None, target, target, now, [3])
            self.assertEqual(calls, [(through - i * study.DAY, cutoff) for i in range(3)] + [(target, now)])
            scores = {v["method"]: v for v in study.scores(row)}
            self.assertEqual(scores["persistent"]["changed"], {user})
            self.assertEqual(scores["morning"]["energy"], self.actual.sum())
            self.assertLess(scores["persistent"]["gross"], scores["v4"]["gross"])

    def test_controls_isolate_ev_and_leave_frozen_baseline_untouched(self):
        ev = study.SITE_A
        base = {ev: self.pred.copy(), "other": self.pred.copy()}
        pairs = [(base, {ev: actual, "other": actual}) for _, actual in self.history]
        versions = study.candidates(base, pairs)
        for user in base:
            self.np.testing.assert_array_equal(base[user], self.pred)
            for key, changed in (("ev_only", user == ev), ("others", user != ev)):
                expected = versions["persistent"][user] if changed else base[user]
                self.np.testing.assert_array_equal(versions[key][user], expected)
            self.assertAlmostEqual(versions["persistent"][user].sum(), base[user].sum())
