import json
from datetime import date
from importlib.util import find_spec
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch

from tests.hainan_models import hainan_ablation as study
from src.modeling.load_patterns import DAY


@skipUnless(find_spec("numpy"), "使用负荷实验环境运行")
class Ablation(TestCase):
    def test_score_keeps_matched_users_and_accounts_for_offsetting_errors(self):
        base = {"a": [2] * 24, "b": [0] * 24, "missing": [99] * 24}
        trials = {"off": {"a": [1] * 24, "missing": [0] * 24}}
        parts = [study.score(trials, base, {"a": [a] * 24, "b": [1] * 24}) for a in (1, 2)]
        rows = [dict(lead=1, ablation=p) for p in parts]
        ref, alt, *_ = study.summarize(rows + [dict(lead=2, ablation=parts[0]), {"lead": 7}])
        json.dumps(alt, allow_nan=False)
        self.assertEqual((alt["users"], alt["affected"], alt["days"]), (2, 1, 2))
        self.assertEqual((ref["user_wape"], ref["portfolio_wape"]), (60, 20))
        self.assertEqual((alt["user_wape"], alt["portfolio_wape"]), (60, 60))
        self.assertEqual((alt["improved"], alt["worsened"], alt["worsened_days"]), (0, 0, 2))
        self.assertEqual(alt["leave_one_out_min_mwh"], 24)
        with self.assertRaisesRegex(ValueError, "完整"):
            study.score({}, base, {"a": [1] * 23})

    def test_daily_removals_keep_shape_and_separate_the_temperature_deviation(self):
        import numpy as np

        w = SimpleNamespace(end=date(2026, 12, 1))
        base = {"u": [1.] * 24}
        v4 = {"u": [2., 1.] * 12}
        decisions = {"u": dict(mode="temperature", shape="pool", weekday=36., fitted=60.)}
        result = study.layer_trials(w, {}, base, v4, decisions)
        expected = {"daily": 24., "temperature": 30., "weekday": 33., "shape": 36.}
        for key, amount in expected.items():
            self.assertAlmostEqual(result[key]["u"].sum(), amount)
        np.testing.assert_allclose(result["shape"]["u"], 1.5)
        np.testing.assert_allclose(result["daily"]["u"], np.array(v4["u"]) * 2 / 3)
        self.assertEqual(v4["u"], [2., 1.] * 12)

    def test_overlapping_guards_and_site_g_do_not_get_removed_together(self):
        end = date(2026, 12, 1)
        curves = {u: [1.] * 24 for u in ("u", "special")}
        history = {u: {end - i * DAY: {"amounts": [float(i >= 5)] * 24} for i in range(42)}
                   for u in curves}
        w = SimpleNamespace(end=end, history=history, valid=history, cities=dict.fromkeys(curves, "c"))
        decisions = {"u": dict(mode="state", shape="state"), "special": dict(mode="site_g", shape="state")}
        profiles = {u: {"industry": "制造业"} for u in curves}

        def daily(window, dates, profile, city, energy, state, level):
            return (level if state or profile["industry"] else 10.), {}

        with patch.object(study.layered, "_daily", side_effect=daily):
            result = study.layer_trials(w, profiles, curves, curves, decisions)
        self.assertEqual(result["recent"], {})
        self.assertEqual(result["low_days"], {})
        self.assertAlmostEqual(result["state"]["u"].sum(), 24)
        self.assertAlmostEqual(result["both_guards"]["u"].sum(), 10)
        self.assertEqual(set(result["site_g"]), {"special"})

    def test_reference_removal_changes_ranking_on_the_same_eligible_days(self):
        end = date(2026, 12, 1)
        history = {"u": {end - i * DAY: {"amounts": [1 + i] * 24} for i in range(2)}}
        w = SimpleNamespace(end=end, history=history, valid=history)
        scores = {str(end - i * DAY): dict(age=0., profile=0., temperature=float(i),
                                           total=[float(i)] * 5, weather=[{}] * 5) for i in range(2)}
        base = {"u": [1.] * 24, "fallback": [2.] * 24}
        with patch.object(study.layered, "predict", side_effect=lambda w, p, c, b: (c, {})):
            result = dict(study.reference_trials(w, scores, ["u"], base, {}, None))
        self.assertEqual(set(result["rank_temperature"]), {"u"})
        self.assertAlmostEqual(float(result["rank_temperature"]["u"][0]), 1.5)
        self.assertAlmostEqual(float(result["rank_age"]["u"][0]), 4 / 3)
        scores[str(end + DAY)] = scores[str(end)]
        with self.assertRaisesRegex(ValueError, "超过结算截止"):
            dict(study.reference_trials(w, scores, ["u"], base, {}, None))
