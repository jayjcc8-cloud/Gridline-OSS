from datetime import date, datetime
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from src.markets import LOCAL
from tests.hainan_models import hainan_behavior as study
from src.modeling.load_patterns import DAY


class BehaviorTest(TestCase):
    day = date(2026, 12, 26)
    cutoff = datetime(2026, 12, 24, 12, tzinfo=LOCAL)

    def test_weekend_ratios_exclude_selected_pair_and_require_consistency(self):
        saturday = self.day - 7 * DAY
        curves, labels = {}, {}
        for i in range(6):
            d = saturday - i * 7 * DAY
            labels[d], labels[d + DAY] = "六", "日"
            curves[d], curves[d + DAY] = [2 if i > 1 else .25] * 24, [1] * 24
        self.assertEqual(study._scale(curves, labels, saturday + DAY), 2.)
        self.assertEqual(study._scale(curves, labels, saturday), .5)
        curves[saturday - 14 * DAY] = [.25] * 24
        self.assertEqual(study._scale(curves, labels, saturday), 1.)
        del curves[saturday - 7 * DAY]
        self.assertEqual(study._scale(curves, labels, saturday + DAY), 1.)

    def test_local_score_keeps_lag_and_rejects_late_vintages(self):
        d = self.day - 7 * DAY
        issued = {t: dict(issued_at=self.cutoff.isoformat(), available_at=self.cutoff.isoformat(),
                          blocks=[20] * 4) for t in (self.day, self.day - DAY)}
        window = SimpleNamespace(day=self.day, cutoff=self.cutoff, issued={"c": issued},
                                 observed={"c": {d: [21] * 4, d - DAY: [23] * 4}})
        scores = {d: {"temperature": 2}}
        self.assertEqual(study._local(window, "c", scores, True), {d: -.5})
        issued[self.day - DAY]["available_at"] = (self.cutoff + DAY).isoformat()
        with self.assertRaisesRegex(ValueError, "晚于"):
            study._local(window, "c", scores, True)

    def test_state_requires_three_consecutive_days_and_preserves_gaps(self):
        end = self.day - 6 * DAY
        h = {end - i * DAY: [0 if i < 3 else 10] * 24 for i in range(28)}
        offsets, flag = study._state(h, end)
        self.assertTrue(flag)
        self.assertEqual((offsets[end], offsets[end - 7 * DAY]), (0, 2))
        h[end] = [10] * 24
        self.assertFalse(study._state(h, end)[1])
        del h[end - DAY]
        self.assertEqual(study._state(h, end), ({}, False))

    def test_weekend_requires_closer_weather_and_excludes_protected_users(self):
        d, e, other = self.day - 7 * DAY, self.day - 14 * DAY, self.day - 6 * DAY
        modes = {"t": "temperature", "s": "state", "hold": "multi_city", "u": "base"}
        history = {u: {other - i * DAY: {"amounts": [1 if i else 2] * 24}
                       for i in range(28)} for u in modes}
        w = SimpleNamespace(day=self.day, end=other, dates=[d, e], cutoff=self.cutoff,
                            history=history, valid=history, quarantine=set(), calendar={other: "日"},
                            cities=dict.fromkeys(modes, "c"), issued={}, observed={}, ranking=lambda: {"lag": False})
        batch = dict(plan={"fields": [], "scores": {str(t): {"total": [1] * 5, "temperature": 1}
                                                      for t in (d, e)}}, ranked_users=list(modes),
                     missing={"missing": "未到件"}, curves={"workbench": dict.fromkeys(modes, [1] * 24)},
                     layered={"decisions": {u: {"mode": m, "shape": "pool"} for u, m in modes.items()}})
        gaps = {"c": {d: 2, e: 3, other: 1}}
        with (
            patch.object(study, "_weekend", return_value=({other: [0] * 5}, {"c"})),
            patch.object(study, "_reference_weather", return_value=(gaps, {})) as weather,
            patch.object(study.hainan_layered, "predict",
                         side_effect=lambda w, p, curves, b, **kwargs: (curves, {})) as predict,
        ):
            trials, groups = study.plan(w, {}, batch)
            weather.assert_called_once_with(w, {d, e, other}, {"c"}, set())
            self.assertEqual(groups["missing"], "missing")
            self.assertEqual(set(trials["weekend_state"]), {"t", "s"})
            self.assertEqual(trials["joint"]["t"], trials["weekend"]["t"])
            self.assertAlmostEqual(float(trials["weekend"]["t"][0]), 1.5)
            self.assertNotIn("hold", trials["joint"])
            self.assertFalse(any(c.kwargs["extrapolate_cold"] for c in predict.call_args_list))
            predict.reset_mock()
            primary, _ = study.plan(w, {}, batch, primary_only=True)
            weather.assert_called_with(w, {d, e, other}, {"c"}, {"c"})
            self.assertEqual(set(primary[study.METHOD]), {"t", "s"})
            self.assertTrue(all(c.kwargs["extrapolate_cold"] for c in predict.call_args_list))
            gaps["c"][other] = 2
            self.assertFalse(study.plan(w, {}, batch)[0]["weekend"])
            w.end = d
            with self.assertRaisesRegex(ValueError, "不可用"):
                study.plan(w, {}, batch)
