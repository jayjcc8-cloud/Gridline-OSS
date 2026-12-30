import json
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from src.markets import LOCAL
from src.modeling import similar_convergence as model
from src.modeling import similar_days, similar_pool_replay
from src.modeling.load_patterns import DAY


class ReferenceWeightsTest(TestCase):
    def setUp(self):
        self.end = date(2026, 12, 9)
        self.dates = [self.end - i * DAY for i in range(7)]

    def test_four_dates_half_life_and_ties(self):
        scores = dict(zip(self.dates, [0, 1, 2, 3, 3, 5, 6], strict=True))
        w = model.weights(scores, self.dates[::-1])
        self.assertEqual(list(w), self.dates[:4])
        self.assertAlmostEqual(sum(w.values()), 1)
        self.assertEqual(w[self.end], 2 * w[self.dates[1]])
        self.assertEqual(list(model.weights(scores, self.dates, [self.end])), self.dates[1:5])
        self.assertFalse(model.weights(scores, self.dates, self.dates[1:]))

    def test_blend_at_same_hour_and_never_cross_fallback(self):
        early, late = self.dates[:2]
        a, b = {early: 1}, {late: 1}
        values = {early: list(range(24)), late: list(range(100, 124))}
        result = model.blend(values, ["-2"] * 24, [a, b, {}, b, b])
        self.assertEqual(list(map(float, result[4:8])), [4, 55, 56, 107])
        self.assertEqual(list(map(float, result[9:16])), [109, -2, -2, -2, -2, -2, 115])

    def test_abnormal_period_does_not_prove_a_low_day(self):
        totals = dict.fromkeys(self.dates, [10] * 5)
        curves = dict.fromkeys(self.dates, [1] * 24)
        totals[self.end] = [10, 10, 0, 10, 10]
        abnormal, low = model._abnormal(totals, curves, self.dates)
        self.assertEqual(abnormal[2], {self.end})
        self.assertEqual(low, set())
        totals[self.end] = [0, 0, 0, 10, 10]
        self.assertEqual(model._abnormal(totals, curves, self.dates)[1], {self.end})
        self.assertFalse(model._abnormal(totals, curves, self.dates[:4])[1])
        curves[self.end] = [-1] + [1] * 23
        self.assertFalse(model._abnormal(totals, curves, self.dates)[1])

    def test_weekly_evidence_is_validated_out_of_time(self):
        totals = {self.end + i * DAY: [float(i)] for i in range(-7, 30)}
        pairs = [
            (self.end + (i - 7) * DAY, self.end + i * DAY, [{"solar": 1, "humidity": 0}]) for i in range(30)
        ]
        self.assertEqual(model.response(pairs, totals, 0, 6), "solar")
        self.assertIsNone(model.response(pairs[:22], totals, 0, 6))
        for _, _, row in pairs[-10:]:
            row[0]["solar"] = -1
        self.assertIsNone(model.response(pairs, totals, 0, 6))

    def test_no_solar_weight_at_night(self):
        means = model._means({"solar": [20] * 24}, ["solar"])
        self.assertEqual([bool(r) for r in means], [False, True, True, True, False])


class ReferencePoolTest(TestCase):
    def setUp(self):
        self.end = date(2026, 12, 9)
        self.day = self.end + 6 * DAY
        dates = [self.end - i * DAY for i in range(45)]
        self.calendar = dict.fromkeys(dates, "工")
        self.target = {"temperature": [20] * 24, "solar": [100] * 24}
        self.past = dict.fromkeys(dates, self.target)
        self.valid = {"private-user": set(dates)}
        self.hist = {
            "private-user": {d: {"amounts": [10.0] * 24} for d in dates},
        }
        self.base = {"predictions": {"private-user": ["7"] * 24}}
        self.trial = {
            "status": "trial",
            "fields": ["solar"],
            "candidates": [
                {"day": d, "v3": 0, "profile": 0, "segments": [{"solar": 0}] * 5} for d in dates[:8]
            ],
        }

    def evaluate(self, **options):
        return model.evaluate(
            self.trial,
            self.day,
            self.end,
            self.hist,
            self.valid,
            self.calendar,
            self.target,
            self.past,
            self.base,
            **options,
        )

    def test_no_missing_users_or_invented_zeros_and_exact_weight_accounting(self):
        old = deepcopy(self.base)
        self.hist["private-user"][self.end - 3 * DAY]["sample_changes"] = ["adjusted"]
        result = self.evaluate(explain=True)
        self.assertEqual(self.base, old)
        for method in model.METHODS:
            self.assertEqual(result["predictions"][method].keys(), self.base["predictions"].keys())
            self.assertEqual(list(map(float, result["predictions"][method]["private-user"])), [10] * 24)
            for segment in result["segments"][method]:
                self.assertNotIn(str(self.end - 3 * DAY), segment["days"])
                self.assertAlmostEqual(sum(segment["days"].values()) + segment["fallback"], 1)
        self.assertNotIn("private-user", json.dumps(result["segments"]))

    def test_continuous_shutdown_and_stale_inputs_preserve_v3(self):
        for i in range(3):
            self.hist["private-user"][self.end - i * DAY]["amounts"] = [0.0] * 24
        trial = self.evaluate()
        self.assertEqual(trial["counts"][2], {"zero": 1})
        for predictions in trial["predictions"].values():
            self.assertEqual(predictions, self.base["predictions"])
        self.day = self.end + 8 * DAY
        stale = self.evaluate()
        self.assertEqual(stale["counts"][0], {"stale": 1})
        self.assertEqual(stale["predictions"]["pool"], self.base["predictions"])

    def test_future_load_is_ignored_and_future_weather_rejected(self):
        before = self.evaluate()
        self.valid["private-user"].add(self.day)
        self.hist["private-user"][self.day] = {"amounts": [1e9] * 24}
        self.assertEqual(before, self.evaluate())
        self.past[self.day] = self.target
        with self.assertRaisesRegex(ValueError, "可见截止"):
            self.evaluate()

    def test_invalid_pool_rejected_unavailable_trial_keeps_original(self):
        with self.assertRaises(ValueError):
            self.evaluate(methods=("unknown",))
        self.calendar[self.end] = "日"
        with self.assertRaisesRegex(ValueError, "类型不一致"):
            self.evaluate()
        self.trial = {"status": "unavailable"}
        result = self.evaluate(methods=("pool",))
        self.assertEqual(result["predictions"]["pool"], self.base["predictions"])

    def test_trial_preview_is_private_and_flags_do_not_change_the_primary_curve(self):
        self.hist["private-user"][self.end - 3 * DAY]["amounts"] = [0.0] * 24
        trial = self.evaluate(explain=True)
        item = model.preview(trial)
        self.assertNotIn("private-user", json.dumps(item))
        self.assertNotIn("predictions", item)
        self.assertEqual(item["method"], "pool")
        self.assertEqual(item["segments"][0]["low_day_users_by_date"], {str(self.end - 3 * DAY): 1})
        self.assertEqual(Decimal(item["subtotal_hours"][0]), Decimal("7.5"))
        self.assertEqual(Decimal(trial["predictions"]["low_day"]["private-user"][0]), 10)

    def test_primary_and_research_outputs_are_identical(self):
        all_methods = self.evaluate(explain=True)
        primary = self.evaluate(explain=True, methods=(model.PRIMARY,))
        self.assertEqual(model.preview(all_methods), model.preview(primary))
        self.assertEqual(primary["predictions"]["pool"], all_methods["predictions"]["pool"])


class ProspectiveTest(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name)
        self.now = datetime(2026, 12, 15, 18, tzinfo=LOCAL)
        self.pack = {
            "market": "guangdong",
            "portfolio": "广东零售",
            "prospective": True,
            "version": similar_days.VERSION,
            "members": 3,
            "generated_at": self.now.isoformat(),
            "origin": {"day": "2026-12-16", "cutoff": "2026-12-15T17:00:00+08:00"},
            "results": {
                "similar": {"predictions": {"a": ["2"] * 24, "b": ["1"] * 24}, "missing": {"c": "未到件"}}
            },
        }
        trial = {
            "status": "trial",
            "version": model.VERSION,
            "predictions": {"pool": {"a": ["1"] * 24, "b": ["1"] * 24}},
        }
        self.trial = trial
        self.enterContext(
            patch.object(similar_pool_replay, "source_at", return_value={"meter_scope": "user"})
        )
        self.enterContext(
            patch.object(similar_pool_replay.similar_replay, "reproduce", return_value={"pool_trial": trial})
        )
        clock = self.enterContext(patch.object(similar_pool_replay, "datetime", wraps=datetime))
        clock.now.side_effect = lambda zone: self.now

    def check(self, capture=True):
        return similar_pool_replay.check(None, self.pack, self.out, capture=capture)

    def test_hainan_new_pool_checks_original_cutoff_but_retry_can_verify_offline(self):
        self.pack.update(market="hainan", portfolio="海南零售")
        with (patch.object(similar_pool_replay, "local_connection", return_value="dsn"),
              patch.object(similar_pool_replay, "require_synced", side_effect=RuntimeError("尚未同步")) as gate):
            with self.assertRaisesRegex(RuntimeError, "尚未同步"):
                self.check()
            gate.assert_called_once_with("dsn", cutoff=datetime.fromisoformat(self.pack["origin"]["cutoff"]),
                                         through=date.fromisoformat(self.pack["origin"]["day"]))
            similar_pool_replay.similar_replay.reproduce.assert_not_called()
            self.assertFalse((self.out / "packs").exists())
            gate.side_effect = None
            saved = self.check()
            gate.reset_mock()
            gate.side_effect = RuntimeError("尚未同步")
            self.assertEqual(self.check(), saved)
            self.assertEqual(self.check(False), saved)
            gate.assert_not_called()

    def test_retries_keep_the_original_and_late_creation_is_rejected(self):
        saved = self.check()
        self.assertEqual(saved["status"], "pending")
        self.assertEqual(saved, self.check())
        self.assertEqual(saved, self.check(False))
        self.trial["predictions"]["pool"]["a"][0] = "1.01"
        with self.assertRaisesRegex(ValueError, "冻结时点不符"):
            self.check()
        self.now += 2 * DAY
        self.pack["origin"]["cutoff"] = "2026-12-15T16:00:00+08:00"
        with self.assertRaisesRegex(ValueError, "交付后"):
            self.check()

    def test_unresolved_actuals_remain_in_denominator_and_complete_can_score(self):
        saved = self.check()
        self.now += 2 * DAY
        actual = {"a": [Decimal(1)] * 24}
        source = {"snapshot_id": "later", "revision": 22, "available_at": self.now.isoformat()}
        with patch.object(
            similar_pool_replay.similar_pairs,
            "received_labels",
            return_value=(source, actual, {"b": "未到件"}),
        ):
            partial = self.check(False)
        self.assertEqual(partial["status"], "incomplete")
        self.assertNotIn("saved_mwh", partial)
        self.assertEqual(partial["users"], 2)
        self.assertFalse((self.out / "settled").exists())
        actual["b"] = [Decimal(1)] * 24
        with patch.object(
            similar_pool_replay.similar_pairs, "received_labels", return_value=(source, actual, {})
        ):
            scored = self.check(False)
            self.assertEqual(scored, self.check(False))
        self.assertEqual(scored["pair"], saved["pair"])
        self.assertEqual(scored["status"], "scored")
        self.assertEqual(Decimal(scored["saved_mwh"]), 24)

    def test_coverage_and_historical_inputs_rejected(self):
        self.pack["prospective"] = False
        with self.assertRaisesRegex(ValueError, "交付日前"):
            self.check()
        self.pack["prospective"] = True
        del self.trial["predictions"]["pool"]["a"]
        with self.assertRaisesRegex(ValueError, "名单不符"):
            self.check()
