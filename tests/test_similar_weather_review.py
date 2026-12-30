from datetime import date, datetime, timedelta
from unittest import TestCase
from unittest.mock import patch

from src.modeling import similar_weather_review as review


class WeatherReviewTests(TestCase):
    def setUp(self):
        self.day = date(2026, 12, 16)
        self.cutoff = datetime.fromisoformat("2026-12-15T09:20:00+08:00")
        self.now = self.cutoff+timedelta(days=2)
        self.days = [date(2026, 12, 2), date(2026, 12, 3)]
        self.a, self.b = map(str, self.days)
        self.history = {"A": dict(zip(self.days, ([20]*4, [23]*4), strict=True))}
        self.actual = {"A": {self.day: {"available_at": self.now.isoformat(), "blocks": [23]*4}}}
        self.update = {"previous_dates": [self.b], "previous_source": {"model": "old"},
                       "current_source": {"model": "new"}}
        self.previous = {"A": {self.day: {"blocks": [22]*4}}}
        self.pack = {
            "market": "hainan", "origin": {"day": str(self.day), "cutoff": self.cutoff.isoformat()},
            "forecasts": {"A": [{"date": str(self.day), "blocks": [20]*4}]},
            "results": {"similar": {"reference_dates": [self.a]}}, "forecast_update": self.update,
            "audit": {"weights": {"A": 1.}, "weather_used": True, "candidates": [
                {"day": self.a, "age": 14, "age_penalty": .25, "today": 0., "previous": 1., "score": .5},
                {"day": self.b, "age": 13, "age_penalty": 0., "today": 3., "previous": 2., "score": 2.75},
                {"day": "2026-12-01", "reason": "负荷覆盖不足"}]}}

    def test_observation_is_only_for_finished_days_and_complete_cities(self):
        with patch.object(review.pattern_inputs, "_temperatures", return_value=({}, {})) as read:
            self.assertEqual(review.evaluate(self.pack, self.cutoff+timedelta(days=1)), {"status": "pending"})
            read.assert_not_called()
            result = review.evaluate(self.pack, self.now)
            self.assertEqual(result["status"], "awaiting_observation")
            self.assertNotIn("current", result)
            read.assert_called_once()
            self.assertTrue(read.call_args.kwargs["complete_batch"])
            self.assertEqual(read.call_args.kwargs["day_cutoffs"], {self.day: self.now})
            self.actual["A"][self.day]["available_at"] = (self.now+timedelta(seconds=1)).isoformat()
            read.return_value = ({}, self.actual)
            with self.assertRaisesRegex(ValueError, "晚于"):
                review.evaluate(self.pack, self.now)

    def test_forecast_and_observation_clocks_stay_separate(self):
        with (patch.object(review.pattern_inputs, "_temperatures",
                           side_effect=[({}, self.actual), ({}, self.history)]) as read,
              patch.object(review.similar_revision, "_previous", return_value=(self.update, self.previous))):
            result = review.evaluate(self.pack, self.now)
            self.assertEqual(read.call_args.kwargs["day_cutoffs"], dict.fromkeys(self.days, self.cutoff))
        self.assertEqual(result["observed_dates"], [self.b])
        self.assertEqual(result["current"]["mae_c"], 3)
        self.assertEqual(result["current"]["observed_score_gap"], 2.25)
        self.assertFalse(result["current"]["matches"])
        switches = result["current"]["block_switches"]
        self.assertEqual([s["start"] for s in switches], [0, 6, 12, 18])
        self.assertFalse(any(s["changes_before"] or s["changes_after"] for s in switches))
        self.assertTrue(all(s["alone_dates"] == [self.a] and s["without_dates"] == [self.b] for s in switches))
        self.assertEqual(result["previous"]["mae_c"], 1)
        self.assertTrue(result["previous"]["matches"])
        self.assertEqual(self.pack["results"]["similar"]["reference_dates"], [self.a])

    def test_only_one_block_can_explain_switch_and_order_alone_does_not_count(self):
        weights = {"A": 1.}
        rows = [{"day": str(d), "age": 14-i, "previous": None, "age_penalty": 0.}
                for i, d in enumerate(self.days)]
        target, actual = {"A": [20]*4}, {"A": [20, 20, 23, 20]}
        history = {"A": dict(zip(self.days, (target["A"], actual["A"]), strict=True))}

        def select(blocks):
            return review.similar_decision.selected(review._rank(rows, weights, history, blocks))

        switches = review.similar_revision.block_switches(target, actual, select, [self.a], [self.b])
        for key in ("changes_before", "changes_after"):
            self.assertEqual([s["start"] for s in switches if s[key]], [12])
        actual["A"][2] = 21
        switches = review.similar_revision.block_switches(target, actual, select, [self.a, self.b], [self.b, self.a])
        self.assertEqual(switches[2]["alone_dates"], [self.b, self.a])
        self.assertFalse(any(s["changes_before"] or s["changes_after"] for s in switches))

    def test_unreproducible_rank_or_prior_cannot_be_attributed(self):
        with (patch.object(review.pattern_inputs, "_temperatures",
                           side_effect=[({}, self.actual), ({}, self.history)]*2),
              patch.object(review.similar_revision, "_previous", return_value=({}, None))):
            with self.assertRaisesRegex(ValueError, "上批"):
                review.evaluate(self.pack, self.now)
            self.history["A"][self.days[0]] = [18]*4
            with self.assertRaisesRegex(ValueError, "原气象排序"):
                review.evaluate(self.pack, self.now)

    def test_absolute_temperature_error_precedes_city_netting(self):
        result = review._errors({"A": .5, "B": .5}, {"A": [24]*4, "B": [24]*4}, {"A": [25]*4, "B": [23]*4})
        self.assertEqual(result["mae_c"], 1.)
        self.assertEqual(result["index_distance"], 1.5)
        self.assertEqual(result["blocks"][0]["bias_c"], 0.)
