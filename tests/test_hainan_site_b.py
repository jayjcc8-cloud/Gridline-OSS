from datetime import date, datetime
from importlib.util import find_spec
from unittest import TestCase, skipUnless
from unittest.mock import patch

from src.markets import LOCAL
from tests.hainan_models import hainan_site_b as study
from src.modeling.load_patterns import DAY


@skipUnless(find_spec("numpy"), "使用负荷实验环境运行")
class SiteB(TestCase):
    def setUp(self):
        import numpy as np

        self.np = np
        self.day = date(2026, 12, 19)
        self.cutoff = datetime(2026, 12, 18, 12, tzinfo=LOCAL)
        self.end = self.day - 5 * DAY
        self.t = np.repeat(np.arange(20., 26.), 7)[:, None] * np.ones(24)
        self.h = np.stack([self.t - 18, np.full_like(self.t, 3.)], axis=1)

    def test_cooling_is_nonnegative_bounded_and_weekday_specific(self):
        self.h[4::7, 1] = 5.
        cold, extra, _ = study.separate(self.h, self.t, self.t[0] - 20, 5)
        self.np.testing.assert_allclose(extra, 0)
        self.np.testing.assert_allclose(cold[1], 5)
        base, delta, _ = study.separate(self.h, self.t, self.t[-1] + 10, 5)
        self.np.testing.assert_allclose(base, cold)
        self.np.testing.assert_allclose(delta[1], 0)
        self.assertTrue((delta[0] > 0).all())
        self.np.testing.assert_allclose(delta, study.separate(self.h, self.t, self.t[-1], 5)[1])
        self.h[-1, 0, 7] = self.np.nan
        with self.assertRaises(ValueError):
            study.separate(self.h, self.t, self.t[-1], 5)

    def test_only_cold_and_warmer_reference_can_transfer_weight(self):
        low = self.t[0] - 1
        self.assertEqual(study.cold_weight(self.t, low, low), (True, 0))
        self.assertEqual(study.cold_weight(self.t, low, self.t[-1]), (True, 0.5))
        self.assertEqual(study.cold_weight(self.t, self.t[-1], self.t[-1] + 10), (False, 0))

    def test_reconstruction_must_match_original_load(self):
        days = [self.end, self.end - 7 * DAY]
        scores = {str(d): {"total": [0] * 5} for d in days}
        values = {d: [i * 2] * 24 for i, d in enumerate(days)}
        with self.assertRaisesRegex(ValueError, "复现"):
            study.reference_temperature(scores, values, [5] * 24, values)
        temp = study.reference_temperature(scores, values, [1] * 24, values)
        self.np.testing.assert_allclose(temp, 1)

    def test_predict_as_of_before_scoring(self):
        user = study.SITE_B
        dates = [self.end - i * DAY for i in reversed(range(study.DAYS))]
        meters = {d: dict(zip("ab", x)) for d, x in zip(dates, self.h)}
        totals = {d: x.sum(0) for d, x in zip(dates, self.h)}
        observed = dict(zip(dates, self.t))
        original = totals[self.end]
        batch = dict(origin=dict(day=str(self.day), cutoff=self.cutoff.isoformat(), input_revision=150),
                     load_through=str(self.end),
                     evidence={user: dict(city="haikou", forecast={"blocks": [18.] * 4})},
                     plan=dict(scores={str(d): {"total": [0] * 5} for d in dates[-2:]}),
                     curves={study.forward.V4: {user: original}, "workbench": {user: original}},
                     layered=dict(decisions={user: dict(mode="temperature", fitted=120.)}))
        with (patch.object(study.hourly, "history_rows", return_value=(meters, totals)) as history,
              patch.object(study.hourly, "temperatures", side_effect=[observed, {self.day: self.t[0]-2}]) as temps,
              patch.object(study, "received_labels") as labels):
            p = study.predict(None, batch)
            history.assert_called_once_with(None, user, 150, self.end, dates[0])
            self.assertTrue(all(call.args[1] == self.cutoff for call in temps.call_args_list))
            labels.assert_not_called()
            self.np.testing.assert_allclose(p["curves"]["v4"].sum(0), original)
            self.assertAlmostEqual(p["curves"]["dynamic"].sum(), (120. + original.sum()) / 2)
            batch["plan"]["scores"][str(self.end + DAY)] = {}
            with self.assertRaisesRegex(ValueError, "超过"):
                study.predict(None, batch)

    def test_portfolio_nets_by_hour_before_absolute_value(self):
        user = study.SITE_B
        ones = self.np.ones(24)
        batch = {"curves": {study.forward.V4: {user: ones * 3, "other": ones}}, "source": {"meter_scope": "test"}}
        actual = {user: ones * 2, "other": ones * 2}
        curves = {"v4": self.np.array([ones, ones * 2]), "split": self.np.array([ones, ones])}
        plan = dict(day=self.day, accounts=["a", "b"], cutoff=self.cutoff, curves=curves)
        readings = {self.day: {"a": ones, "b": ones}}, {self.day: actual[user]}
        with (patch.object(study.hourly, "history_rows", return_value=readings),
              patch.object(study, "received_labels", return_value=({"revision": 163}, actual, {}))):
            row = study.score(None, batch, plan, self.cutoff + 3 * DAY)
        result = study.summary([row])
        self.assertEqual(result["v4"]["portfolio"], 0)
        self.assertEqual(result["split"]["user"], 0)
        self.assertEqual(result["split"]["portfolio"], 25)
