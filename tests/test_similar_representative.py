import json
from contextlib import nullcontext
from datetime import date, datetime
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

from src.modeling import diagnostics
from src.modeling import similar_base as sd
from src.modeling.load_patterns import DAY


class RepresentativeDays(TestCase):
    def setUp(self):
        self.day = date(2026, 12, 15)
        self.cutoff = datetime.fromisoformat("2026-12-14T16:00+08:00")
        self.end = self.day-6*DAY
        self.dates = [self.end-i*DAY for i in (1, 5, 6, 7, 8, 12)]
        self.issued = {"C": {d: {"blocks": [22]*4} for d in (self.day, self.day-DAY)}}
        self.observed = {"C": {self.end-i*DAY: [22]*4 for i in range(40)}}
        self.history = {str(i): {d: self.curve(10) for d in self.dates} for i in range(21)}

    @staticmethod
    def curve(value):
        return {"record_status": "VALID", "amounts": [Decimal(value)]*24}

    def request(self, *, refused=False, representative=True, local_distortion=False):
        source = {"unit": "MWh", "meter_scope": "test", "snapshot_id": 3, "revision": 20}
        roster = {"members": list(self.history), "roster_version": 2}
        directory = dict.fromkeys(self.history, (None, None, "C"))
        with (patch.object(diagnostics.local_db, "local_connection"),
              patch.object(diagnostics, "read_snapshot", return_value=nullcontext()),
              patch.object(sd.pattern_inputs, "_inputs", return_value=(source, roster)),
              patch.object(sd, "observed_bounds", return_value={"last": self.end}),
              patch.object(sd, "sample_scope_issues", return_value={}),
              patch.object(sd.pattern_inputs, "_directory", return_value=(1, directory)),
              patch.object(sd, "window_history", return_value=self.history),
              patch.object(sd.pattern_inputs, "weather_window", return_value=(self.observed, self.issued)),
              patch.object(sd, "known_day_type", side_effect=lambda d, _: "工" if d in self.dates+[self.day] else "六")):
            response = diagnostics.recommend_days("guangdong", "组", self.day, self.cutoff,
                                                 representative=representative, local_distortion=local_distortion)
        self.assertEqual("detail" in response, refused)
        return json.loads(json.dumps(response, default=str))

    def refused(self, kind):
        data = self.request(refused=True)
        self.assertEqual(set(data), {"detail", "decision"})
        result = data["decision"]
        self.assertEqual((result["status"], result["action"]), ("unavailable", "manual_review"))
        self.assertFalse(any(r["weight"] for r in result["candidates"]))
        self.assertEqual(result["representativeness"]["eligible_dates"], [])
        self.assertEqual(result["representativeness"]["failure_kind"], kind)
        return result["representativeness"]["checks"]

    def test_stable_majority_and_no_self_vote(self):
        data = self.request()
        self.assertEqual(data["decision"]["action"], "candidate")
        self.assertEqual(data["reference_dates"], list(map(str, self.dates[:2])))
        for row in data["representativeness"]["checks"]:
            self.assertEqual(row["support"], 3)
            self.assertNotIn(row["day"], {p["day"] for p in row["peers"]})

    def test_offsetting_large_changes_and_rejected_day_never_fills_a_gap(self):
        a, b, c, *rest = self.dates
        self.history["0"][a] = self.curve(0)
        self.history["1"][a] = self.curve(20)
        for d in [b, *rest]:
            del self.history["2"][d]
        old = self.request(representative=False)
        self.assertEqual(old["reference_dates"], [str(a), str(b)])
        self.assertIn("2", old["sample_fallbacks"])
        data = self.request()
        first = data["representativeness"]["checks"][0]
        self.assertEqual(first["support"], 0)
        self.assertEqual(data["representativeness"]["account_review"][0],
                         {"day": str(a), "portfolio_support": 3, "users": ["0", "1"]})
        self.assertEqual(data["decision"]["reasons"][0]["code"], "account_shift")
        self.assertEqual(set(first["peers"][0]["scale_shift_users"]), {"0", "1"})
        self.assertEqual(data["proposed_dates"], [str(b), str(c)])
        self.assertNotIn("reference_dates", data)
        self.assertNotIn("subtotal_hours", data)
        self.assertEqual(data["audit"]["choices"], {})
        self.assertFalse(any(r["weight"] for r in data["decision"]["candidates"]))
        self.assertEqual(sum(r["proposed_weight"] for r in data["decision"]["candidates"]), 1)
        self.assertEqual(data["decision"]["vs_recent"]["day"], str(a))
        self.assertEqual(data["decision"]["action"], "manual_review")
        self.assertIn("2", data["missing"])
        self.assertNotIn("2", data["sample_fallbacks"])

    def test_competing_load_regimes_cannot_be_blended(self):
        for u in self.history:
            for d in self.dates[3:]:
                self.history[u][d] = self.curve(15)
        for d in self.dates[3:]:
            self.observed["C"][d] = [23]*4
        data = self.request()
        checks = data["representativeness"]["checks"]
        competing = [r for r in checks if r.get("vs_anchor", {}).get("status") == "review"]
        self.assertTrue(competing)
        self.assertIn("competing_load", {r["code"] for r in data["decision"]["reasons"]})
        self.assertTrue(all(r["support"] >= 2 for r in competing))
        self.assertEqual(data["representativeness"]["eligible_dates"], list(map(str, self.dates[:3])))

    def test_sparse_sample_cannot_rescue_itself_with_old_or_quarantined_days(self):
        self.dates = [*self.dates[:2], self.end-29*DAY, self.end]
        for records in self.history.values():
            records[self.dates[2]] = self.curve(10)
            records[self.end] = self.curve(10)
        self.history["0"][self.end]["amounts"][15] = Decimal("-4949.62")
        checks = self.refused("sparse")
        self.assertEqual(len(checks), 3)
        self.assertEqual([r["support"] for r in checks], [1, 1, 0])
        self.assertIn("28", checks[-1]["reasons"][0])

    def test_missing_forecast_cannot_switch_to_most_recent_day(self):
        self.issued.clear()
        self.assertEqual(self.refused("weather_missing"), [])
        self.assertEqual(self.request(representative=False)["reference_dates"], [str(self.dates[0])])

    def test_no_absolute_weather_match_even_with_matching_load(self):
        self.issued["C"][self.day]["blocks"] = [30]*4
        checks = self.refused("weather_gap")
        self.assertTrue(all("气温距离" in r["reasons"][0] for r in checks))

    def test_neighbours_are_selected_before_load_is_seen(self):
        del self.issued["C"][self.day-DAY]
        for i, d in enumerate(self.dates):
            self.observed["C"][d] = [22+i*.1]*4
            for h in self.history.values():
                h[d] = self.curve([10, 20, 30, 40, 10, 10][i])
        checks = self.refused("disagreement")
        self.assertEqual(checks[0]["support"], 0)
        self.assertEqual([p["day"] for p in checks[0]["peers"]], list(map(str, self.dates[1:4])))

    def test_no_comparable_direct_users_even_when_individual_days_pass(self):
        self.dates = self.dates[:3]
        for i, d in enumerate(self.dates):
            del self.history[str(i)][d]
        self.refused("incomparable")

    def test_expired_cluster_is_not_current_support(self):
        self.dates = [self.end-i*DAY for i in (29, 30, 31)]
        for records in self.history.values():
            records.update({d: self.curve(10) for d in self.dates})
        self.refused("expired")

    def test_multiple_regimes_with_identical_totals_require_account_review(self):
        self.dates = self.dates[:4]
        for d in self.dates[2:]:
            self.history["0"][d] = self.curve(0)
            self.history["1"][d] = self.curve(20)
        checks = self.refused("account_shift")
        self.assertTrue(all(r["support"] == 1 for r in checks))

    def test_large_user_and_portfolio_disagreement_is_not_account_only(self):
        self.history["0"][self.dates[0]] = self.curve(100)
        data = self.request()
        self.assertEqual(data["representativeness"]["account_review"], [])
        self.assertNotIn("account_shift", {r["code"] for r in data["decision"]["reasons"]})

    def test_local_account_signal_retains_dates_and_never_releases_trial(self):
        first = self.dates[0]
        self.history["0"][first] = self.curve(0)
        self.assertNotIn(str(first), self.request()["proposed_dates"])
        local = self.request(representative=False, local_distortion=True)
        self.assertEqual(local["proposed_dates"], list(map(str, self.dates[:2])))
        self.assertEqual(local["decision"]["action"], "manual_review")
        self.assertEqual(local["decision"]["reasons"][0]["code"], "local_distortion")
        self.assertEqual(set(local["local_distortion"]["users"]), {"0"})
        self.assertEqual(local["local_distortion"]["users"]["0"]["reason"], "sparse")
        self.assertNotIn("predictions", local["local_distortion"])
        self.assertNotIn("subtotal_hours", local)
        self.assertFalse(any(r["weight"] for r in local["decision"]["candidates"]))
        self.assertEqual(local["covered"], len(self.history))
        self.assertEqual(local["representativeness"]["checks"][0]["peers"][0]["remaining"]["users"], 20)

    def test_anchor_conflict_when_each_date_already_has_strict_support(self):
        # Three peers in each regime. The second ranked date differs from the first on one account only.
        del self.issued["C"][self.day-DAY]
        for i, d in enumerate(self.dates):
            if i % 2:
                self.history["0"][d] = self.curve(0)
                self.observed["C"][d] = [22.01]*4
        local = self.request(local_distortion=True)
        self.assertEqual(local["proposed_dates"], list(map(str, self.dates[:2])))
        second = local["representativeness"]["checks"][1]
        self.assertEqual(second["support"], 2)
        self.assertTrue(second["vs_anchor"]["isolated"])
        self.assertEqual(second["isolated_users"], ["0"])
        self.assertNotIn("competing_load", [r["code"] for r in local["decision"]["reasons"]])

    def test_opposing_account_masks_change_in_the_rest_of_the_portfolio(self):
        self.dates = self.dates[:3]
        for u in self.history:
            self.history[u][self.dates[0]] = self.curve(0 if u == "0" else "11.3")
        result = self.request(refused=True, local_distortion=True)["decision"]
        report = result["representativeness"]
        self.assertEqual(report["failure_kind"], "unresolved")
        pair = report["checks"][0]["peers"][0]
        self.assertTrue(pair["account_only"])
        self.assertFalse(pair["isolated"])
        self.assertGreater(Decimal(pair["remaining"]["level_gap"]), Decimal(".10"))

    def test_local_policy_does_not_relax_portfolio_or_weather_checks(self):
        self.history["0"][self.dates[0]] = self.curve(100)
        data = self.request(local_distortion=True)
        self.assertNotIn(str(self.dates[0]), data["proposed_dates"])
        self.assertFalse(data["local_distortion"]["users"])
        self.issued.clear()
        denied = self.request(refused=True, local_distortion=True)["decision"]
        self.assertEqual(denied["representativeness"]["failure_kind"], "weather_missing")
