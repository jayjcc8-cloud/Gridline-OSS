import json
from contextlib import nullcontext
from datetime import date, datetime
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

from src.modeling import diagnostics
from src.modeling import similar_base as sd
from src.modeling import similar_synthetic as model
from src.modeling.load_patterns import DAY


class SyntheticDays(TestCase):
    def setUp(self):
        self.end = date(2026, 11, 30)
        self.day = self.end+5*DAY
        self.calendar = {d: ("一", "工", "工", "工", "工", "六", "日")[d.weekday()]
                         for d in (self.end-i*DAY for i in range(-5, 39))}
        self.history = {}
        for u in range(20):
            rows = self.history[str(u)] = {}
            for d in self.calendar:
                level = 20 if d >= self.end-7*DAY else 10
                curve = [Decimal(level)]*24
                if d.weekday() == 5:
                    curve = [Decimal(level)/2]*12+[Decimal(level)]*12
                rows[d] = {"amounts": curve, "record_status": "VALID"}
        self.quarantine = set()
        self.masses = dict.fromkeys(self.history, 1.)

    def run_trial(self, target="六"):
        return model.evaluate(self.day, self.end, target, self.calendar, self.history,
                              {u: set(rows) for u, rows in self.history.items()}, self.masses, self.quarantine, [], [date(2026, 11, 7)])

    def test_takes_level_from_recent_days_and_pattern_from_other_weeks(self):
        r = self.run_trial()
        self.assertEqual(r["status"], "trial")
        self.assertEqual(list(map(Decimal, r["trial_hours"])), [200]*12+[400]*12)
        self.assertEqual([w["day"].day for w in r["weeks"]], [7, 14, 21])
        self.assertEqual(len(r["stress"]), 7)
        for d in (self.end-2*DAY, self.day, self.end-30*DAY):
            self.history["0"][d]["amounts"] = [Decimal(99999)]*24
        self.assertEqual(self.run_trial(), r)

    def test_direction_is_only_a_warning_on_the_identical_roster(self):
        r = self.run_trial()
        self.assertEqual(r["vs_original"]["hours_up"], 24)
        self.assertTrue(any("同向偏移" in msg for msg in r["warnings"]))
        self.assertEqual(r["action"], "manual_review")
        self.quarantine.add(date(2026, 11, 7))
        self.assertEqual(self.run_trial()["reason"], "weeks")

    def test_one_extreme_week_cannot_set_the_level(self):
        for rows in self.history.values():
            rows[date(2026, 11, 14)]["amounts"] = [Decimal(1000)]*24
        r = self.run_trial()
        self.assertEqual(list(map(Decimal, r["trial_hours"])), [200]*12+[400]*12)
        self.assertTrue(any("删除" in msg for msg in r["warnings"]))

    def test_common_membership_and_energy_both_required(self):
        self.history["0"][self.end-3*DAY]["sample_changes"] = [1]
        self.assertEqual(self.run_trial()["excluded_users"], ["0"])
        self.masses["0"] = 10.
        self.assertNotIn(self.end-3*DAY, self.run_trial()["anchors"])
        self.masses["0"] = 1.
        self.history["1"][self.end-4*DAY]["source_record_status"] = "PARTIAL"
        self.assertEqual(self.run_trial()["reason"], "coverage")

        for i in range(20, 40):
            self.history[str(i)] = self.history["2"]
            self.masses[str(i)] = 1.
        self.assertEqual(self.run_trial()["covered"], 38)
        self.masses.update({"0": 2., "1": 2.})
        self.assertEqual(self.run_trial()["reason"], "coverage")

    def test_no_older_week_replacement_or_edited_day(self):
        self.quarantine.add(date(2026, 11, 14))
        self.assertEqual(self.run_trial()["reason"], "weeks")
        self.quarantine.clear()
        for d in (3, 4, 5):
            for rows in self.history.values():
                rows[self.end-d*DAY]["sample_changes"] = [1]
        r = self.run_trial()
        self.assertEqual(r["reason"], "anchors")
        self.assertNotIn("trial_hours", r)

    def test_no_holiday_or_stale_or_nonpositive_ratio(self):
        self.assertEqual(self.run_trial("法1")["reason"], "day_type")
        for rows in self.history.values():
            rows[self.end-3*DAY]["amounts"][1] = Decimal(0)
        self.assertEqual(self.run_trial()["reason"], "nonpositive")
        self.day = self.end+8*DAY
        self.assertEqual(self.run_trial()["reason"], "stale")

    def test_large_user_warning_does_not_change_anchor_days(self):
        before = self.run_trial()
        self.history["0"][self.end-3*DAY]["amounts"] = [Decimal(0)]*24
        r = self.run_trial()
        self.assertEqual(r["anchors"], before["anchors"])
        self.assertTrue(any("0" in c["scale_shift_users"] for c in r["anchor_checks"]))
        self.assertEqual(r["trial_hours"], before["trial_hours"])

    def request(self, trial, temperature=22):
        source = {"unit": "MWh", "meter_scope": "test", "snapshot_id": 3, "revision": 20}
        roster = {"members": list(self.history), "roster_version": 2}
        directory = dict.fromkeys(self.history, (None, None, "C"))
        issued = {"C": {self.day: {"blocks": [temperature]*4}}}
        observed = {"C": {d: [22 if d == self.end-2*DAY else 32]*4 for d in self.calendar if d <= self.end}}
        with (patch.object(diagnostics.local_db, "local_connection"),
              patch.object(diagnostics, "read_snapshot", return_value=nullcontext()),
              patch.object(sd.pattern_inputs, "_inputs", return_value=(source, roster)),
              patch.object(sd, "observed_bounds", return_value={"last": self.end}),
              patch.object(sd, "sample_scope_issues", return_value={}),
              patch.object(sd.pattern_inputs, "_directory", return_value=(1, directory)),
              patch.object(sd, "window_history", return_value=self.history),
              patch.object(sd.pattern_inputs, "weather_window", return_value=(observed, issued))):
            response = diagnostics.recommend_days("guangdong", "组", self.day,
                                                 datetime.fromisoformat("2026-12-04T21:00+08:00"),
                                                 local_distortion=not trial, synthetic_reference=trial)
        self.assertIn("detail", response)
        return json.loads(json.dumps(response, default=str))

    def test_opt_in_preserves_refusal_and_never_replaces_weather_failure(self):
        original = self.request(False)
        response = self.request(True)
        result = response["decision"].pop("synthetic_reference")
        self.assertEqual(result["status"], "trial")
        self.assertEqual(response, original)
        self.assertFalse(any(c["weight"] for c in response["decision"]["candidates"]))
        self.assertNotIn("synthetic_reference", self.request(True, 8)["decision"])
