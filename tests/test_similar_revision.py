from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest import TestCase
from unittest.mock import Mock, patch

from src.modeling import pattern_inputs
from src.modeling import similar_revision as revision


def trial(values, scale="1"):
    users = {u: {"delta_mwh": [str(v)]*6} for u, v in values.items()}
    grade = {"start": 6, "scale": scale, "basis": "supported" if scale == "1" else "insufficient_days"}
    return {"blocks": [{"start": 6, "users": users}], "graded": {"status": "trial", "blocks": [grade]}}


class RevisionRisk(TestCase):
    def setUp(self):
        self.day = date(2026, 12, 15)
        self.cutoff = datetime.fromisoformat("2026-12-14T21:00+08:00")
        self.latest = {"model": "test", "source_version": "B", "issued_at": "2026-12-14T16:00+08:00",
                       "available_at": "2026-12-14T20:00+08:00", "blocks": [24]*4}
        self.prior = {**self.latest, "source_version": "A", "available_at": "2026-12-14T17:00+08:00",
                      "blocks": [23]*4}
        self.lag = self.day-timedelta(days=1)
        self.issued = {"C": {self.day: self.latest, self.lag: {"blocks": [21]*4}}, "D": {}}
        self.values = dict.fromkeys("ABCDE", 1)
        self.current = trial(self.values, ".25")
        self.estimate = Mock(return_value=trial(self.values, "0"))

    def test_prior_gate_and_vintage_are_respected(self):
        with patch.object(pattern_inputs, "_temperatures", return_value=({}, {"C": {self.day: self.prior}})) as read:
            r = revision.evaluate("hainan", self.day, self.cutoff, self.issued, self.current, self.estimate)
        self.assertEqual(read.call_args.args[2], datetime.fromisoformat(self.latest["available_at"])-timedelta(microseconds=1))
        self.assertTrue(read.call_args.kwargs["complete_batch"])
        self.assertEqual(read.call_args.kwargs["day_cutoffs"], {self.day: read.call_args.args[2]})
        weather, = self.estimate.call_args.args
        self.assertEqual(weather["C"][self.lag], self.issued["C"][self.lag])
        self.assertEqual(weather["C"][self.day]["blocks"], [23]*4)
        self.assertEqual(self.issued["C"][self.day]["blocks"], [24]*4)
        b = r["blocks"][0]
        self.assertTrue(b["flagged"])
        self.assertEqual((b["state"], b["added"], b["previous"]["up"]), ("new_collective", 5, 0))
        self.assertEqual(Decimal(b["current"]["net"]), Decimal("7.5"))
        self.assertEqual(r["action"], "manual_review")

    def test_missing_unchanged_or_mixed_batch_does_not_prove_stability(self):
        for prior, status in [({}, "unavailable"), ({"C": {self.day: {**self.prior, "blocks": [24]*4}}}, "unchanged")]:
            with patch.object(pattern_inputs, "_temperatures", return_value=({}, prior)):
                r = revision.evaluate("hainan", self.day, self.cutoff, self.issued, self.current, self.estimate)
                self.assertEqual((r["blocks"], r["status"]), ([], status))
        self.issued["D"][self.day] = self.prior
        r = revision.evaluate("hainan", self.day, self.cutoff, self.issued, self.current, self.estimate)
        self.assertEqual(r["status"], "unavailable")
        self.estimate.assert_not_called()

    def test_no_arrival_at_or_after_current(self):
        with (patch.object(pattern_inputs, "_temperatures", return_value=({}, {"C": {self.day: self.latest}})),
              self.assertRaisesRegex(ValueError, "对照预报时间")):
            revision.evaluate("guangdong", self.day, self.cutoff, self.issued, self.current, self.estimate)
        self.estimate.assert_not_called()

    def test_collective_changes_use_energy_and_sign(self):
        old = trial(self.values)
        self.assertFalse(revision.compare(self.current, old)[0]["flagged"])
        flipped = revision.compare(trial(dict.fromkeys(self.values, -1)), old)[0]
        self.assertEqual((flipped["state"], flipped["flipped"]), ("reversed", 5))
        b = revision.compare(trial(dict(self.values, F=5)), old)[0]
        self.assertEqual((b["state"], b["added"]), ("turnover", 1))
        self.assertTrue(b["flagged"])
        self.assertEqual(revision.compare(trial(dict(self.values, F=4)), old)[0]["state"], "continued")
        b = revision.compare(trial({"F": 500}), old)[0]
        self.assertEqual((b["state"], b["removed"], b["flagged"]), ("withdrawn", 5, False))
        old["blocks"][0]["start"] = 0
        with self.assertRaisesRegex(ValueError, "时段不一致"):
            revision.compare(self.current, old)

    def test_direction_agreement_cannot_hide_magnitude_changes(self):
        prior = trial(dict(self.values, F=5))
        row = revision.compare(trial(dict(self.values, A=10)), prior)[0]
        self.assertEqual(row["state"], "continued")
        self.assertEqual(row["removed"], 1)
        self.assertEqual(Decimal(row["previous_gross_mwh"]), 60)
        self.assertEqual(Decimal(row["continued_mwh"]), 84)
        self.assertEqual(Decimal(row["retained_mwh"]), 30)

    def test_complete_batch_cannot_mix_partial_cities(self):
        path = Mock()
        cells = {(city, h): (Decimal(20),) for city in ("C", "D") for h in range(24)}
        newer = {**cells, ("D", 2): (None,), ("C", 0): (Decimal(26),)}
        batches = [(self.day, {"source_version": key}, values) for key, values in [("B", newer), ("A", cells)]]
        with patch.object(pattern_inputs.weather_archive, "weather_batches", return_value=batches):
            args = path, {self.day}, self.cutoff, {"C", "D"}
            _, usual = pattern_inputs._temperatures(*args, forecast=True)
            _, full = pattern_inputs._temperatures(*args, forecast=True, complete_batch=True)
        self.assertEqual(usual["C"][self.day]["source_version"], "B")
        self.assertEqual(usual["D"][self.day]["source_version"], "A")
        self.assertEqual({v[self.day]["source_version"] for v in full.values()}, {"A"})

    def test_forecast_periods_can_cancel_without_changing_the_shared_date(self):
        dates = [self.lag-timedelta(days=i) for i in (7, 14)]
        current = {"reference_dates": dates[:1], "predictions": {"a": ["2"]*24}, "sample_fallbacks": {}}
        audit = {"weights": {"C": 1}, "weather_used": True, "lag": True}
        self.prior["blocks"] = [23, 24, 25, 24]

        def rank(pool, mixed):
            self.assertEqual(mixed["C"][self.lag]["blocks"], [21]*4)
            self.assertEqual(mixed["D"], {})
            first = sum(mixed["C"][self.day]["blocks"]) == 96
            return {**audit, "choices": {"similar": pool[:1] if first else pool[1:]}}

        forecast = Mock()
        args = ("hainan", self.day, self.cutoff, self.issued, audit, current, dates, {"a": 1}, rank, forecast)
        with patch.object(pattern_inputs, "_temperatures", return_value=({}, {"C": {self.day: self.prior}})):
            baseline, _ = revision.selection(*args)
            result, prior = revision.selection(*args, explain_blocks=True)
        self.assertEqual(result.pop("sequence")["status"], "insufficient")
        switches = result.pop("block_switches")
        self.assertEqual(result, baseline)
        self.assertIsNone(prior)
        self.assertFalse(result["changed"])
        self.assertEqual([s["start"] for s in switches if s["changes_before"]], [0, 12])
        self.assertEqual([s["start"] for s in switches if s["changes_after"]], [0, 12])
        self.assertEqual(self.latest["blocks"], [24]*4)
        self.assertEqual(self.prior["blocks"], [23, 24, 25, 24])
        forecast.assert_not_called()

    def test_selection_measures_current_minus_previous_and_exposes_lost_coverage(self):
        prior = self.lag-timedelta(days=7)
        latest = self.lag-timedelta(days=14)
        dates = [prior, latest]
        current = {"reference_dates": [latest], "predictions": {"a": ["2"]*24}, "sample_fallbacks": {}}
        before = {"predictions": {"a": ["1"]*24, "b": ["2"]*24}, "sample_fallbacks": {}}
        audit = {"weights": {"C": 1}, "weather_used": True, "lag": True}
        rerank = Mock(return_value={**audit, "choices": {"similar": [prior]}})
        forecast = Mock(return_value=before)
        args = ("hainan", self.day, self.cutoff, self.issued, audit, current, dates, {"a": 1, "b": 1}, rerank, forecast)
        with patch.object(pattern_inputs, "_temperatures", return_value=({}, {"C": {self.day: self.prior}})):
            result, prior_choice = revision.selection(*args)
        self.assertIs(prior_choice, before)
        self.assertEqual((result["hours_up"], result["hours_down"]), (24, 0))
        self.assertEqual(result["status"], "review")
        self.assertTrue(result["changed"])
        self.assertEqual(result["impact"]["lost"], ["b"])
        self.assertEqual(Decimal(result["impact"]["change_mwh"]), 24)
        forecast.assert_called_once_with([prior], dates)
        self.assertEqual(rerank.call_args.args[1]["C"][self.lag], self.issued["C"][self.lag])
        rerank.reset_mock()
        for older in ({}, {"C": {self.day: {**self.prior, "model": "other"}}}):
            with patch.object(pattern_inputs, "_temperatures", return_value=({}, older)):
                self.assertEqual(revision.selection(*args)[0]["status"], "unavailable")
        rerank.assert_not_called()

    def sequence(self, oldest, middle, *, mode="test", first_issue="2026-12-14T04:00+08:00", fail_lag=False):
        a, b = self.day-timedelta(days=7), self.day-timedelta(days=14)
        audit = {"weights": {"C": 1}, "weather_used": True, "lag": True}
        first = {**self.latest, "model": mode, "issued_at": first_issue, "available_at": "2026-12-14T11:00+08:00",
                 "source_version": "first", "blocks": [oldest]*4}
        prior = {**self.prior, "issued_at": "2026-12-14T10:00+08:00", "blocks": [middle]*4}

        def choose(pool, weather):
            self.assertEqual(weather["C"][self.lag], self.issued["C"][self.lag])
            row = weather["C"][self.day]
            temp = row["blocks"][0]
            picks = {21: [b, a], 22: [b], 23: [a], 24: [a, b]}[temp]
            return {**audit, "choices": {"similar": picks}, "lag": not (fail_lag and row["source_version"] == "first")}

        def predict(picks, pool):
            curves = {"a": ["2"]*24}
            if len(picks) == 1:
                curves["b"] = ["1"]*24
            return {"reference_dates": picks, "predictions": curves, "sample_fallbacks": {}}

        base = predict([a, b], [a, b])
        responses = [({}, {"C": {self.day: x}}) for x in [prior, first]]
        with patch.object(pattern_inputs, "_temperatures", side_effect=responses) as fetch:
            update, _ = revision.selection("hainan", self.day, self.cutoff, self.issued, audit, base, [a, b],
                                           {"a": 1, "b": 1}, choose, predict, explain_blocks=True)
        bound = datetime.fromisoformat(prior["available_at"])-timedelta(microseconds=1)
        self.assertEqual(fetch.call_args_list[1].kwargs["day_cutoffs"], {self.day: bound})
        return update

    def test_three_forecasts_capture_round_trip_and_opposite_coverage(self):
        update = self.sequence(21, 23)
        seq = update["sequence"]
        self.assertEqual((seq["pattern"], seq["temperature_changes"]), ("returned", 2))
        self.assertEqual([r["source"]["source_version"] for r in seq["batches"]], ["first", "A", "B"])
        self.assertEqual(seq["earlier_impact"]["gained"], ["b"])
        self.assertEqual(update["impact"]["lost"], ["b"])
        self.assertNotIn("predictions", str(seq))

    def test_sequence_distinguishes_order_from_new_dates_and_identical_temperatures(self):
        for a, b, pattern, changed in [(21, 24, "same", 1), (23, 24, "retained", 1),
                                        (23, 23, "new_switch", 1), (22, 23, "three_choices", 2)]:
            with self.subTest(oldest=a, middle=b):
                update = self.sequence(a, b)
                self.assertEqual((update["sequence"]["pattern"], update["sequence"]["temperature_changes"]),
                                 (pattern, changed))
                if b == 24:
                    self.assertEqual(update["status"], "unchanged")
                    self.assertNotIn("impact", update)

    def test_date_order_is_retained_in_the_trace_but_is_not_a_switch(self):
        update = self.sequence(24, 21)
        a, b, c = [row["reference_dates"] for row in update["sequence"]["batches"]]
        self.assertEqual(b, a[::-1])
        self.assertEqual(b, update["previous_dates"])
        self.assertEqual(a, c)
        self.assertFalse(update["changed"])
        self.assertEqual(update["sequence"]["pattern"], "same")

    def test_sequence_rejects_repeated_issue_model_change_and_lag_drift(self):
        for options in [{"mode": "other"}, {"first_issue": "2026-12-14T10:00+08:00"}]:
            update = self.sequence(21, 23, **options)
            self.assertEqual(update["sequence"]["status"], "insufficient")
            self.assertTrue(update["changed"])
        with self.assertRaisesRegex(ValueError, "前日温度"):
            self.sequence(21, 23, fail_lag=True)
