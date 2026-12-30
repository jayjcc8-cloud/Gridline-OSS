import json
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

from src.modeling import pattern_inputs, similar_base
from src.modeling import similar_consistency as sc
from src.modeling import similar_days, similar_decision, similar_replay
from src.modeling.load_patterns import DAY
from src.versions import fingerprint, frozen_json


def pair(left, right, members=None, masses=None):
    days = ("a", "b")
    codes = left.keys() | right.keys()
    history = {u: {d: {"amounts": list(map(Decimal, rows[u]))} for d, rows in zip(days, (left, right)) if u in rows}
               for u in codes}
    valid = {u: set(h) for u, h in history.items()}
    result, = sc.comparisons([{"day": d} for d in days], history, valid, masses or dict.fromkeys(codes, 1))
    return sc.assess(result, members or len(codes), .95, Decimal(".10"))


class ConsistencyTests(TestCase):
    def test_same_level_shifted_hours_and_reverse_order(self):
        a, b = {"u": [8, 0]*12}, {"u": [0, 8]*12}
        x, y = pair(a, b), pair(b, a)
        self.assertEqual(x["level_gap"], "0")
        self.assertEqual(x["shape_gap"], "1")
        self.assertEqual(x["status"], "review")
        self.assertEqual(x["scale_shift_users"], [])
        self.assertEqual((x["peak_hour"], x["peak_change_mwh"]), (0, "-8"))
        for k in ("level_gap", "hourly_gap", "shape_gap", "gross_gap", "cancelled_share"):
            self.assertEqual(x[k], y[k])
        self.assertEqual([Decimal(v) for v in x["hourly_change_mwh"]], [-Decimal(v) for v in y["hourly_change_mwh"]])

    def test_proportional_increase_preserves_shape_and_boundary(self):
        x = pair({"u": [19]*24}, {"u": [21]*24})
        self.assertEqual((x["shape_gap"], x["level_gap"], x["status"]), ("0", "0.1", "ready"))
        y = pair({"u": [19]*24}, {"u": [22]*24})
        self.assertEqual(y["shape_gap"], "0")
        self.assertEqual(y["status"], "review")

    def test_offsetting_changes_and_scale_shifts_outside_top_three(self):
        a = {"U": [0]*24, "V": [2]*24, "A": [10]*24, "B": [13]*24, "C": [10]*24, "D": [13]*24}
        b = {"U": [2]*24, "V": [0]*24, "A": [13]*24, "B": [10]*24, "C": [13]*24, "D": [10]*24}
        x = pair(a, b)
        self.assertEqual((x["level_gap"], x["hourly_gap"], x["cancelled_share"]), ("0", "0", "1"))
        self.assertEqual(x["scale_shift_users"], ["U", "V"])
        self.assertEqual(x["status"], "review")
        self.assertEqual(x["material_users"], 6)
        self.assertTrue(x["top_changes"][-1]["other_all_zero"])

    def test_impact_threshold_and_signed_curves(self):
        left = {"A": [0]*24, "B": [100]*24}
        right = {"A": [1]*24, "B": [99]*24}
        self.assertEqual(pair(left, right)["material_users"], 0)
        result = pair({"A": [-4, 4]*12}, {"A": [-4, 4]*12})
        self.assertEqual((result["shape_gap"], result["status"], result["cancelled_share"]), ("0", "ready", None))
        self.assertEqual(result["top_changes"], [])

    def test_missing_and_zero_are_different_and_do_not_pass(self):
        for left, right, users in (({"A": [1]*24}, {"B": [1]*24}, 0), ({"A": [0]*24}, {"A": [0]*24}, 1)):
            x = pair(left, right)
            self.assertEqual((x["users"], x["shape_gap"], x["status"]), (users, None, "review"))
        self.assertEqual(pair({"A": [1]*24}, {"A": [0]*24})["status"], "review")
        with self.assertRaisesRegex(ValueError, "24 小时"):
            pair({"A": [1]*23}, {"A": [0]*24})

    def test_no_replacement_and_weighted_coverage(self):
        a = {str(i): [1]*24 for i in range(20)}
        x = pair(a, {u: v for u, v in a.items() if u != "0"}, masses={**dict.fromkeys(a, 1), "0": 100})
        self.assertEqual((x["users"], x["change_mwh"], x["status"]), (19, "0", "review"))
        self.assertLess(x["mass_share"], .2)

    def test_only_selected_pair_can_change_selection_status(self):
        days = [date(2026, 12, i) for i in (9, 8, 4)]
        candidates = [{"day": d, "age": 15-d.day, "today": v, "previous": v, "score": v, "age_penalty": 0}
                      for d, v in zip(days, (1, 1.1, 1.2))]
        dates = days[:2]
        entry = {"reference_dates": dates, "predictions": {"u": ["1"]*24}, "missing": {}, "sample_fallbacks": {}}
        pack = {"members": 1, "results": {"similar": entry, "recent": {**entry, "reference_dates": dates[:1]}},
                "audit": {"choices": {"similar": dates}, "candidates": candidates, "lag": True},
                "origin": {"day": "2026-12-15", "last": "2026-12-09", "cutoff": "2026-12-14T16:00+08:00"}}
        for values, expected in [((1, 1, 9), "ready"), ((1, 9, 1), "review")]:
            history = {"u": {d: {"amounts": [Decimal(v)]*24} for d, v in zip(days, values)}}
            pack["load_comparisons"] = sc.comparisons(candidates, history, {"u": set(days)}, {"u": 1})
            result = similar_decision.explain(pack)
            self.assertEqual(result["consistency"], expected)
            self.assertEqual(result["selection_status"], expected)
            self.assertEqual([r["weight"] for r in result["candidates"]], [.5, .5, 0])
            self.assertEqual(json.loads(json.dumps(result, default=str)),
                             similar_decision.explain(json.loads(json.dumps(pack, default=str))))
        pack["load_comparisons"].reverse()
        with self.assertRaisesRegex(ValueError, "排名"):
            similar_decision.explain(pack)

    def test_single_date_not_marked_consistent(self):
        self.assertEqual(sc.comparisons([{"day": "d"}], {}, {}, {}), [])

    def test_old_archive_is_not_rewritten_and_drift_is_rejected(self):
        item = {"market": "guangdong", "portfolio": "广东零售",
                "origin": {"day": "2026-12-15", "cutoff": "2026-12-14T16:00+08:00"}, "members": 5}
        with patch.object(similar_days, "build", side_effect=lambda *_: dict(item, load_comparisons=[])):
            self.assertIn("load_comparisons", similar_replay.with_comparisons(None, item))
            self.assertNotIn("load_comparisons", item)
            with self.assertRaisesRegex(ValueError, "原样复现"):
                similar_replay.with_comparisons(None, dict(item, members=4))


class ArchiveReplayTests(TestCase):
    def setUp(self):
        self.day = day = date(2026, 11, 27)
        self.cutoff = datetime.fromisoformat("2026-11-26T10:00+08:00")
        cities = ["A", "B", "C"]
        source = dict(revision=1, snapshot_id="s", unit="MWh", meter_scope="settlement_user")
        roster = dict(roster_version="r", members=cities, scopes=dict.fromkeys(cities, "settlement_user"), conflicts={})
        directory = {c: (None, None, c) for c in cities}
        history = {c: {day-i*DAY: dict(record_status="VALID", amounts=[Decimal(i)]*24) for i in (7, 14)}
                   for c in cities}
        self.enterContext(patch.object(pattern_inputs, "_inputs", return_value=(source, roster)))
        self.enterContext(patch.object(pattern_inputs, "_directory", return_value=("p", directory)))
        self.enterContext(patch.object(similar_base, "observed_bounds", return_value={"last": day-7*DAY}))
        self.enterContext(patch.object(similar_base, "window_history", return_value=history))

        def temperatures(path, days, cutoff, cities, *, forecast=False, **kwargs):
            if not forecast:
                return {}, {c: {d: [24.0]*4 for d in history[c]} for c in cities}
            if cutoff < self.cutoff:
                return {}, {}
            vintage = dict(model="m", source_version="v", issued_at=cutoff.isoformat(), available_at=cutoff.isoformat())
            return {}, {c: {d: dict(vintage, date=str(d), blocks=[float(d.day)]*4)
                            for d in sorted(days) if c != "C" or d == day} for c in cities}

        self.enterContext(patch.object(pattern_inputs, "_temperatures", side_effect=temperatures))

    def archived(self, version):
        pack = similar_days.build(None, "guangdong", "组", self.day, self.cutoff, _version=version)
        pack.update(prospective=True, generated_at=self.cutoff.isoformat())
        return json.loads(frozen_json(pack))

    def test_rebuild_once_preserves_both_orders_and_only_fills_missing_comparisons(self):
        for version in similar_days.BASE_VERSIONS:
            pack = self.archived(version)
            self.assertTrue(pack["audit"]["weather_used"])
            self.assertEqual({c: [r["date"] for r in rows] for c, rows in pack["forecasts"].items()},
                             {"A": ["2026-11-26", "2026-11-27"], "B": ["2026-11-26", "2026-11-27"],
                              "C": ["2026-11-27"]})
            current = fingerprint(pack)
            self.assertEqual(fingerprint(similar_replay.reproduce(None, pack)), current)
            self.assertEqual(fingerprint(pack), current)
            for rows in pack["forecasts"].values():
                rows.reverse()
            comparisons = pack.pop("load_comparisons")
            original = fingerprint(pack)
            with self.subTest(version=version), patch.object(similar_days, "build", wraps=similar_days.build) as build:
                result = similar_replay.reproduce(None, pack)
                build.assert_called_once()
                self.assertEqual(fingerprint(pack), original)
                self.assertEqual(fingerprint(result.pop("load_comparisons")), fingerprint(comparisons))
                self.assertEqual(fingerprint(result), original)

    def test_reject_mixed_order_and_non_date_changes_in_either_order(self):
        pack = self.archived(similar_days.VERSION)
        for order in ("current", "legacy"):
            if order == "legacy":
                for rows in pack["forecasts"].values():
                    rows.reverse()
            for field, change in (
                ("mixed", lambda p: p["forecasts"]["B"].reverse()),
                ("duplicate", lambda p: p["forecasts"]["A"][1].update(p["forecasts"]["A"][0])),
                ("source", lambda p: p["forecasts"]["C"][0].update(source_version="other")),
                ("ranking", lambda p: p["audit"]["candidates"].reverse()),
                ("prediction", lambda p: p["results"]["similar"]["predictions"].pop("A")),
                ("present", lambda p: p.update(load_comparisons=None)),
                ("required", lambda p: p.pop("forecast_update")),
                ("count", lambda p: p.update(members=3.0)),
                ("flag", lambda p: p.update(prospective=1)),
                ("weather", lambda p: p["audit"].update(weather_used=1)),
                ("revision", lambda p: p["origin"].update(input_revision=True)),
                ("nonfinite", lambda p: p["audit"].update(weather_share=float("nan"))),
            ):
                bad = deepcopy(pack)
                change(bad)
                with self.subTest(order=order, field=field), self.assertRaisesRegex(ValueError, "原样复现"):
                    similar_replay.reproduce(None, bad)

    def test_legacy_order_requires_a_known_version_and_verified_weather(self):
        pack = self.archived(similar_days.LEGACY_VERSION)
        rebuilt = deepcopy(pack)
        for key in ("prospective", "generated_at", "version"):
            del rebuilt[key]
        for rows in pack["forecasts"].values():
            rows.reverse()
        with patch.object(pattern_inputs, "weather_window", side_effect=similar_days.UnverifiedWeather):
            with self.assertRaises(similar_days.UnverifiedWeather):
                similar_replay.reproduce(None, pack)
        del pack["version"]
        # Even a matching unversioned build must not enable the legacy permutation.
        with patch.object(similar_days, "build", return_value=rebuilt):
            with self.assertRaisesRegex(ValueError, "原样复现"):
                similar_replay.reproduce(None, pack)


class SingleSupportTests(TestCase):
    def setUp(self):
        self.steady = pair({"u": [1]*24}, {"u": [1]*24})
        self.different = pair({"u": [1]*24}, {"u": [2]*24})

    def classify(self, *pairs):
        rows = [{"day": "d0", "age": 34, "thermal": 4}]
        rows += [{"day": f"d{i}", "rank": i+1, "age": 34, "thermal": 4, "vs_first": p}
                 for i, p in enumerate(pairs, 1)]
        return similar_decision.single_support(rows, 1, 6)

    def test_only_first_three_rivals_can_support_the_original(self):
        result = self.classify(self.steady, self.different, self.different, self.steady)
        self.assertEqual((result["status"], result["direct_support"]), ("disagreement", 1))
        self.assertEqual([v["day"] for v in result["peers"]], ["d1", "d2", "d3"])
        self.assertEqual(self.classify(self.steady, self.steady)["status"], "supported")
        self.assertEqual(self.classify()["status"], "insufficient")

    def test_low_coverage_zero_and_account_only_are_separate(self):
        shift = pair({"a": [2]*24, "b": [0]*24}, {"a": [0]*24, "b": [2]*24})
        x = self.classify(self.steady, shift)
        self.assertEqual((x["status"], x["direct_support"], x["portfolio_support"]), ("account_review", 1, 2))
        self.assertEqual(x["peers"][1]["accounts"], ["a", "b"])
        self.assertEqual(self.classify(self.different, self.different)["portfolio_support"], 0)
        result = self.classify(self.steady, dict(self.steady, mass_share=.94), pair({"u": [0]*24}, {"u": [0]*24}))
        self.assertEqual((result["status"], result["comparable"]), ("insufficient", 1))

    def test_no_duplicate_votes_or_expired_references(self):
        first = {"day": "x", "age": 34, "thermal": 4}
        second = dict(first, day="y", rank=2, vs_first=self.steady)
        with self.assertRaisesRegex(ValueError, "不同"):
            similar_decision.single_support([first, second, second], 1, 6)
        for outside in ({"age": 35}, {"thermal": 4.001}):
            old = dict(first, **outside)
            self.assertEqual(similar_decision.single_support([old, second], 1, 6)["status"], "outside_range")
            result = similar_decision.single_support([first, dict(second, **outside)], 1, 6)
            self.assertEqual(result["peers"][0]["state"], "outside_range")
            self.assertEqual(result["comparable"], 0)

    def test_live_and_archived_diagnostics_preserve_decision_and_predictions(self):
        days = [date(2026, 12, i) for i in (9, 8, 4)]
        rows = [{"day": d, "age": 15-d.day, "today": i+1, "previous": i+1, "score": i+1, "age_penalty": 0}
                for i, d in enumerate(days)]
        entry = {"reference_dates": days[:1], "predictions": {"u": ["1"]*24}, "missing": {}, "sample_fallbacks": {}}
        pack = {"members": 1, "results": {"similar": entry, "recent": entry},
                "audit": {"choices": {"similar": days[:1]}, "candidates": rows, "lag": True},
                "origin": {"day": "2026-12-15", "last": "2026-12-09", "cutoff": "2026-12-14T16:00+08:00"}}
        legacy = similar_days.recommendation(pack)
        self.assertNotIn("single_support", legacy["decision"])
        history = {"u": {d: {"amounts": [Decimal(i+1)]*24} for i, d in enumerate(days)}}
        pack["load_comparisons"] = sc.comparisons(rows, history, {"u": set(days)}, {"u": 1})
        current = similar_days.recommendation(pack)
        self.assertEqual(current["decision"]["single_support"]["status"], "disagreement")
        for key in ("selection_status", "status", "reasons"):
            self.assertEqual(current["decision"][key], legacy["decision"][key])
        for key in ("reference_dates", "subtotal_hours", "covered"):
            self.assertEqual(current[key], legacy[key])
        self.assertEqual(json.loads(json.dumps(current, default=str)),
                         similar_days.recommendation(json.loads(json.dumps(pack, default=str))))
