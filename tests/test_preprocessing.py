"""Prediction inputs may be reconstructed. Measured labels and V1 must remain unchanged."""

from copy import deepcopy
from datetime import date
from decimal import Decimal
import unittest

from src.modeling import adaptive, preprocessing as prep, selection_replay
from src.modeling.load_patterns import DAY, calendar_plan, describe


def row(values, status="VALID"):
    return {"record_status": status, "amounts": [Decimal(str(x)) if x is not None else None for x in values]}


class Preprocessing(unittest.TestCase):
    def setUp(self):
        self.end = date(2026, 12, 10)
        self.days = [self.end - n * DAY for n in range(9)]
        self.calendar = {d: "工" for d in self.days}
        self.rows = {d: row([1]*24) for d in self.days}

    def prepare(self):
        measured, _, _ = prep.usable("guangdong", self.rows)
        return prep.prepare("guangdong", self.rows, self.calendar, measured, self.end)

    def test_repair_past_only_with_mask_and_reversible_scale(self):
        partial = row([1.2]*24, "PARTIAL")
        partial["amounts"][9:11] = [None, None]
        self.rows[self.end] = partial
        before = deepcopy(self.rows)
        curves, weights, audit = self.prepare()
        self.assertEqual(self.rows, before)
        event = audit["events"][-1]
        self.assertEqual(event["missing"], [9, 10])
        self.assertTrue(all(d < self.end for d in event["donors"]))
        self.assertAlmostEqual(curves[self.end][9], 1.2)
        self.assertEqual(weights[self.end], 0.5)
        self.assertEqual(audit["state"], "unknown")
        features = prep.features(curves, self.calendar, weights, audit)
        self.assertAlmostEqual(features[-1]["values"][9] * audit["scale_mwh"], 1.2)
        self.rows[self.end + DAY] = row([900]*24)
        self.calendar[self.end + DAY] = "工"
        self.assertEqual(self.prepare(), (curves, weights, audit))
        trial = {"meter_scope":"u", "rows":[{"user_code":"x","selection":{}, "scope_issue":None}]}
        _, excluded = selection_replay._pair("guangdong", self.end, None, trial, {"x":partial})
        self.assertEqual(excluded["x"], "actual")

    def test_no_recursive_fill_no_holiday_or_invalid_or_edge_repair(self):
        for d in self.days[:5]:
            self.rows[d] = row([1]*11+[None]+[1]*12, "PARTIAL")
        curves, _, audit = self.prepare()
        self.assertEqual(audit["counts"]["filled"], 5)
        self.assertTrue(all(not set(e["donors"]).intersection(self.days[:5]) for e in audit["events"]))
        self.calendar[self.days[5]] = "六"
        self.assertNotIn(self.end, self.prepare()[0])
        self.calendar = {d:"法1" for d in self.days}
        self.assertNotIn(self.end, self.prepare()[0])
        self.setUp()
        for bad in (row([1]*24, "PARTIAL"), row([None]+[1]*23, "PARTIAL"),
                    row([1]*8+[None]*3+[1]*13), row([1]*24, "INVALID")):
            self.rows[self.end] = bad
            self.assertNotIn(self.end, self.prepare()[0])
        del self.rows[self.end]
        self.assertEqual(self.prepare()[2]["counts"], {"absent":1})

    def test_isolated_extremes_preserve_values_manual_override_and_repeat_pattern(self):
        self.rows[self.end]["amounts"][6] = Decimal(8)
        self.rows[self.end]["amounts"][15] = Decimal(0)
        curves, weights, audit = self.prepare()
        self.assertEqual((curves[self.end][6], curves[self.end][15]), (8, 0))
        self.assertEqual(weights[self.end], 0.25)
        self.assertEqual([x["hour"] for x in audit["events"][0]["points"]], [6,15])
        self.rows[self.end]["sample_changes"] = [{"hour":6,"id":"a"}, {"hour":15,"id":"b"}]
        _, weights, audit = self.prepare()
        self.assertEqual(weights[self.end], 1)
        self.assertEqual(audit["events"][0]["edits"][6], "a")
        self.rows = {d:row([1]*6+[8]+[1]*17) for d in self.days}
        self.assertFalse(self.prepare()[2]["events"])

    def test_signed_and_level_shape_flags_do_not_erase_operation_changes(self):
        self.rows[self.end] = row([3]*12+[0]*12)
        curves, weights, audit = self.prepare()
        self.assertEqual(weights[self.end], 1)
        self.assertIn("shape",audit["counts"])
        self.rows[self.end] = row([3]*24)
        self.assertEqual(self.prepare()[2]["counts"], {"level":1})
        self.rows[self.end] = row([-0.1]*24)
        curves, _, audit = self.prepare()
        self.assertEqual(curves[self.end][0], -0.1)
        self.assertEqual(audit["counts"]["negative"], 1)
        self.rows[self.days[1]]["amounts"][15] = Decimal("-4949.62")
        self.assertNotIn(self.days[1], self.prepare()[0])
        self.assertEqual(self.prepare()[2]["counts"]["export"], 1)

    def test_zero_run_soft_weight_and_no_forced_shutdown_or_v1_change(self):
        for d in self.days[:3]:
            self.rows[d] = row([0]*24)
        curves, weights, audit = self.prepare()
        self.assertEqual((audit["run"],audit["state"]), (3,"zero"))
        args = (curves,self.calendar,self.end,self.end+DAY,"工",
                describe(curves,self.calendar,calendar_plan(self.calendar),self.end,{}),{},None)
        old = adaptive.select(*args)
        new = adaptive.select(*args,quality=weights,state=audit["state"])
        self.assertNotIn("quality",old["references"][-1])
        self.assertAlmostEqual(sum(x["base"] for x in new["references"]), 1)
        self.assertLess(new["references"][-1]["base"],old["references"][-1]["base"])
        self.assertGreater(float(new["stages"]["shift"][0]),0)
        self.assertEqual(adaptive.select(*args), old)
        self.rows = {d:row([0]*24) for d in self.days}
        zeroes, weights, audit = self.prepare()
        self.assertIsNone(audit["scale_mwh"])
        self.assertEqual(prep.features(zeroes, self.calendar, weights, audit)[0]["values"], [0.]*24)
        del self.rows[self.days[1]]
        self.assertEqual(self.prepare()[2]["state"], "unknown")

    def test_days_admitted_only_after_scoring_and_expire_by_label_and_age(self):
        calendar = {self.end - i*DAY: "工" for i in range(61)}
        calendar[self.end-DAY] = "一"
        measured = {d: [2.]*24 for d in calendar}
        snapshots = list(prep.prior_samples(calendar, measured, self.end))
        self.assertEqual(snapshots[0][2], ())
        latest = [d for d, _ in snapshots[-1][2]]
        self.assertEqual(latest, [self.end-i*DAY for i in range(9,1,-1)])
        small = {self.end-i*DAY:"工" for i in [0,56,57]}
        _, _, refs = list(prep.prior_samples(small, measured, self.end))[-1]
        self.assertEqual([d for d, _ in refs], [self.end-56*DAY])

    def test_mask_study_uses_only_visible_neighbors_and_same_paired_hours(self):
        from tests.verify_preprocessing import evaluate_gap, masks
        gaps = masks("A", self.end)
        self.assertEqual(gaps, masks("A", self.end))
        self.assertEqual(gaps["adjacent"][1]-gaps["adjacent"][0], 1)
        self.assertGreater(gaps["separate"][1]-gaps["separate"][0], 1)
        refs = [(d,[1.]*24) for d in self.days[1:]]
        weights = {d:1 for d,_ in refs}
        curve = [1.]*24
        curve[9:11] = [50,80]
        result = evaluate_gap(curve, (9,10), "工", refs, weights)
        self.assertEqual(result["interpolation_absolute_mwh"], 128)
        self.assertEqual(result["absolute_mwh"], 128)
        self.assertEqual(result["paired_hours"], 2)
        refused = evaluate_gap(curve, (9,10), "工", refs[:3], weights)
        self.assertEqual(refused["paired_hours"], 0)
        self.assertEqual(refused["all_interpolation_absolute_mwh"], 128)
